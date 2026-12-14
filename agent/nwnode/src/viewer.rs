//! WebRTC live view (Go `webrtcsignal`), on webrtc-rs: the backend forwards a
//! browser's SDP offer with a signed view token over the control socket; the
//! box verifies the token (fails closed without STREAM_TOKEN_SECRET), checks
//! the camera is placed here, reserves one of `MAX_SESSIONS` slots, opens
//! (or shares) the camera's pull and answers. Media flows browser ⇄ box
//! (STUN, then the deployment's TURN); the backend sees only signaling.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use bytes::Bytes;
use hmac::{Hmac, Mac};
use sha2::Sha256;
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_H264};
use webrtc::api::APIBuilder;
use webrtc::ice_transport::ice_server::RTCIceServer;
use webrtc::interceptor::registry::Registry;
use webrtc::media::Sample;
use webrtc::peer_connection::configuration::RTCConfiguration;
use webrtc::peer_connection::peer_connection_state::RTCPeerConnectionState;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::peer_connection::RTCPeerConnection;
use webrtc::rtp_transceiver::rtp_codec::{RTCRtpCodecCapability, RTCRtpCodecParameters, RTPCodecType};
use webrtc::track::track_local::track_local_static_sample::TrackLocalStaticSample;
use webrtc::track::track_local::TrackLocal;

use crate::live::{has_idr, Lease, Live};

pub const MAX_SESSIONS: usize = 6;
const FPS: u32 = 25;
const FMTP: &str = "level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f";

pub struct Viewer {
    secret: String,
    live: Arc<Live>,
    ice: Vec<String>,
    active: Arc<AtomicUsize>,
    pub max_sessions: usize,
}

/// Backend `sign_stream_token`: "<expires_unix>.<hex hmac_sha256(secret, cam:expires)>".
pub fn verify_token(secret: &str, camera: &str, token: &str, now: i64) -> bool {
    let Some((exp, mac)) = token.split_once('.') else { return false };
    let Ok(exp) = exp.parse::<i64>() else { return false };
    if now > exp {
        return false;
    }
    let Ok(mac) = hex::decode(mac) else { return false };
    let mut m = Hmac::<Sha256>::new_from_slice(secret.as_bytes()).expect("hmac key");
    m.update(format!("{camera}:{exp}").as_bytes());
    m.verify_slice(&mac).is_ok()
}

#[allow(dead_code)] // used by tests
pub fn sign_token(secret: &str, camera: &str, exp: i64) -> String {
    let mut m = Hmac::<Sha256>::new_from_slice(secret.as_bytes()).expect("hmac key");
    m.update(format!("{camera}:{exp}").as_bytes());
    format!("{exp}.{}", hex::encode(m.finalize().into_bytes()))
}

struct Slot(Arc<AtomicUsize>);

impl Drop for Slot {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

fn now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs() as i64).unwrap_or(0)
}

impl Viewer {
    pub fn new(secret: &str, live: Arc<Live>, ice: Vec<String>) -> Viewer {
        Viewer { secret: secret.to_string(), live, ice, active: Arc::default(), max_sessions: MAX_SESSIONS }
    }

    #[allow(dead_code)] // used by tests
    pub fn active(&self) -> usize {
        self.active.load(Ordering::SeqCst)
    }

    fn reserve(&self) -> Option<Slot> {
        let mut cur = self.active.load(Ordering::SeqCst);
        loop {
            if cur >= self.max_sessions {
                return None;
            }
            match self.active.compare_exchange(cur, cur + 1, Ordering::SeqCst, Ordering::SeqCst) {
                Ok(_) => return Some(Slot(self.active.clone())),
                Err(x) => cur = x,
            }
        }
    }

    /// Answer one offer (raw SDP in, raw SDP out).
    pub async fn handle_offer(&self, camera: &str, token: &str, quality: &str, offer: &str) -> Result<String, String> {
        if self.secret.is_empty() {
            return Err("view token secret not configured".into());
        }
        if !verify_token(&self.secret, camera, token, now()) {
            return Err("invalid view token".into());
        }
        if !self.live.known(camera) {
            return Err("camera not on relay".into());
        }
        let slot = self.reserve().ok_or("too many concurrent live-view sessions")?;
        let lease = self.live.acquire(camera, quality).map_err(|_| "camera not on relay".to_string())?;
        let (pc, track) = self.peer(camera).await?;
        let desc = RTCSessionDescription::offer(offer.to_string()).map_err(|e| format!("set remote: {e}"))?;
        if let Err(e) = pc.set_remote_description(desc).await {
            let _ = pc.close().await;
            return Err(format!("set remote: {e}"));
        }
        let answer = match pc.create_answer(None).await {
            Ok(a) => a,
            Err(e) => {
                let _ = pc.close().await;
                return Err(format!("create answer failed: {e}"));
            }
        };
        let mut gathered = pc.gathering_complete_promise().await;
        if let Err(e) = pc.set_local_description(answer).await {
            let _ = pc.close().await;
            return Err(format!("set local failed: {e}"));
        }
        let _ = tokio::time::timeout(Duration::from_secs(10), gathered.recv()).await;
        let sdp = pc.local_description().await.map(|d| d.sdp).ok_or("no local description")?;
        tokio::spawn(pump(pc, track, lease, slot));
        Ok(sdp)
    }

    async fn peer(&self, camera: &str) -> Result<(Arc<RTCPeerConnection>, Arc<TrackLocalStaticSample>), String> {
        let cap = RTCRtpCodecCapability { mime_type: MIME_TYPE_H264.to_owned(), clock_rate: 90000, channels: 0, sdp_fmtp_line: FMTP.to_owned(), rtcp_feedback: vec![] };
        let mut m = MediaEngine::default();
        m.register_codec(RTCRtpCodecParameters { capability: cap.clone(), payload_type: 96, ..Default::default() }, RTPCodecType::Video).map_err(|e| format!("codec registration failed: {e}"))?;
        let reg = register_default_interceptors(Registry::new(), &mut m).map_err(|e| format!("peer connection failed: {e}"))?;
        let api = APIBuilder::new().with_media_engine(m).with_interceptor_registry(reg).build();
        let cfg = RTCConfiguration { ice_servers: vec![RTCIceServer { urls: self.ice.clone(), ..Default::default() }], ..Default::default() };
        let pc = Arc::new(api.new_peer_connection(cfg).await.map_err(|e| format!("peer connection failed: {e}"))?);
        let track = Arc::new(TrackLocalStaticSample::new(cap, "video".into(), format!("nightwatch-{camera}")));
        let sender = match pc.add_track(track.clone() as Arc<dyn TrackLocal + Send + Sync>).await {
            Ok(s) => s,
            Err(e) => {
                let _ = pc.close().await;
                return Err(format!("add track failed: {e}"));
            }
        };
        // Drain RTCP so the interceptors (NACK, reports) keep working.
        tokio::spawn(async move {
            let mut buf = vec![0u8; 1500];
            while sender.read(&mut buf).await.is_ok() {}
        });
        Ok((pc, track))
    }
}

/// Write the camera's frames to the track until the peer goes away; holds
/// the session slot and the pull lease for the life of the stream. Frames
/// go in order; a viewer that falls behind skips to the latest keyframe.
async fn pump(pc: Arc<RTCPeerConnection>, track: Arc<TrackLocalStaticSample>, mut lease: Lease, _slot: Slot) {
    let dur = Duration::from_secs(1) / FPS;
    let started = tokio::time::Instant::now();
    let mut connected = false;
    loop {
        match pc.connection_state() {
            RTCPeerConnectionState::Failed | RTCPeerConnectionState::Closed | RTCPeerConnectionState::Disconnected => break,
            RTCPeerConnectionState::Connected => connected = true,
            _ => {}
        }
        if !connected && started.elapsed() > Duration::from_secs(30) {
            break;
        }
        let _ = tokio::time::timeout(dur, lease.ring.notify.notified()).await;
        let mut frames = lease.ring.drain();
        if frames.len() > 2 * FPS as usize {
            if let Some(k) = frames.iter().rposition(|f| has_idr(f)) {
                frames.drain(..k);
            } else {
                frames.drain(..frames.len() - 1);
            }
        }
        if !connected {
            continue;
        }
        for f in frames {
            let s = Sample { data: Bytes::copy_from_slice(&f), duration: dur, ..Default::default() };
            if track.write_sample(&s).await.is_err() {
                let _ = pc.close().await;
                lease.release();
                return;
            }
        }
    }
    let _ = pc.close().await;
    lease.release();
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::live::Puller;
    use std::sync::atomic::AtomicBool;

    #[test]
    fn tokens() {
        let t = sign_token("s", "cam1", 2_000_000_000);
        assert!(verify_token("s", "cam1", &t, 1_000));
        assert!(!verify_token("s", "cam2", &t, 1_000));
        assert!(!verify_token("x", "cam1", &t, 1_000));
        assert!(!verify_token("s", "cam1", &t, 2_000_000_001), "expired");
        assert!(!verify_token("s", "cam1", "garbage", 1_000));
    }

    fn fake_puller(stop: Arc<AtomicBool>) -> Puller {
        // A tiny valid-looking H.264 stream: SPS, PPS, IDR then P slices.
        Arc::new(move |_url: String, on: Arc<dyn Fn(Vec<u8>, bool) + Send + Sync>| {
            let stop = stop.clone();
            Box::pin(async move {
                let idr = vec![0, 0, 0, 1, 0x67, 0x42, 0xe0, 0x1f, 0xda, 0, 0, 0, 1, 0x68, 0xce, 0x3c, 0x80, 0, 0, 0, 1, 0x65, 0x88, 0x84, 0x00, 0x33];
                let p = vec![0, 0, 0, 1, 0x41, 0x9a, 0x02, 0x03];
                let mut n = 0u32;
                while !stop.load(Ordering::SeqCst) {
                    if n % 25 == 0 { on(idr.clone(), true) } else { on(p.clone(), false) }
                    n += 1;
                    tokio::time::sleep(Duration::from_millis(40)).await;
                }
                Ok(())
            })
        })
    }

    async fn browser() -> (Arc<RTCPeerConnection>, String) {
        let mut m = MediaEngine::default();
        m.register_default_codecs().unwrap();
        let reg = register_default_interceptors(Registry::new(), &mut m).unwrap();
        let api = APIBuilder::new().with_media_engine(m).with_interceptor_registry(reg).build();
        let pc = Arc::new(api.new_peer_connection(RTCConfiguration::default()).await.unwrap());
        pc.add_transceiver_from_kind(
            RTPCodecType::Video,
            Some(webrtc::rtp_transceiver::RTCRtpTransceiverInit { direction: webrtc::rtp_transceiver::rtp_transceiver_direction::RTCRtpTransceiverDirection::Recvonly, send_encodings: vec![] }),
        )
        .await
        .unwrap();
        let offer = pc.create_offer(None).await.unwrap();
        let mut g = pc.gathering_complete_promise().await;
        pc.set_local_description(offer).await.unwrap();
        let _ = g.recv().await;
        let sdp = pc.local_description().await.unwrap().sdp;
        (pc, sdp)
    }

    #[tokio::test]
    async fn refuses_bad_tokens_unknown_cameras_and_missing_secret() {
        let live = Live::new(vec![("cam1".into(), "rtsp://x".into())], fake_puller(Arc::default()));
        let v = Viewer::new("", live.clone(), vec![]);
        assert_eq!(v.handle_offer("cam1", "t", "main", "x").await.unwrap_err(), "view token secret not configured");
        let v = Viewer::new("s", live.clone(), vec![]);
        assert_eq!(v.handle_offer("cam1", "1.ab", "main", "x").await.unwrap_err(), "invalid view token");
        let t = sign_token("s", "nope", now() + 60);
        assert_eq!(v.handle_offer("nope", &t, "main", "x").await.unwrap_err(), "camera not on relay");
        assert_eq!(v.active(), 0);
        assert!(!live.pulling("nope", "main"));
    }

    /// A local "browser" peer receives H.264 RTP from the box over loopback ICE.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn browser_receives_video_and_slot_is_released() {
        let stop = Arc::new(AtomicBool::new(false));
        let live = Live::with_linger(vec![("cam1".into(), "rtsp://x".into())], fake_puller(stop.clone()), Duration::from_millis(100));
        let v = Viewer::new("s", live.clone(), vec![]);
        let (browser, offer) = browser().await;
        let got = Arc::new(AtomicUsize::new(0));
        let g2 = got.clone();
        browser.on_track(Box::new(move |track, _, _| {
            let g2 = g2.clone();
            Box::pin(async move {
                assert!(track.codec().capability.mime_type.eq_ignore_ascii_case(MIME_TYPE_H264));
                while track.read_rtp().await.is_ok() {
                    g2.fetch_add(1, Ordering::SeqCst);
                }
            })
        }));
        let answer = v.handle_offer("cam1", &sign_token("s", "cam1", now() + 60), "main", &offer).await.unwrap();
        assert!(answer.contains("H264"));
        assert_eq!(v.active(), 1);
        browser.set_remote_description(RTCSessionDescription::answer(answer).unwrap()).await.unwrap();
        for _ in 0..200 {
            if got.load(Ordering::SeqCst) > 10 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(got.load(Ordering::SeqCst) > 10, "RTP packets received: {}", got.load(Ordering::SeqCst));
        browser.close().await.unwrap();
        for _ in 0..200 {
            if v.active() == 0 && !live.pulling("cam1", "main") {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert_eq!(v.active(), 0, "slot released when the viewer left");
        assert!(!live.pulling("cam1", "main"), "pull closed after the linger");
        stop.store(true, Ordering::SeqCst);
    }
}
