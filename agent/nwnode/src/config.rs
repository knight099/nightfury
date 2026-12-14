//! Same environment as the Go agent (`internal/config`): a `.env` in the
//! working directory is read first and never overrides the real env.

use std::path::Path;
use std::time::Duration;

#[derive(Debug, Clone)]
pub struct Config {
    pub backend: String,
    pub device_token: String,
    pub pair_code: String,
    pub org_id: String,
    pub agent_id: String,
    pub local_ui_addr: String,
    pub state_dir: String,
    pub pipeline_dir: String,
    /// Verifies the backend's HMAC view tokens. Empty = every offer refused.
    pub stream_token_secret: String,
    pub pair_mode: String,
    pub discovery_interval: Duration,
    pub assignments_interval: Duration,
    pub agent_cameras: String,
    pub pipeline: String,
    pub nwpipe: String,
    pub prevent_sleep: bool,
    pub outputs: String,
    pub ice_servers: Vec<String>,
}

fn env(k: &str, def: &str) -> String {
    std::env::var(k).ok().filter(|v| !v.is_empty()).unwrap_or_else(|| def.to_string())
}

/// Go-style durations: "30s", "1m", "500ms", "1h", or plain seconds.
pub fn parse_duration(v: &str) -> Option<Duration> {
    let v = v.trim();
    let (num, mult) = if let Some(n) = v.strip_suffix("ms") {
        (n, 0.001)
    } else if let Some(n) = v.strip_suffix('s') {
        (n, 1.0)
    } else if let Some(n) = v.strip_suffix('m') {
        (n, 60.0)
    } else if let Some(n) = v.strip_suffix('h') {
        (n, 3600.0)
    } else {
        (v, 1.0)
    };
    let f: f64 = num.trim().parse().ok()?;
    (f > 0.0).then(|| Duration::from_secs_f64(f * mult))
}

pub fn load_dotenv(path: &Path) {
    let Ok(text) = std::fs::read_to_string(path) else { return };
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((k, v)) = line.split_once('=') else { continue };
        let k = k.trim();
        if k.is_empty() {
            continue;
        }
        let mut v = v.trim();
        if let Some(i) = v.find(" #") {
            v = v[..i].trim();
        }
        if v.len() >= 2 && ((v.starts_with('"') && v.ends_with('"')) || (v.starts_with('\'') && v.ends_with('\''))) {
            v = &v[1..v.len() - 1];
        }
        if std::env::var(k).map(|x| x.is_empty()).unwrap_or(true) {
            std::env::set_var(k, v);
        }
    }
}

impl Config {
    pub fn load() -> Config {
        load_dotenv(Path::new(".env"));
        let prevent = env("AGENT_PREVENT_SLEEP", "on").to_ascii_lowercase();
        Config {
            backend: env("BACKEND_URL", "https://nightfury-backend.vercel.app").trim_end_matches('/').to_string(),
            device_token: env("AGENT_DEVICE_TOKEN", ""),
            pair_code: env("AGENT_PAIR_CODE", ""),
            org_id: env("AGENT_ORG_ID", ""),
            agent_id: env("AGENT_ID", ""),
            local_ui_addr: env("AGENT_UI_ADDR", ":8765"),
            state_dir: env("AGENT_STATE_DIR", "/var/lib/nightwatch-agent"),
            pipeline_dir: env("AGENT_PIPELINE_DIR", "/opt/nightwatch/agent/pipeline"),
            stream_token_secret: env("STREAM_TOKEN_SECRET", ""),
            pair_mode: env("AGENT_PAIR_MODE", ""),
            discovery_interval: parse_duration(&env("AGENT_DISCOVERY_INTERVAL", "")).unwrap_or(Duration::from_secs(60)),
            assignments_interval: parse_duration(&env("AGENT_ASSIGNMENTS_INTERVAL", "")).unwrap_or(Duration::from_secs(30)),
            agent_cameras: env("AGENT_CAMERAS", ""),
            pipeline: env("AGENT_PIPELINE", "auto"),
            nwpipe: env("AGENT_NWPIPE", ""),
            prevent_sleep: !matches!(prevent.as_str(), "off" | "0" | "false"),
            outputs: env("NW_OUTPUTS", ""),
            ice_servers: env("AGENT_ICE_SERVERS", "stun:stun.l.google.com:19302").split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect(),
        }
    }

    /// A `:port` address listens on every interface, as Go's net/http does.
    pub fn ui_bind(&self) -> String {
        if self.local_ui_addr.starts_with(':') {
            format!("0.0.0.0{}", self.local_ui_addr)
        } else {
            self.local_ui_addr.clone()
        }
    }
}

/// `AGENT_CAMERAS` = "id1=url1,id2=url2"; malformed entries are skipped.
pub fn parse_cameras(raw: &str) -> Vec<(String, String)> {
    raw.split(',')
        .filter_map(|e| {
            let (id, url) = e.trim().split_once('=')?;
            let (id, url) = (id.trim(), url.trim());
            (!id.is_empty() && !url.is_empty()).then(|| (id.to_string(), url.to_string()))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn durations_cameras_dotenv() {
        assert_eq!(parse_duration("30s"), Some(Duration::from_secs(30)));
        assert_eq!(parse_duration("2m"), Some(Duration::from_secs(120)));
        assert_eq!(parse_duration("500ms"), Some(Duration::from_millis(500)));
        assert_eq!(parse_duration("x"), None);
        assert_eq!(parse_duration("0s"), None);
        assert_eq!(parse_cameras("a=rtsp://x, bad ,=u,b=rtsp://y=z"), vec![("a".into(), "rtsp://x".into()), ("b".into(), "rtsp://y=z".into())]);
        let d = tempfile::tempdir().unwrap();
        let p = d.path().join(".env");
        std::fs::write(&p, "# c\nNWNODE_T1=\"quoted\" # note\nNWNODE_T2='x'\nPATH=nope\n").unwrap();
        load_dotenv(&p);
        assert_eq!(std::env::var("NWNODE_T1").unwrap(), "quoted");
        assert_eq!(std::env::var("NWNODE_T2").unwrap(), "x");
        assert_ne!(std::env::var("PATH").unwrap(), "nope");
    }
}
