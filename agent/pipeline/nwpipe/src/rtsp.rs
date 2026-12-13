//! Pure-Rust RTSP ingest (`RTSP_CLIENT=retina`): the RTSP session, RTP
//! depacketising and H.264/H.265 framing run in Rust (the `retina` crate);
//! FFmpeg only decodes the Annex-B elementary stream from stdin. The default
//! (`ffmpeg`) keeps FFmpeg's own RTSP client.
//!
//! What it changes: RTSP quirks are handled (and logged) in our process,
//! credentials never appear on a command line, and the session survives an
//! FFmpeg decoder restart. TCP interleaved transport, as with FFmpeg.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{sync_channel, Receiver};
use std::sync::Arc;
use std::time::Duration;

use futures::StreamExt;
use retina::client::{Credentials, PlayOptions, SessionGroup, SessionOptions, SetupOptions, Transport};
use retina::codec::{CodecItem, FrameFormat};

/// The URL without its user:password, and those as retina credentials.
pub fn split_creds(raw: &str) -> Result<(url::Url, Option<Credentials>), String> {
    let mut u = url::Url::parse(raw).map_err(|e| format!("bad RTSP URL: {e}"))?;
    let creds = if u.username().is_empty() {
        None
    } else {
        let dec = |s: &str| url::form_urlencoded::parse(format!("x={s}").as_bytes()).next().map(|(_, v)| v.into_owned()).unwrap_or_default();
        Some(Credentials { username: dec(u.username()), password: dec(u.password().unwrap_or("")) })
    };
    let _ = u.set_username("");
    let _ = u.set_password(None);
    Ok((u, creds))
}

/// FFmpeg's input format for a retina encoding name.
pub fn ffmpeg_format(encoding: &str) -> Option<&'static str> {
    match encoding {
        "h264" => Some("h264"),
        "h265" => Some("hevc"),
        _ => None,
    }
}

pub struct Session {
    pub format: &'static str,
    pub frames: Receiver<Vec<u8>>,
    stop: Arc<AtomicBool>,
}

impl Session {
    pub fn stop(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        self.stop();
    }
}

/// Open the session (DESCRIBE, SETUP of the first H.264/H.265 stream,
/// PLAY) on its own thread; returns once it is playing, or the error.
/// Annex-B access units (parameter sets before each key frame) arrive on
/// `frames`; when the receiver falls 120 frames behind, frames are dropped
/// until the next key frame.
pub fn open(raw_url: &str, timeout: Duration) -> Result<Session, String> {
    let (url, creds) = split_creds(raw_url)?;
    let (ready_tx, ready_rx) = sync_channel::<Result<&'static str, String>>(1);
    let (tx, rx) = sync_channel::<Vec<u8>>(120);
    let stop = Arc::new(AtomicBool::new(false));
    let s2 = stop.clone();
    std::thread::Builder::new()
        .name("rtsp".into())
        .spawn(move || {
            let rt = match tokio::runtime::Builder::new_current_thread().enable_all().build() {
                Ok(r) => r,
                Err(e) => {
                    let _ = ready_tx.send(Err(e.to_string()));
                    return;
                }
            };
            rt.block_on(async move {
                let opts = SessionOptions::default().creds(creds).user_agent("nightwatch-nwpipe".into()).session_group(Arc::new(SessionGroup::default()));
                let res: Result<(), String> = async {
                    let mut session = retina::client::Session::describe(url, opts).await.map_err(|e| e.to_string())?;
                    let (i, fmt) = session
                        .streams()
                        .iter()
                        .enumerate()
                        .find_map(|(i, s)| (s.media() == "video").then(|| ffmpeg_format(s.encoding_name()).map(|f| (i, f))).flatten())
                        .ok_or("no H.264/H.265 video stream")?;
                    session
                        .setup(i, SetupOptions::default().transport(Transport::Tcp(Default::default())).frame_format(FrameFormat::SIMPLE))
                        .await
                        .map_err(|e| e.to_string())?;
                    let mut demuxed = session.play(PlayOptions::default()).await.map_err(|e| e.to_string())?.demuxed().map_err(|e| e.to_string())?;
                    let _ = ready_tx.send(Ok(fmt));
                    let mut skipping = false;
                    while !s2.load(Ordering::SeqCst) {
                        let item = match tokio::time::timeout(Duration::from_secs(10), demuxed.next()).await {
                            Err(_) => return Err("no RTP data for 10 s".into()),
                            Ok(None) => return Ok(()),
                            Ok(Some(Err(e))) => return Err(e.to_string()),
                            Ok(Some(Ok(it))) => it,
                        };
                        if let CodecItem::VideoFrame(f) = item {
                            if skipping && !f.is_random_access_point() {
                                continue;
                            }
                            match tx.try_send(f.into_data()) {
                                Ok(()) => skipping = false,
                                Err(std::sync::mpsc::TrySendError::Full(_)) => skipping = true,
                                Err(std::sync::mpsc::TrySendError::Disconnected(_)) => return Ok(()),
                            }
                        }
                    }
                    Ok(())
                }
                .await;
                if let Err(e) = res {
                    // Before PLAY this reaches open(); after, it ends the stream.
                    if ready_tx.try_send(Err(e.clone())).is_err() {
                        log::warn!("RTSP session ended: {e}");
                    }
                }
            });
        })
        .map_err(|e| e.to_string())?;
    match ready_rx.recv_timeout(timeout) {
        Ok(Ok(format)) => Ok(Session { format, frames: rx, stop }),
        Ok(Err(e)) => Err(e),
        Err(_) => {
            stop.store(true, Ordering::SeqCst);
            Err("RTSP session did not start in time".into())
        }
    }
}

/// FFmpeg arguments that decode the session's elementary stream from stdin.
pub fn decode_args(format: &str) -> Vec<String> {
    ["-use_wallclock_as_timestamps", "1", "-f", format, "-i", "pipe:0"].iter().map(|s| s.to_string()).collect()
}

/// Copy access units into FFmpeg's stdin until either side ends.
pub fn pump(session: Session, mut stdin: std::process::ChildStdin) {
    use std::io::Write;
    std::thread::Builder::new()
        .name("rtsp-pump".into())
        .spawn(move || {
            while let Ok(au) = session.frames.recv() {
                if stdin.write_all(&au).is_err() {
                    break;
                }
            }
            session.stop();
        })
        .expect("pump thread");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn credentials_leave_the_url() {
        let (u, c) = split_creds("rtsp://admin:p%40ss@10.0.0.5:554/Streaming/Channels/101").unwrap();
        assert_eq!(u.as_str(), "rtsp://10.0.0.5:554/Streaming/Channels/101");
        let c = c.unwrap();
        assert_eq!((c.username.as_str(), c.password.as_str()), ("admin", "p@ss"));
        assert!(split_creds("rtsp://10.0.0.5/x").unwrap().1.is_none());
        assert!(split_creds("not a url").is_err());
        assert_eq!(ffmpeg_format("h265"), Some("hevc"));
        assert_eq!(ffmpeg_format("jpeg"), None);
    }

    #[test]
    fn refused_connection_is_an_error() {
        let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = l.local_addr().unwrap().port();
        drop(l);
        assert!(open(&format!("rtsp://127.0.0.1:{port}/x"), Duration::from_secs(5)).is_err());
    }

    /// Against a real RTSP server when one is given (NWPIPE_TEST_RTSP=rtsp://...).
    #[test]
    fn plays_a_real_stream() {
        let Ok(url) = std::env::var("NWPIPE_TEST_RTSP") else { return };
        let s = open(&url, Duration::from_secs(10)).expect("session");
        let au = s.frames.recv_timeout(Duration::from_secs(10)).expect("a frame");
        assert!(au.starts_with(&[0, 0, 0, 1]) || au.starts_with(&[0, 0, 1]), "Annex B");
    }
}
