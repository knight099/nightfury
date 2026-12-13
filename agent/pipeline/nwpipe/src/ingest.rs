//! FFmpeg per camera: sub-stream guess, hardware decoder choice, reconnect
//! (`stream_ingest.py`, `hw_decode.py`).

use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::OnceLock;

use regex::Regex;

use crate::config::Config;
use crate::models::CameraConfig;

fn rules() -> &'static [(Regex, &'static str)] {
    static R: OnceLock<Vec<(Regex, &'static str)>> = OnceLock::new();
    R.get_or_init(|| {
        vec![
            // Hikvision: 101 main, 102 sub.
            (Regex::new(r"(/Streaming/[Cc]hannels/\d*?)01($|[/?])").unwrap(), "${1}02${2}"),
            // Dahua / CP Plus: subtype=0 main, 1 sub.
            (Regex::new(r"([?&]subtype=)0($|&)").unwrap(), "${1}1${2}"),
            // Uniview: video1 main, video2 sub.
            (Regex::new(r"(/media/video)1($|[/?])").unwrap(), "${1}2${2}"),
        ]
    })
}

/// Best-guess sub-stream URL for a main-stream RTSP URL, or None.
pub fn substream_url(url: Option<&str>) -> Option<String> {
    let url = url.filter(|u| !u.is_empty())?;
    for (re, rep) in rules() {
        if re.is_match(url) {
            let g = re.replacen(url, 1, *rep).into_owned();
            if g != url {
                return Some(g);
            }
        }
    }
    None
}

pub const DECODERS: [&str; 6] = ["vaapi", "qsv", "cuda", "v4l2m2m", "videotoolbox", "d3d11va"];

fn hwaccels(ffmpeg: &str) -> &'static Vec<String> {
    static H: OnceLock<Vec<String>> = OnceLock::new();
    H.get_or_init(|| {
        let mut names = Vec::new();
        match Command::new(ffmpeg).args(["-hide_banner", "-hwaccels"]).output() {
            Ok(o) => {
                let text = String::from_utf8_lossy(&o.stdout);
                names.extend(text.lines().skip(1).map(str::trim).filter(|l| !l.is_empty()).map(str::to_string));
                if let Ok(d) = Command::new(ffmpeg).args(["-hide_banner", "-decoders"]).output() {
                    if String::from_utf8_lossy(&d.stdout).contains("h264_v4l2m2m") {
                        names.push("v4l2m2m".into());
                    }
                }
            }
            Err(e) => log::warn!("could not list FFmpeg hardware decoders ({e}); decoding in software"),
        }
        names
    })
}

fn render_node() -> Option<String> {
    let mut nodes: Vec<String> = std::fs::read_dir("/dev/dri")
        .ok()?
        .filter_map(|e| e.ok()?.file_name().into_string().ok())
        .filter(|n| n.starts_with("renderD"))
        .map(|n| format!("/dev/dri/{n}"))
        .collect();
    nodes.sort();
    nodes.into_iter().next()
}

fn has_device(name: &str) -> bool {
    match name {
        "vaapi" | "qsv" => match render_node() {
            None => false,
            Some(node) => {
                name == "vaapi" || {
                    let card = Path::new(&node).file_name().unwrap().to_string_lossy().to_string();
                    std::fs::read_to_string(format!("/sys/class/drm/{card}/device/vendor")).map(|v| v.trim().to_lowercase() == "0x8086").unwrap_or(false)
                }
            }
        },
        "cuda" => Path::new("/dev/nvidia0").exists() || cfg!(windows),
        "v4l2m2m" => ["/dev/video10", "/dev/video-dec0"].iter().any(|p| Path::new(p).exists()),
        "videotoolbox" => cfg!(target_os = "macos"),
        "d3d11va" => cfg!(windows),
        _ => false,
    }
}

pub fn choose_decoder(mode: &str, ffmpeg: &str) -> Option<String> {
    let mode = mode.to_lowercase();
    if ["off", "", "none", "software"].contains(&mode.as_str()) {
        return None;
    }
    let have = hwaccels(ffmpeg);
    if mode != "auto" {
        if !DECODERS.contains(&mode.as_str()) {
            log::warn!("HW_DECODE={mode} unknown (one of {}); decoding in software", DECODERS.join(", "));
            return None;
        }
        if !have.contains(&mode) {
            log::warn!("HW_DECODE={mode}: this FFmpeg build lacks it; decoding in software");
            return None;
        }
        return Some(mode);
    }
    ["cuda", "qsv", "vaapi", "v4l2m2m", "videotoolbox", "d3d11va"].iter().find(|n| have.iter().any(|h| h == *n) && has_device(n)).map(|s| s.to_string())
}

pub fn decoder_args(name: Option<&str>) -> Vec<String> {
    match name {
        None => vec![],
        Some("vaapi") => {
            let mut a = vec!["-hwaccel".into(), "vaapi".into()];
            if let Some(n) = render_node() {
                a.extend(["-hwaccel_device".into(), n]);
            }
            a
        }
        Some("v4l2m2m") => vec!["-c:v".into(), "h264_v4l2m2m".into()],
        Some(n) => vec!["-hwaccel".into(), n.into()],
    }
}

pub struct Ingest {
    pub cam: CameraConfig,
    ffmpeg: String,
    width: usize,
    height: usize,
    fps: u32,
    pub substream: Option<String>,
    pub hw: Option<String>,
    pub child: Option<Child>,
    pub reconnects: u32,
    pub max_reconnects: u32,
    /// `RTSP_CLIENT=retina`: the RTSP session runs in Rust (rtsp.rs).
    pub retina: bool,
}

impl Ingest {
    pub fn new(cam: &CameraConfig, cfg: &Config) -> Ingest {
        let substream = if cfg.use_substream && cam.ingest_mode == "rtsp_pull" { substream_url(cam.rtsp_url.as_deref()) } else { None };
        Ingest {
            cam: cam.clone(),
            ffmpeg: cfg.ffmpeg_path.clone(),
            width: cfg.frame_width,
            height: cfg.frame_height,
            fps: cfg.max_decode_fps,
            substream,
            hw: choose_decoder(&cfg.hw_decode, &cfg.ffmpeg_path),
            child: None,
            reconnects: 0,
            max_reconnects: 5,
            retina: cfg.rtsp_client == "retina" && cam.ingest_mode == "rtsp_pull",
        }
    }

    pub fn decoder(&self) -> String {
        self.hw.clone().unwrap_or_else(|| "software".into())
    }

    fn source(&self) -> String {
        if self.cam.ingest_mode == "rtsp_pull" {
            self.substream.clone().or_else(|| self.cam.rtsp_url.clone()).unwrap_or_default()
        } else {
            format!("rtmp://localhost/live/{}", self.cam.stream_key.clone().unwrap_or_default())
        }
    }

    pub fn args(&self) -> Vec<String> {
        self.args_for(None)
    }

    /// FFmpeg arguments; `retina_format` = the elementary stream format
    /// when the RTSP session runs in Rust and FFmpeg reads stdin.
    pub fn args_for(&self, retina_format: Option<&str>) -> Vec<String> {
        let mut a: Vec<String> = vec!["-hide_banner".into(), "-loglevel".into(), "error".into()];
        if self.cam.ingest_mode == "rtsp_pull" && retina_format.is_none() {
            a.extend(["-rtsp_transport", "tcp", "-timeout", "5000000"].map(String::from));
        }
        a.extend(decoder_args(self.hw.as_deref()));
        match retina_format {
            Some(f) => a.extend(crate::rtsp::decode_args(f)),
            None => a.extend(["-i".into(), self.source()]),
        }
        a.extend([
            "-f".into(),
            "rawvideo".into(),
            "-pix_fmt".into(),
            "bgr24".into(),
            "-s".into(),
            format!("{}x{}", self.width, self.height),
            "-r".into(),
            self.fps.to_string(),
            "-an".into(),
            "pipe:1".into(),
        ]);
        a
    }

    /// Start FFmpeg; returns its stdout for the frame loop.
    pub fn start(&mut self) -> std::io::Result<std::process::ChildStdout> {
        self.stop();
        if self.retina {
            let session = crate::rtsp::open(&self.source(), std::time::Duration::from_secs(10)).map_err(std::io::Error::other)?;
            log::info!(
                "[{}] RTSP session in Rust ({}, {}), FFmpeg decodes ({})",
                self.cam.name,
                if self.substream.is_some() { "sub-stream" } else { "main stream" },
                session.format,
                self.decoder()
            );
            let mut child = Command::new(&self.ffmpeg)
                .args(self.args_for(Some(session.format)))
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()?;
            crate::rtsp::pump(session, child.stdin.take().expect("piped stdin"));
            let out = child.stdout.take().expect("piped stdout");
            self.child = Some(child);
            return Ok(out);
        }
        log::info!("[{}] Starting FFmpeg ({}, {})", self.cam.name, if self.substream.is_some() { "sub-stream" } else { "main stream" }, self.decoder());
        let mut child = Command::new(&self.ffmpeg).args(self.args()).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn()?;
        let out = child.stdout.take().expect("piped stdout");
        self.child = Some(child);
        Ok(out)
    }

    pub fn stop(&mut self) {
        if let Some(mut c) = self.child.take() {
            let _ = c.kill();
            let _ = c.wait();
        }
    }

    pub fn is_running(&mut self) -> bool {
        matches!(self.child.as_mut().map(|c| c.try_wait()), Some(Ok(None)))
    }

    /// What to do after a stream ended with `frames` frames read: drop the
    /// hardware decoder, then the sub-stream, then back off. Returns the wait
    /// before restarting, or None when reconnects are used up.
    pub fn next_attempt(&mut self, frames: u64) -> Option<f64> {
        if self.hw.is_some() && frames == 0 {
            log::warn!("[{}] {} decoding gave no video; decoding in software", self.cam.name, self.decoder());
            self.hw = None;
            return Some(0.0);
        }
        if self.substream.is_some() && frames == 0 {
            log::warn!("[{}] Sub-stream gave no video; using main stream", self.cam.name);
            self.substream = None;
            return Some(0.0);
        }
        if frames > 0 {
            self.reconnects = 0;
        }
        self.reconnects += 1;
        if self.reconnects > self.max_reconnects {
            log::error!("[{}] Max reconnects exceeded", self.cam.name);
            return None;
        }
        let wait = (5 * self.reconnects).min(30) as f64;
        log::warn!("[{}] Reconnecting in {wait}s (attempt {})", self.cam.name, self.reconnects);
        Some(wait)
    }
}

impl Drop for Ingest {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn substreams() {
        assert_eq!(substream_url(Some("rtsp://h/Streaming/Channels/101")).as_deref(), Some("rtsp://h/Streaming/Channels/102"));
        assert_eq!(substream_url(Some("rtsp://h/Streaming/channels/1601?x=1")).as_deref(), Some("rtsp://h/Streaming/channels/1602?x=1"));
        assert_eq!(substream_url(Some("rtsp://h/cam/realmonitor?channel=1&subtype=0")).as_deref(), Some("rtsp://h/cam/realmonitor?channel=1&subtype=1"));
        assert_eq!(substream_url(Some("rtsp://h/cam/realmonitor?subtype=0&channel=1")).as_deref(), Some("rtsp://h/cam/realmonitor?subtype=1&channel=1"));
        assert_eq!(substream_url(Some("rtsp://h/media/video1")).as_deref(), Some("rtsp://h/media/video2"));
        assert_eq!(substream_url(Some("rtsp://h/live")), None);
        assert_eq!(substream_url(None), None);
    }

    #[test]
    fn decoder_args_by_name() {
        assert!(decoder_args(None).is_empty());
        assert_eq!(decoder_args(Some("v4l2m2m")), vec!["-c:v", "h264_v4l2m2m"]);
        assert_eq!(decoder_args(Some("cuda")), vec!["-hwaccel", "cuda"]);
        assert_eq!(choose_decoder("off", "ffmpeg"), None);
        assert_eq!(choose_decoder("bogus", "ffmpeg"), None);
    }
}

#[cfg(test)]
mod retina_tests {
    use super::*;
    use std::io::Read;

    /// Rust RTSP session -> FFmpeg decode -> BGR frames (NWPIPE_TEST_RTSP=rtsp://...).
    #[test]
    fn retina_ingest_decodes_frames() {
        let Ok(url) = std::env::var("NWPIPE_TEST_RTSP") else { return };
        std::env::set_var("RTSP_CLIENT", "retina");
        std::env::set_var("USE_SUBSTREAM", "false");
        std::env::set_var("HW_DECODE", "off");
        let cfg = Config::from_env();
        let cam = CameraConfig::from_assignment(&serde_json::json!({"camera_id": "c", "org_id": "o", "ingest_mode": "rtsp_pull", "rtsp_url": url})).unwrap();
        let mut ing = Ingest::new(&cam, &cfg);
        assert!(ing.retina);
        assert!(!ing.args_for(Some("h264")).iter().any(|a| a.contains("rtsp")), "no URL on FFmpeg's command line");
        let mut out = ing.start().expect("start");
        let mut frame = vec![0u8; cfg.frame_width * cfg.frame_height * 3];
        for _ in 0..3 {
            out.read_exact(&mut frame).expect("a decoded frame");
        }
        assert!(frame.iter().any(|b| *b != 0));
        ing.stop();
    }
}
