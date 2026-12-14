//! On-demand RTSP pulls for live view (Go `internal/supervisor`): a camera's
//! pull opens only while someone watches it, at the asked quality (the NVR
//! sub-stream for grids and phones, main for full screen), and closes 30 s
//! after the last viewer leaves. Each viewer drains its own frame ring fed
//! by that one pull. The camera set is what the backend placed on this box
//! (GET /internal/assignments with ETag), plus AGENT_CAMERAS. RTSP runs in
//! Rust (retina), H.264 only, Annex-B access units.

use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures::StreamExt;
use regex::Regex;
use retina::client::{PlayOptions, SessionGroup, SessionOptions, SetupOptions, Transport};
use retina::codec::{CodecItem, FrameFormat};
use tokio::sync::Notify;

pub const RING_CAP: usize = 256;
pub const DEFAULT_LINGER: Duration = Duration::from_secs(30);

/// Same rules as the pipeline's substream_url; keep in step.
pub fn substream_url(main: &str) -> Option<String> {
    static RULES: std::sync::OnceLock<Vec<(Regex, &'static str)>> = std::sync::OnceLock::new();
    let rules = RULES.get_or_init(|| {
        vec![
            (Regex::new(r"(/Streaming/[Cc]hannels/\d*?)01($|[/?])").unwrap(), "${1}02${2}"),
            (Regex::new(r"([?&]subtype=)0($|&)").unwrap(), "${1}1${2}"),
            (Regex::new(r"(/media/video)1($|[/?])").unwrap(), "${1}2${2}"),
        ]
    });
    for (re, rep) in rules {
        if re.is_match(main) {
            let g = re.replace(main, *rep).to_string();
            if g != main {
                return Some(g);
            }
        }
    }
    None
}

/// A viewer's frame ring (oldest dropped when full).
#[derive(Default)]
pub struct Ring {
    q: Mutex<VecDeque<Arc<Vec<u8>>>>,
    pub notify: Notify,
}

impl Ring {
    pub fn push(&self, f: Arc<Vec<u8>>) {
        let mut q = self.q.lock().unwrap();
        if q.len() >= RING_CAP {
            q.pop_front();
        }
        q.push_back(f);
        drop(q);
        self.notify.notify_one();
    }

    /// Everything queued, newest last.
    pub fn drain(&self) -> Vec<Arc<Vec<u8>>> {
        self.q.lock().unwrap().drain(..).collect()
    }
}

struct Stream {
    main_url: String,
    refs: usize,
    subs: Arc<Mutex<Vec<Arc<Ring>>>>,
    task: tokio::task::JoinHandle<()>,
    linger: Option<tokio::task::JoinHandle<()>>,
    gen: u64,
}

/// Opens one RTSP pull and calls `on_frame(annexb, keyframe)` until it ends.
pub type Puller = Arc<dyn Fn(String, Arc<dyn Fn(Vec<u8>, bool) + Send + Sync>) -> futures::future::BoxFuture<'static, Result<(), String>> + Send + Sync>;

pub struct Live {
    inner: Mutex<Inner>,
    pub linger: Duration,
    puller: Puller,
}

#[derive(Default)]
struct Inner {
    static_cams: HashMap<String, String>,
    assigned: HashMap<String, String>,
    live: HashMap<String, Stream>,
    gen: u64,
}

pub fn key(cam: &str, quality: &str) -> String {
    if quality == "sub" {
        format!("{cam}#sub")
    } else {
        cam.to_string()
    }
}

pub struct Lease {
    pub ring: Arc<Ring>,
    live: Arc<Live>,
    key: String,
    gen: u64,
    done: bool,
}

impl Lease {
    pub fn release(&mut self) {
        if !self.done {
            self.done = true;
            self.live.release(&self.key, self.gen, &self.ring);
        }
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        self.release();
    }
}

impl Live {
    pub fn new(static_cams: Vec<(String, String)>, puller: Puller) -> Arc<Live> {
        let inner = Inner { static_cams: static_cams.into_iter().collect(), ..Default::default() };
        Arc::new(Live { inner: Mutex::new(inner), linger: DEFAULT_LINGER, puller })
    }

    #[allow(dead_code)] // used by tests
    pub fn with_linger(static_cams: Vec<(String, String)>, puller: Puller, linger: Duration) -> Arc<Live> {
        let inner = Inner { static_cams: static_cams.into_iter().collect(), ..Default::default() };
        Arc::new(Live { inner: Mutex::new(inner), linger, puller })
    }

    fn url(inner: &Inner, id: &str) -> Option<String> {
        inner.assigned.get(id).or_else(|| inner.static_cams.get(id)).cloned()
    }

    pub fn known(&self, id: &str) -> bool {
        Self::url(&self.inner.lock().unwrap(), id).is_some()
    }

    #[allow(dead_code)] // used by tests
    pub fn pulling(&self, id: &str, quality: &str) -> bool {
        self.inner.lock().unwrap().live.contains_key(&key(id, quality))
    }

    /// Replace the backend-assigned set; pulls of cameras gone or changed stop.
    pub fn set_assigned(&self, cams: Vec<(String, String)>) {
        let mut g = self.inner.lock().unwrap();
        g.assigned = cams.into_iter().collect();
        let mut stale = Vec::new();
        for (k, st) in g.live.iter() {
            let cam = k.trim_end_matches("#sub");
            if Self::url(&g, cam).as_deref() != Some(st.main_url.as_str()) {
                stale.push(k.clone());
            }
        }
        for k in stale {
            if let Some(st) = g.live.remove(&k) {
                stop(st);
            }
        }
    }

    pub fn acquire(self: &Arc<Self>, cam: &str, quality: &str) -> Result<Lease, String> {
        let mut g = self.inner.lock().unwrap();
        let main = Self::url(&g, cam).ok_or("camera not assigned to this box")?;
        let (url, fallback, quality) = match (quality == "sub").then(|| substream_url(&main)).flatten() {
            Some(sub) => (sub, Some(main.clone()), "sub"),
            None => (main.clone(), None, "main"),
        };
        let k = key(cam, quality);
        if !g.live.contains_key(&k) {
            g.gen += 1;
            let gen = g.gen;
            let subs: Arc<Mutex<Vec<Arc<Ring>>>> = Arc::default();
            let task = tokio::spawn(run_pull(self.puller.clone(), k.clone(), url, fallback, subs.clone()));
            g.live.insert(k.clone(), Stream { main_url: main, refs: 0, subs, task, linger: None, gen });
        }
        let st = g.live.get_mut(&k).unwrap();
        if let Some(l) = st.linger.take() {
            l.abort();
        }
        st.refs += 1;
        let ring = Arc::new(Ring::default());
        st.subs.lock().unwrap().push(ring.clone());
        Ok(Lease { ring, live: self.clone(), key: k, gen: st.gen, done: false })
    }

    fn release(self: &Arc<Self>, k: &str, gen: u64, ring: &Arc<Ring>) {
        let mut g = self.inner.lock().unwrap();
        let Some(st) = g.live.get_mut(k) else { return };
        if st.gen != gen {
            return;
        }
        st.subs.lock().unwrap().retain(|r| !Arc::ptr_eq(r, ring));
        st.refs = st.refs.saturating_sub(1);
        if st.refs > 0 {
            return;
        }
        let me = self.clone();
        let k2 = k.to_string();
        let linger = self.linger;
        st.linger = Some(tokio::spawn(async move {
            tokio::time::sleep(linger).await;
            let mut g = me.inner.lock().unwrap();
            if g.live.get(&k2).is_some_and(|s| s.gen == gen && s.refs == 0) {
                if let Some(st) = g.live.remove(&k2) {
                    stop(st);
                }
            }
        }));
    }

    pub fn stop_all(&self) {
        let mut g = self.inner.lock().unwrap();
        for (_, st) in g.live.drain() {
            stop(st);
        }
    }
}

fn stop(st: Stream) {
    st.task.abort();
    if let Some(l) = st.linger {
        l.abort();
    }
}

/// Keep one pull open; a sub-stream that never gives a frame falls back to
/// the main stream for good. Frames start at the first keyframe.
async fn run_pull(puller: Puller, k: String, mut url: String, mut fallback: Option<String>, subs: Arc<Mutex<Vec<Arc<Ring>>>>) {
    let mut backoff = Duration::from_secs(1);
    loop {
        let got = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let seen_key = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let (g2, s2, subs2) = (got.clone(), seen_key.clone(), subs.clone());
        let on_frame: Arc<dyn Fn(Vec<u8>, bool) + Send + Sync> = Arc::new(move |f, key| {
            use std::sync::atomic::Ordering::SeqCst;
            g2.store(true, SeqCst);
            if key {
                s2.store(true, SeqCst);
            }
            if s2.load(SeqCst) {
                let f = Arc::new(f);
                for r in subs2.lock().unwrap().iter() {
                    r.push(f.clone());
                }
            }
        });
        let started = std::time::Instant::now();
        let res = puller(url.clone(), on_frame).await;
        if started.elapsed() > Duration::from_secs(30) {
            backoff = Duration::from_secs(1);
        }
        if !got.load(std::sync::atomic::Ordering::SeqCst) {
            if let Some(main) = fallback.take() {
                log::warn!("live view: sub-stream for {k} gave no video; using the main stream");
                url = main;
                backoff = Duration::from_secs(1);
                continue;
            }
        }
        log::warn!("live view: pull {k} ended ({}); retry in {backoff:?}", res.err().unwrap_or_else(|| "closed".into()));
        tokio::time::sleep(backoff).await;
        backoff = (backoff * 2).min(Duration::from_secs(30));
    }
}

/// H.264 keyframe: an IDR NAL (type 5) in the Annex-B access unit.
pub fn has_idr(au: &[u8]) -> bool {
    let mut i = 0;
    while i + 3 < au.len() {
        if au[i] == 0 && au[i + 1] == 0 && au[i + 2] == 1 {
            if au[i + 3] & 0x1f == 5 {
                return true;
            }
            i += 3;
        } else {
            i += 1;
        }
    }
    false
}

/// The real puller: retina RTSP (TCP), H.264 in Annex-B with parameter
/// sets before each keyframe.
pub fn retina_puller() -> Puller {
    Arc::new(|raw: String, on_frame: Arc<dyn Fn(Vec<u8>, bool) + Send + Sync>| {
        Box::pin(async move {
            let mut u = url::Url::parse(&raw).map_err(|e| e.to_string())?;
            let creds = (!u.username().is_empty()).then(|| {
                let dec = |s: &str| url::form_urlencoded::parse(format!("x={s}").as_bytes()).next().map(|(_, v)| v.into_owned()).unwrap_or_default();
                retina::client::Credentials { username: dec(u.username()), password: dec(u.password().unwrap_or("")) }
            });
            let _ = u.set_username("");
            let _ = u.set_password(None);
            let opts = SessionOptions::default().creds(creds).user_agent("nightwatch-node".into()).session_group(Arc::new(SessionGroup::default()));
            let mut s = tokio::time::timeout(Duration::from_secs(10), retina::client::Session::describe(u, opts)).await.map_err(|_| "describe timeout".to_string())?.map_err(|e| e.to_string())?;
            let i = s.streams().iter().position(|st| st.media() == "video" && st.encoding_name() == "h264").ok_or("no H264 media in stream")?;
            s.setup(i, SetupOptions::default().transport(Transport::Tcp(Default::default())).frame_format(FrameFormat::SIMPLE)).await.map_err(|e| e.to_string())?;
            let mut d = s.play(PlayOptions::default()).await.map_err(|e| e.to_string())?.demuxed().map_err(|e| e.to_string())?;
            loop {
                match tokio::time::timeout(Duration::from_secs(10), d.next()).await {
                    Err(_) => return Err("no data for 10 s".into()),
                    Ok(None) => return Ok(()),
                    Ok(Some(Err(e))) => return Err(e.to_string()),
                    Ok(Some(Ok(CodecItem::VideoFrame(f)))) => {
                        let key = f.is_random_access_point();
                        on_frame(f.into_data(), key);
                    }
                    Ok(Some(Ok(_))) => {}
                }
            }
        })
    })
}

/// Keep the camera set in step with the backend (ETag, 304 when unchanged).
pub async fn poll_assignments(live: Arc<Live>, api: crate::api::Api, every: Duration) {
    let mut etag = String::new();
    loop {
        match api.get_etag("/internal/assignments", &etag).await {
            Ok(Some((body, tag))) => {
                etag = tag;
                let cams: Vec<(String, String)> = body["assignments"]
                    .as_array()
                    .map(|a| {
                        a.iter()
                            .filter(|x| x["ingest_mode"] == "rtsp_pull")
                            .filter_map(|x| Some((x["camera_id"].as_str()?.to_string(), x["rtsp_url"].as_str().filter(|u| !u.is_empty())?.to_string())))
                            .collect()
                    })
                    .unwrap_or_default();
                log::info!("live view: {} camera(s) available", cams.len());
                live.set_assigned(cams);
            }
            Ok(None) => {}
            Err(e) => log::warn!("assignments fetch failed: {e}"),
        }
        tokio::time::sleep(every).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[test]
    fn substreams_and_idr() {
        assert_eq!(substream_url("rtsp://h/Streaming/Channels/101").as_deref(), Some("rtsp://h/Streaming/Channels/102"));
        assert_eq!(substream_url("rtsp://h/cam/realmonitor?channel=1&subtype=0").as_deref(), Some("rtsp://h/cam/realmonitor?channel=1&subtype=1"));
        assert_eq!(substream_url("rtsp://h/media/video1").as_deref(), Some("rtsp://h/media/video2"));
        assert_eq!(substream_url("rtsp://h/live"), None);
        assert!(has_idr(&[0, 0, 0, 1, 0x67, 1, 0, 0, 0, 1, 0x65, 9]));
        assert!(!has_idr(&[0, 0, 0, 1, 0x41, 1]));
    }

    fn fake(opens: Arc<AtomicUsize>, frames_for: &'static str) -> Puller {
        Arc::new(move |url: String, on: Arc<dyn Fn(Vec<u8>, bool) + Send + Sync>| {
            let opens = opens.clone();
            Box::pin(async move {
                opens.fetch_add(1, Ordering::SeqCst);
                if !url.contains(frames_for) {
                    return Err("no stream".into());
                }
                on(vec![2], false); // before a keyframe: dropped
                on(vec![1], true);
                loop {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                    on(vec![3], false);
                }
            })
        })
    }

    #[tokio::test]
    async fn pulls_on_demand_falls_back_and_lingers() {
        let opens = Arc::new(AtomicUsize::new(0));
        // Only the main stream (…101) gives video: the sub-stream falls back.
        let live = Live::with_linger(vec![("c".into(), "rtsp://h/Streaming/Channels/101".into())], fake(opens.clone(), "101"), Duration::from_millis(200));
        assert!(live.acquire("x", "main").is_err());
        assert!(!live.pulling("c", "sub"));
        let a = live.acquire("c", "sub").unwrap();
        let b = live.acquire("c", "sub").unwrap();
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert_eq!(opens.load(Ordering::SeqCst), 2, "sub tried once, then main, one pull for two viewers");
        let fa = a.ring.drain();
        assert_eq!(**fa.first().unwrap(), vec![1], "starts at the keyframe");
        assert!(!b.ring.drain().is_empty(), "each viewer gets every frame");
        drop(a);
        drop(b);
        assert!(live.pulling("c", "sub"));
        tokio::time::sleep(Duration::from_millis(350)).await;
        assert!(!live.pulling("c", "sub"), "closed after the linger");
        // Unassigning a camera stops its pull.
        live.set_assigned(vec![("d".into(), "rtsp://h/101".into())]);
        let _d = live.acquire("d", "main").unwrap();
        assert!(live.pulling("d", "main"));
        live.set_assigned(vec![]);
        assert!(!live.pulling("d", "main"));
    }

    /// `NWNODE_TEST_RTSP=rtsp://...` pulls a real H.264 stream through retina.
    #[tokio::test]
    async fn retina_pulls_a_live_stream() {
        let Ok(url) = std::env::var("NWNODE_TEST_RTSP") else { return };
        let got = Arc::new(Mutex::new((0usize, false)));
        let g = got.clone();
        let pull = (retina_puller())(url, Arc::new(move |f: Vec<u8>, key: bool| {
            let mut g = g.lock().unwrap();
            g.0 += 1;
            g.1 |= key && has_idr(&f);
        }));
        let _ = tokio::time::timeout(Duration::from_secs(6), pull).await;
        let (n, idr) = *got.lock().unwrap();
        assert!(n > 20, "frames: {n}");
        assert!(idr, "a keyframe with an IDR NAL");
    }
}
