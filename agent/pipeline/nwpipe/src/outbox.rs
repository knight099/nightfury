//! Persist-first event outbox (`event_outbox.py`): the same SQLite schema and
//! file layout, so a box moving between the Python and Rust pipelines keeps
//! its backlog.

use std::collections::HashSet;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};

use crate::api::{Api, PostResult};

const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS outbox (
    event_id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    gcs_base TEXT NOT NULL,
    payload TEXT NOT NULL,
    has_snapshot INTEGER NOT NULL DEFAULT 0,
    has_clip INTEGER NOT NULL DEFAULT 0,
    snapshot_url TEXT,
    clip_url TEXT,
    bytes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_created ON outbox(created_at);
CREATE TABLE IF NOT EXISTS outbox_meta (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
";

pub const BACKOFF_BASE_SECONDS: f64 = 5.0;
pub const BACKOFF_MAX_SECONDS: f64 = 600.0;

fn now() -> f64 {
    nwframe::frameloop::now()
}

#[allow(dead_code)]
#[derive(Clone, Debug)]
pub struct Entry {
    pub event_id: String,
    pub camera_id: String,
    pub gcs_base: String,
    pub payload: Value,
    pub has_snapshot: bool,
    pub has_clip: bool,
    pub snapshot_url: Option<String>,
    pub clip_url: Option<String>,
    pub attempts: i64,
}

pub struct Outbox {
    media: PathBuf,
    max_rows: i64,
    max_bytes: i64,
    conn: Mutex<Connection>,
    pub in_flight: Mutex<HashSet<String>>,
}

pub fn backoff(attempts: i64) -> f64 {
    (BACKOFF_BASE_SECONDS * 2f64.powi((attempts - 1).max(0) as i32)).min(BACKOFF_MAX_SECONDS)
}

fn write_durable(path: &Path, data: &[u8]) -> std::io::Result<()> {
    let tmp = path.with_extension(format!("{}.tmp", path.extension().and_then(|e| e.to_str()).unwrap_or("")));
    {
        let mut f = fs::File::create(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
    }
    fs::rename(tmp, path)
}

fn file_size(p: &Path) -> i64 {
    fs::metadata(p).map(|m| m.len() as i64).unwrap_or(0)
}

fn row_entry(r: &rusqlite::Row<'_>) -> rusqlite::Result<Entry> {
    let payload: String = r.get(3)?;
    Ok(Entry {
        event_id: r.get(0)?,
        camera_id: r.get(1)?,
        gcs_base: r.get(2)?,
        payload: serde_json::from_str(&payload).unwrap_or(Value::Null),
        has_snapshot: r.get::<_, i64>(4)? != 0,
        has_clip: r.get::<_, i64>(5)? != 0,
        snapshot_url: r.get(6)?,
        clip_url: r.get(7)?,
        attempts: r.get(8)?,
    })
}

const COLS: &str = "event_id, camera_id, gcs_base, payload, has_snapshot, has_clip, snapshot_url, clip_url, attempts";

impl Outbox {
    pub fn open(dir: &Path, max_rows: i64, max_bytes: i64) -> Result<Outbox, String> {
        let media = dir.join("media");
        fs::create_dir_all(&media).map_err(|e| format!("{}: {e}", media.display()))?;
        let conn = Connection::open(dir.join("outbox.sqlite3")).map_err(|e| e.to_string())?;
        if let Err(e) = conn.pragma_update(None, "journal_mode", "WAL") {
            log::warn!("outbox pragmas failed: {e}");
        }
        let _ = conn.pragma_update(None, "synchronous", "FULL");
        conn.execute_batch(SCHEMA).map_err(|e| e.to_string())?;
        Ok(Outbox {
            media,
            max_rows,
            max_bytes,
            conn: Mutex::new(conn),
            in_flight: Mutex::new(HashSet::new()),
        })
    }

    fn event_dir(&self, id: &str) -> PathBuf {
        self.media.join(id)
    }
    pub fn snapshot_path(&self, id: &str) -> PathBuf {
        self.event_dir(id).join("snapshot.webp")
    }
    pub fn clip_path(&self, id: &str) -> PathBuf {
        self.event_dir(id).join("clip.mp4")
    }

    pub fn put(&self, id: &str, camera_id: &str, gcs_base: &str, payload: &Value, snapshot: Option<&[u8]>, clip: Option<&[u8]>) -> Result<(), String> {
        fs::create_dir_all(self.event_dir(id)).map_err(|e| e.to_string())?;
        let mut size = 0i64;
        let snapshot = snapshot.filter(|s| !s.is_empty());
        let clip = clip.filter(|c| !c.is_empty());
        if let Some(s) = snapshot {
            write_durable(&self.snapshot_path(id), s).map_err(|e| e.to_string())?;
            size += s.len() as i64;
        }
        if let Some(c) = clip {
            write_durable(&self.clip_path(id), c).map_err(|e| e.to_string())?;
            size += c.len() as i64;
        }
        let conn = self.conn.lock().unwrap();
        conn.execute(
            "INSERT OR REPLACE INTO outbox (event_id, camera_id, gcs_base, payload, has_snapshot, has_clip, bytes, created_at) VALUES (?,?,?,?,?,?,?,?)",
            params![id, camera_id, gcs_base, payload.to_string(), snapshot.is_some() as i64, clip.is_some() as i64, size, now()],
        )
        .map_err(|e| e.to_string())?;
        self.enforce_bounds(&conn).map_err(|e| e.to_string())
    }

    fn bump_dropped(conn: &Connection, n: i64) -> rusqlite::Result<()> {
        conn.execute(
            "INSERT INTO outbox_meta (key, value) VALUES ('dropped', ?) ON CONFLICT(key) DO UPDATE SET value = value + excluded.value",
            params![n],
        )?;
        Ok(())
    }

    fn enforce_bounds(&self, conn: &Connection) -> rusqlite::Result<()> {
        let (mut count, mut total): (i64, i64) =
            conn.query_row("SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM outbox", [], |r| Ok((r.get(0)?, r.get(1)?)))?;
        let in_flight = self.in_flight.lock().unwrap().clone();
        // 1. Shed clips of the oldest events not yet uploaded.
        if total > self.max_bytes {
            let ids: Vec<String> = conn
                .prepare("SELECT event_id FROM outbox WHERE has_clip = 1 AND clip_url IS NULL ORDER BY created_at ASC")?
                .query_map([], |r| r.get(0))?
                .collect::<Result<_, _>>()?;
            for id in ids {
                if total <= self.max_bytes {
                    break;
                }
                if in_flight.contains(&id) {
                    continue;
                }
                let p = self.clip_path(&id);
                let freed = file_size(&p);
                let _ = fs::remove_file(&p);
                conn.execute("UPDATE outbox SET has_clip = 0, bytes = MAX(bytes - ?, 0) WHERE event_id = ?", params![freed, id])?;
                total -= freed;
                log::warn!("outbox over {} bytes: dropped clip of {id}", self.max_bytes);
            }
        }
        // 2. Then whole oldest events.
        if total > self.max_bytes || count > self.max_rows {
            let rows: Vec<(String, i64)> = conn
                .prepare("SELECT event_id, bytes FROM outbox ORDER BY created_at ASC")?
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<Result<_, _>>()?;
            let mut dropped = 0;
            for (id, size) in rows {
                if total <= self.max_bytes && count <= self.max_rows {
                    break;
                }
                if in_flight.contains(&id) {
                    continue;
                }
                conn.execute("DELETE FROM outbox WHERE event_id = ?", params![id])?;
                let _ = fs::remove_dir_all(self.event_dir(&id));
                total -= size;
                count -= 1;
                dropped += 1;
            }
            if dropped > 0 {
                Self::bump_dropped(conn, dropped)?;
                log::warn!("outbox full: dropped {dropped} oldest event(s)");
            }
        }
        Ok(())
    }

    pub fn due(&self, limit: i64) -> Vec<Entry> {
        let conn = self.conn.lock().unwrap();
        let mut st = match conn.prepare(&format!("SELECT {COLS} FROM outbox WHERE next_attempt_at <= ? ORDER BY created_at ASC LIMIT ?")) {
            Ok(s) => s,
            Err(_) => return Vec::new(),
        };
        st.query_map(params![now(), limit], row_entry).map(|it| it.filter_map(Result::ok).collect()).unwrap_or_default()
    }

    pub fn get(&self, id: &str) -> Option<Entry> {
        let conn = self.conn.lock().unwrap();
        conn.query_row(&format!("SELECT {COLS} FROM outbox WHERE event_id = ?"), params![id], row_entry).optional().ok().flatten()
    }

    pub fn set_url(&self, id: &str, kind: &str, url: &str) {
        let (col, path) = if kind == "snapshot" { ("snapshot_url", self.snapshot_path(id)) } else { ("clip_url", self.clip_path(id)) };
        let freed = file_size(&path);
        {
            let conn = self.conn.lock().unwrap();
            let _ = conn.execute(&format!("UPDATE outbox SET {col} = ?, bytes = MAX(bytes - ?, 0) WHERE event_id = ?"), params![url, freed, id]);
        }
        let _ = fs::remove_file(path);
    }

    pub fn retry_later(&self, id: &str, error: &str) {
        let conn = self.conn.lock().unwrap();
        let attempts: Option<i64> = conn.query_row("SELECT attempts FROM outbox WHERE event_id = ?", params![id], |r| r.get(0)).optional().ok().flatten();
        let Some(a) = attempts else { return };
        let attempts = a + 1;
        let err: String = error.chars().take(500).collect();
        let _ = conn.execute(
            "UPDATE outbox SET attempts = ?, next_attempt_at = ?, last_error = ? WHERE event_id = ?",
            params![attempts, now() + backoff(attempts), err, id],
        );
    }

    pub fn remove(&self, id: &str, dropped: bool) {
        {
            let conn = self.conn.lock().unwrap();
            let _ = conn.execute("DELETE FROM outbox WHERE event_id = ?", params![id]);
            if dropped {
                let _ = Self::bump_dropped(&conn, 1);
            }
        }
        let _ = fs::remove_dir_all(self.event_dir(id));
    }

    pub fn stats(&self) -> Value {
        let conn = self.conn.lock().unwrap();
        let (count, total, oldest): (i64, i64, Option<f64>) = conn
            .query_row("SELECT COUNT(*), COALESCE(SUM(bytes), 0), MIN(created_at) FROM outbox", [], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap_or((0, 0, None));
        let dropped: i64 = conn.query_row("SELECT value FROM outbox_meta WHERE key = 'dropped'", [], |r| r.get(0)).unwrap_or(0);
        json!({
            "pending": count,
            "oldest_seconds": oldest.map(|o| (now() - o) as i64),
            "bytes": total,
            "dropped": dropped,
        })
    }

    /// Move rows from the old payload-only queue (URLs already set) in.
    pub fn import_legacy(&self, legacy: &Path) -> usize {
        if !legacy.exists() {
            return 0;
        }
        let rows: Vec<String> = match Connection::open(legacy).and_then(|c| {
            let mut st = c.prepare("SELECT id, payload FROM events ORDER BY id")?;
            let v = st.query_map([], |r| r.get::<_, String>(1))?.collect::<Result<Vec<_>, _>>();
            v
        }) {
            Ok(r) => r,
            Err(e) => {
                log::warn!("legacy queue unreadable, skipping import: {e}");
                return 0;
            }
        };
        let mut imported = 0;
        for text in rows {
            let Ok(mut payload) = serde_json::from_str::<Value>(&text) else { continue };
            let id = payload
                .get("client_event_id")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
            payload["client_event_id"] = json!(id);
            let conn = self.conn.lock().unwrap();
            let _ = conn.execute(
                "INSERT OR IGNORE INTO outbox (event_id, camera_id, gcs_base, payload, snapshot_url, clip_url, created_at) VALUES (?,?,?,?,?,?,?)",
                params![
                    id,
                    payload.get("camera_id").and_then(|v| v.as_str()).unwrap_or(""),
                    "",
                    payload.to_string(),
                    payload.get("snapshot_url").and_then(|v| v.as_str()),
                    payload.get("clip_url").and_then(|v| v.as_str()),
                    now()
                ],
            );
            imported += 1;
        }
        for suffix in ["", "-wal", "-shm"] {
            let _ = fs::remove_file(format!("{}{suffix}", legacy.display()));
        }
        if imported > 0 {
            log::info!("imported {imported} event(s) from legacy offline queue");
        }
        imported
    }
}

#[derive(Debug, PartialEq, Clone, Copy)]
pub enum Delivery {
    Sent,
    Dropped,
    Retry,
    Busy,
}

/// Moves outbox entries through upload → upload → post.
pub struct Sender {
    pub outbox: Arc<Outbox>,
    pub api: Arc<Api>,
    drain_lock: tokio::sync::Mutex<()>,
}

impl Sender {
    pub fn new(outbox: Arc<Outbox>, api: Arc<Api>) -> Sender {
        Sender { outbox, api, drain_lock: tokio::sync::Mutex::new(()) }
    }

    pub async fn deliver(&self, id: &str) -> Delivery {
        if !self.outbox.in_flight.lock().unwrap().insert(id.to_string()) {
            return Delivery::Busy;
        }
        let r = match self.outbox.get(id) {
            None => Delivery::Sent,
            Some(e) => self.deliver_entry(e).await,
        };
        self.outbox.in_flight.lock().unwrap().remove(id);
        r
    }

    async fn deliver_entry(&self, mut e: Entry) -> Delivery {
        let uploads: [(&str, bool, PathBuf, &str, &str); 2] = [
            ("snapshot", e.has_snapshot && e.snapshot_url.is_none(), self.outbox.snapshot_path(&e.event_id), "snapshot.webp", "image/webp"),
            ("clip", e.has_clip && e.clip_url.is_none(), self.outbox.clip_path(&e.event_id), "clip.mp4", "video/mp4"),
        ];
        for (kind, needed, path, name, ctype) in uploads {
            if !needed {
                continue;
            }
            let Ok(data) = tokio::fs::read(&path).await else { continue };
            match self.api.upload(&format!("{}/{name}", e.gcs_base), data, ctype).await {
                Ok(url) => {
                    self.outbox.set_url(&e.event_id, kind, &url);
                    if kind == "snapshot" {
                        e.snapshot_url = Some(url);
                    } else {
                        e.clip_url = Some(url);
                    }
                }
                Err(err) => {
                    self.outbox.retry_later(&e.event_id, &format!("upload: {err}"));
                    return Delivery::Retry;
                }
            }
        }
        let mut payload = e.payload.clone();
        if !payload.is_object() {
            payload = json!({});
        }
        payload["client_event_id"] = json!(e.event_id);
        let snap = e.snapshot_url.clone().or_else(|| payload.get("snapshot_url").and_then(|v| v.as_str()).map(str::to_string)).unwrap_or_default();
        payload["snapshot_url"] = json!(snap);
        let clip = e.clip_url.clone().or_else(|| payload.get("clip_url").and_then(|v| v.as_str()).map(str::to_string));
        payload["clip_url"] = json!(clip);
        match self.api.post_event(&payload).await {
            PostResult::Sent => {
                self.outbox.remove(&e.event_id, false);
                Delivery::Sent
            }
            PostResult::Rejected => {
                self.outbox.remove(&e.event_id, true);
                Delivery::Dropped
            }
            PostResult::Retry => {
                self.outbox.retry_later(&e.event_id, "post failed");
                Delivery::Retry
            }
        }
    }

    /// Deliver every due entry, oldest first; stop at the first retry.
    pub async fn drain(&self, limit: i64) -> usize {
        let Ok(_g) = self.drain_lock.try_lock() else { return 0 };
        let mut sent = 0;
        for e in self.outbox.due(limit) {
            match self.deliver(&e.event_id).await {
                Delivery::Retry => break,
                Delivery::Sent => sent += 1,
                _ => {}
            }
        }
        if sent > 0 {
            log::info!("outbox: delivered {sent} queued event(s)");
        }
        sent
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn put_get_bounds_and_stats() {
        let d = tempfile::tempdir().unwrap();
        let o = Outbox::open(d.path(), 2, 1_000_000).unwrap();
        o.put("a", "cam", "org/x/a", &json!({"camera_id": "cam"}), Some(b"snap"), Some(b"clipclip")).unwrap();
        assert!(o.snapshot_path("a").exists());
        let e = o.get("a").unwrap();
        assert!(e.has_snapshot && e.has_clip);
        o.put("b", "cam", "b", &json!({}), None, None).unwrap();
        o.put("c", "cam", "c", &json!({}), None, None).unwrap();
        // max_rows 2: the oldest went
        assert!(o.get("a").is_none());
        assert!(!o.snapshot_path("a").exists());
        let s = o.stats();
        assert_eq!(s["pending"], 2);
        assert_eq!(s["dropped"], 1);
        o.retry_later("b", "x");
        assert_eq!(o.get("b").unwrap().attempts, 1);
        assert!(o.due(10).iter().all(|e| e.event_id != "b"));
        o.set_url("c", "snapshot", "gs://x");
        assert_eq!(o.get("c").unwrap().snapshot_url.as_deref(), Some("gs://x"));
    }

    #[test]
    fn clips_go_before_events() {
        let d = tempfile::tempdir().unwrap();
        let o = Outbox::open(d.path(), 100, 30).unwrap();
        o.put("a", "cam", "a", &json!({}), Some(b"s"), Some(&[0u8; 20])).unwrap();
        o.put("b", "cam", "b", &json!({}), Some(b"s"), Some(&[0u8; 20])).unwrap();
        let a = o.get("a").unwrap();
        assert!(!a.has_clip, "oldest clip shed");
        assert!(o.get("b").unwrap().has_clip);
    }

    #[test]
    fn backoff_doubles_to_cap() {
        assert_eq!(backoff(1), 5.0);
        assert_eq!(backoff(2), 10.0);
        assert_eq!(backoff(20), 600.0);
    }

    #[test]
    fn reads_a_python_outbox() {
        // The same file the Python pipeline writes.
        let d = tempfile::tempdir().unwrap();
        {
            let c = Connection::open(d.path().join("outbox.sqlite3")).unwrap();
            c.execute_batch(SCHEMA).unwrap();
            c.execute("INSERT INTO outbox (event_id, camera_id, gcs_base, payload, created_at) VALUES ('p','c','', '{\"x\":1}', 0)", []).unwrap();
        }
        let o = Outbox::open(d.path(), 10, 1000).unwrap();
        assert_eq!(o.get("p").unwrap().payload["x"], 1);
    }
}
