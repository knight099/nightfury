//! Audio ingest for task agents: run only while a placed agent reads a sound
//! source (demand), never recorded, never uploaded. Each source is decoded by
//! FFmpeg to 16 kHz mono and analysed every 0.48 s: level (dBFS), onset, and
//! the audio classifier's classes when an agent asks for them. The result is
//! one Audio observation into the agents; their events are packaged by a
//! camera of the agent (the camera itself, for camera audio).
//!
//! Sources: a camera's own audio (source id = camera id, its RTSP URL), and
//! node-local microphones in `AUDIO_SOURCES` (`{"mic-gate": "alsa:hw:1,0",
//! "mic-yard": "rtsp://..."}`; `alsa:` / `pulse:` / `avfoundation:` /
//! `dshow:` prefixes pick the FFmpeg input device, anything else is a URL).

use std::collections::{BTreeMap, VecDeque};
use std::io::Read;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use nwframe::audio::{rms_db, s16le_to_f32, Classifier, Onset, PATCH_SAMPLES, SAMPLE_RATE};

pub const HOP_SAMPLES: usize = SAMPLE_RATE * 48 / 100;

/// FFmpeg input arguments for a source spec. Never logged (URLs carry credentials).
pub fn input_args(spec: &str) -> Vec<String> {
    for (prefix, fmt) in [("alsa:", "alsa"), ("pulse:", "pulse"), ("avfoundation:", "avfoundation"), ("dshow:", "dshow")] {
        if let Some(dev) = spec.strip_prefix(prefix) {
            return vec!["-f".into(), fmt.into(), "-i".into(), dev.into()];
        }
    }
    let mut a = Vec::new();
    if spec.starts_with("rtsp://") || spec.starts_with("rtsps://") {
        a.extend(["-rtsp_transport".to_string(), "tcp".to_string()]);
    }
    a.extend(["-i".to_string(), spec.to_string()]);
    a
}

pub fn ffmpeg_args(spec: &str) -> Vec<String> {
    let mut a: Vec<String> = ["-hide_banner", "-loglevel", "error", "-nostdin"].iter().map(|s| s.to_string()).collect();
    a.extend(input_args(spec));
    a.extend(["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"].iter().map(|s| s.to_string()));
    a
}

/// One 0.48 s analysis step over the rolling 0.96 s buffer.
pub struct Analyzer {
    buf: VecDeque<f32>,
    onset: Onset,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Step {
    pub rms_db: f64,
    pub onset: bool,
    pub patch: Option<Vec<f32>>,
}

impl Default for Analyzer {
    fn default() -> Self {
        Analyzer::new()
    }
}

impl Analyzer {
    pub fn new() -> Analyzer {
        // ~10 s of history at one level a hop.
        Analyzer { buf: VecDeque::with_capacity(PATCH_SAMPLES * 2), onset: Onset::new(21, 12.0, -50.0) }
    }

    pub fn push(&mut self, hop: &[f32]) -> Step {
        self.buf.extend(hop.iter().copied());
        while self.buf.len() > PATCH_SAMPLES {
            self.buf.pop_front();
        }
        let level = rms_db(hop);
        let onset = self.onset.update(level);
        let patch = (self.buf.len() == PATCH_SAMPLES).then(|| self.buf.iter().copied().collect());
        Step { rms_db: level, onset, patch }
    }
}

pub struct Stream {
    stop: Arc<AtomicBool>,
    pub spec: String,
}

impl Stream {
    pub fn stop(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

/// Start reading a source on its own thread; `on_step` gets each analysis
/// (with classes when `classify` is on and a classifier is loaded).
pub fn start(
    id: String, spec: String, ffmpeg: String, classifier: Option<Arc<Classifier>>, classify: Arc<AtomicBool>, min_score: f32,
    on_step: Arc<dyn Fn(&str, f64, bool, Vec<(String, f64)>) + Send + Sync>,
) -> Stream {
    let stop = Arc::new(AtomicBool::new(false));
    let s2 = stop.clone();
    let spec2 = spec.clone();
    std::thread::Builder::new()
        .name(format!("audio-{id}"))
        .spawn(move || {
            let mut backoff = 1u64;
            while !s2.load(Ordering::SeqCst) {
                let child = Command::new(&ffmpeg).args(ffmpeg_args(&spec2)).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn();
                let Ok(mut child) = child else {
                    log::warn!("audio source {id}: FFmpeg failed to start");
                    std::thread::sleep(std::time::Duration::from_secs(backoff));
                    backoff = (backoff * 2).min(60);
                    continue;
                };
                let mut out = child.stdout.take().expect("piped stdout");
                let mut an = Analyzer::new();
                let mut bytes = vec![0u8; HOP_SAMPLES * 2];
                let mut got_any = false;
                while !s2.load(Ordering::SeqCst) && out.read_exact(&mut bytes).is_ok() {
                    got_any = true;
                    let step = an.push(&s16le_to_f32(&bytes));
                    let classes = match (&classifier, &step.patch) {
                        (Some(c), Some(p)) if classify.load(Ordering::Relaxed) => c.classify(p, min_score).unwrap_or_default(),
                        _ => Vec::new(),
                    };
                    on_step(&id, step.rms_db, step.onset, classes);
                }
                let _ = child.kill();
                let _ = child.wait();
                if got_any {
                    backoff = 1;
                } else {
                    log::warn!("audio source {id}: no audio (retrying in {backoff}s)");
                    std::thread::sleep(std::time::Duration::from_secs(backoff));
                    backoff = (backoff * 2).min(60);
                }
            }
        })
        .expect("audio thread");
    Stream { stop, spec }
}

/// `AUDIO_SOURCES` JSON object.
pub fn parse_sources(v: &str) -> BTreeMap<String, String> {
    if v.trim().is_empty() {
        return BTreeMap::new();
    }
    serde_json::from_str(v).unwrap_or_else(|e| {
        log::warn!("AUDIO_SOURCES ignored: {e}");
        BTreeMap::new()
    })
}

/// Running streams keyed by source id; `sync` starts and stops them.
#[derive(Default)]
pub struct Streams {
    pub running: Mutex<BTreeMap<String, (Stream, Arc<AtomicBool>)>>,
}

impl Streams {
    /// `wanted`: id -> (spec, classify).
    pub fn sync(
        &self, wanted: BTreeMap<String, (String, bool)>, ffmpeg: &str, classifier: Option<Arc<Classifier>>, min_score: f32,
        on_step: Arc<dyn Fn(&str, f64, bool, Vec<(String, f64)>) + Send + Sync>,
    ) {
        let mut run = self.running.lock().unwrap();
        let stale: Vec<String> = run.iter().filter(|(id, (s, _))| wanted.get(*id).map_or(true, |w| w.0 != s.spec)).map(|(id, _)| id.clone()).collect();
        for id in stale {
            if let Some((s, _)) = run.remove(&id) {
                s.stop();
                log::info!("audio source {id} stopped");
            }
        }
        for (id, (spec, classify)) in wanted {
            if let Some((_, c)) = run.get(&id) {
                c.store(classify, Ordering::Relaxed);
                continue;
            }
            let c = Arc::new(AtomicBool::new(classify));
            let s = start(id.clone(), spec, ffmpeg.to_string(), classifier.clone(), c.clone(), min_score, on_step.clone());
            log::info!("audio source {id} started (analysed on this box, not recorded)");
            run.insert(id, (s, c));
        }
    }

    pub fn ids(&self) -> Vec<String> {
        self.running.lock().unwrap().keys().cloned().collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn args_and_sources() {
        assert_eq!(input_args("alsa:hw:1,0"), vec!["-f", "alsa", "-i", "hw:1,0"]);
        assert_eq!(input_args("rtsp://cam/1")[..2], ["-rtsp_transport", "tcp"]);
        let a = ffmpeg_args("file.wav");
        assert!(a.ends_with(&["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"].map(String::from)));
        let s = parse_sources(r#"{"mic-a": "alsa:hw:0"}"#);
        assert_eq!(s["mic-a"], "alsa:hw:0");
        assert!(parse_sources("not json").is_empty());
        assert!(parse_sources("").is_empty());
    }

    #[test]
    fn analyzer_levels_onset_and_patch() {
        let mut an = Analyzer::new();
        let quiet = vec![0.001f32; HOP_SAMPLES];
        let loud: Vec<f32> = (0..HOP_SAMPLES).map(|i| 0.5 * ((i as f32) * 0.3).sin()).collect();
        let mut first = an.push(&quiet);
        assert!(first.patch.is_none() && !first.onset);
        for _ in 0..4 {
            first = an.push(&quiet);
        }
        assert!(first.patch.is_some(), "0.96 s buffered");
        let s = an.push(&loud);
        assert!(s.onset && s.rms_db > -10.0);
    }

    #[test]
    fn ffmpeg_file_source_end_to_end() {
        // A 2 s 1 kHz tone through the real FFmpeg, if present.
        if Command::new("ffmpeg").arg("-version").output().is_err() {
            return;
        }
        let d = tempfile::tempdir().unwrap();
        let wav = d.path().join("t.wav");
        let ok = Command::new("ffmpeg")
            .args(["-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=1000:duration=2", "-y"])
            .arg(&wav)
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !ok {
            return;
        }
        let steps = Arc::new(Mutex::new(Vec::new()));
        let s2 = steps.clone();
        let stream = start(
            "f".into(), wav.to_string_lossy().into(), "ffmpeg".into(), None, Arc::new(AtomicBool::new(false)), 0.3,
            Arc::new(move |_, db, _, _| s2.lock().unwrap().push(db)),
        );
        let t0 = std::time::Instant::now();
        while steps.lock().unwrap().len() < 4 && t0.elapsed().as_secs() < 10 {
            std::thread::sleep(std::time::Duration::from_millis(50));
        }
        stream.stop();
        let v = steps.lock().unwrap().clone();
        assert!(v.len() >= 4, "{v:?}");
        // FFmpeg's sine source is 1/8 full scale: about -21 dBFS.
        assert!(v.iter().all(|db| (*db + 21.1).abs() < 1.5), "{v:?}");
    }
}
