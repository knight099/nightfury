//! Segment recorder: a rolling, bounded recording kept ON THE BOX so a task
//! agent's rule can ask for a longer clip (`record: {pre_s, post_s}`) than
//! the 6 s frame ring holds. Nothing here is uploaded; only the event clip
//! cut from it goes through the outbox like any other clip.
//!
//! `SEGMENT_RECORDER` = `demand` (default: record a camera only while a
//! running agent has a `record` rule on it) | `on` (every camera) | `off`.
//! FFmpeg copies the camera's stream (no decode, no encode) into
//! `SEGMENT_SECONDS` MPEG-TS files named by their start time under
//! `$NIGHTWATCH_STATE_DIR/segments/<camera>/`; files older than
//! `SEGMENT_KEEP_MINUTES` or past `SEGMENT_MAX_MB` (oldest first) are deleted.

use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Mutex;

use tokio::process::{Child, Command};

pub struct Recorder {
    pub dir: PathBuf,
    ffmpeg: String,
    segment_seconds: u64,
    keep_seconds: f64,
    max_bytes: u64,
    child: Mutex<Option<Child>>,
}

/// Segment files as (start epoch seconds, path), oldest first.
pub fn list_segments(dir: &Path) -> Vec<(i64, PathBuf)> {
    let mut v: Vec<(i64, PathBuf)> = std::fs::read_dir(dir)
        .map(|rd| {
            rd.flatten()
                .filter_map(|e| {
                    let p = e.path();
                    let stem = p.file_stem()?.to_str()?.to_string();
                    (p.extension()? == "ts").then_some(())?;
                    Some((stem.parse::<i64>().ok()?, p))
                })
                .collect()
        })
        .unwrap_or_default();
    v.sort();
    v
}

/// Segments that cover [from, to] (epoch seconds), given each lasts about
/// `seg` seconds. The last segment may still be open: callers wait until
/// `to` is a full segment in the past.
pub fn covering(segs: &[(i64, PathBuf)], from: f64, to: f64, seg: u64) -> Vec<(i64, PathBuf)> {
    segs.iter().filter(|(s, _)| (*s as f64) <= to && (*s as f64) + seg as f64 >= from).cloned().collect()
}

/// Which files to delete: older than `keep_seconds`, then oldest first
/// until the total is under `max_bytes`. The newest file is never deleted
/// (FFmpeg is writing it).
pub fn prune_plan(segs: &[(i64, PathBuf, u64)], now: f64, keep_seconds: f64, max_bytes: u64) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut total: u64 = segs.iter().map(|s| s.2).sum();
    let n = segs.len();
    for (i, (start, p, size)) in segs.iter().enumerate() {
        if i + 1 == n {
            break;
        }
        if now - *start as f64 > keep_seconds || total > max_bytes {
            out.push(p.clone());
            total = total.saturating_sub(*size);
        }
    }
    out
}

pub fn record_args(url: &str, dir: &Path, seg: u64) -> Vec<String> {
    let pattern = dir.join("%s.ts").to_string_lossy().to_string();
    [
        "-hide_banner", "-loglevel", "error", "-nostdin", "-rtsp_transport", "tcp", "-i", url, "-map", "0:v:0", "-c", "copy",
        "-f", "segment", "-segment_time", &seg.to_string(), "-segment_format", "mpegts", "-reset_timestamps", "1",
        "-strftime", "1", &pattern,
    ]
    .iter()
    .map(|s| s.to_string())
    .collect()
}

impl Recorder {
    pub fn new(state_dir: &str, camera_id: &str, ffmpeg: &str, seg: u64, keep_minutes: f64, max_mb: u64) -> Recorder {
        let safe: String = camera_id.chars().filter(|c| c.is_ascii_alphanumeric() || *c == '-').collect();
        Recorder {
            dir: Path::new(state_dir).join("segments").join(safe),
            ffmpeg: ffmpeg.to_string(),
            segment_seconds: seg.clamp(2, 60),
            keep_seconds: (keep_minutes * 60.0).clamp(60.0, 24.0 * 3600.0),
            max_bytes: max_mb.max(16) * 1024 * 1024,
            child: Mutex::new(None),
        }
    }

    pub fn segment_seconds(&self) -> u64 {
        self.segment_seconds
    }

    pub fn running(&self) -> bool {
        self.child.lock().unwrap().as_mut().is_some_and(|c| c.try_wait().ok().flatten().is_none())
    }

    /// Start (or restart after FFmpeg exited). The URL is never logged.
    pub fn ensure(&self, url: &str) {
        if self.running() {
            return;
        }
        if std::fs::create_dir_all(&self.dir).is_err() {
            return;
        }
        match Command::new(&self.ffmpeg)
            .args(record_args(url, &self.dir, self.segment_seconds))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
        {
            Ok(c) => *self.child.lock().unwrap() = Some(c),
            Err(e) => log::warn!("segment recorder could not start: {e}"),
        }
    }

    pub fn stop(&self) {
        if let Some(mut c) = self.child.lock().unwrap().take() {
            let _ = c.start_kill();
        }
    }

    /// Stop and delete everything recorded.
    pub fn clear(&self) {
        self.stop();
        let _ = std::fs::remove_dir_all(&self.dir);
    }

    pub fn prune(&self, now: f64) {
        let segs: Vec<(i64, PathBuf, u64)> = list_segments(&self.dir)
            .into_iter()
            .map(|(s, p)| {
                let size = std::fs::metadata(&p).map(|m| m.len()).unwrap_or(0);
                (s, p, size)
            })
            .collect();
        for p in prune_plan(&segs, now, self.keep_seconds, self.max_bytes) {
            let _ = std::fs::remove_file(p);
        }
    }

    /// Cut [from, to] (epoch seconds) into an MP4 without re-encoding.
    pub async fn cut(&self, from: f64, to: f64) -> Option<Vec<u8>> {
        let segs = covering(&list_segments(&self.dir), from, to, self.segment_seconds);
        let first = segs.first()?.0;
        let tmp = std::env::temp_dir().join(format!("seg-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&tmp).ok()?;
        let list = tmp.join("list.txt");
        let body: String = segs.iter().map(|(_, p)| format!("file '{}'\n", p.to_string_lossy().replace('\'', "'\\''"))).collect();
        std::fs::write(&list, body).ok()?;
        let out = tmp.join("clip.mp4");
        let start = (from - first as f64).max(0.0);
        let res = Command::new(&self.ffmpeg)
            .args(["-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i"])
            .arg(&list)
            .args(["-ss", &format!("{start:.2}"), "-t", &format!("{:.2}", (to - from).max(1.0)), "-c", "copy", "-movflags", "+faststart"])
            .arg(&out)
            .stdin(Stdio::null())
            .output()
            .await;
        let bytes = match res {
            Ok(o) if o.status.success() => tokio::fs::read(&out).await.ok(),
            _ => None,
        };
        let _ = std::fs::remove_dir_all(&tmp);
        bytes.filter(|b| !b.is_empty())
    }
}

impl Drop for Recorder {
    fn drop(&mut self) {
        self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn segments_cover_prune_and_args() {
        let d = tempfile::tempdir().unwrap();
        for (t, n) in [(100, "100.ts"), (110, "110.ts"), (120, "120.ts"), (5, "notes.txt"), (0, "x.ts")] {
            let _ = t;
            std::fs::write(d.path().join(n), b"abc").unwrap();
        }
        let segs = list_segments(d.path());
        assert_eq!(segs.iter().map(|s| s.0).collect::<Vec<_>>(), vec![100, 110, 120]);
        let c = covering(&segs, 108.0, 115.0, 10);
        assert_eq!(c.iter().map(|s| s.0).collect::<Vec<_>>(), vec![100, 110]);
        let sized: Vec<_> = segs.iter().map(|(s, p)| (*s, p.clone(), 10u64)).collect();
        // 100 is too old; the newest is never deleted even over budget.
        let del = prune_plan(&sized, 200.0, 95.0, 1000);
        assert_eq!(del.len(), 1);
        assert!(del[0].ends_with("100.ts"));
        let del = prune_plan(&sized, 120.0, 1000.0, 15);
        assert_eq!(del.len(), 2);
        let a = record_args("rtsp://u:p@cam/1", d.path(), 10);
        assert!(a.contains(&"copy".to_string()) && a.last().unwrap().ends_with("%s.ts"));
        let r = Recorder::new(d.path().to_str().unwrap(), "../evil/cam", "ffmpeg", 1, 0.0, 0);
        assert!(r.dir.ends_with("segments/evilcam"));
        assert_eq!(r.segment_seconds(), 2);
    }
}
