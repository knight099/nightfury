//! `edge_output`: switch a named local siren/strobe/relay on for a bounded
//! time (1 s – 2 min). Names map to LAN URLs in NW_OUTPUTS; the cloud sends
//! only the name. A repeat while on extends the timer.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::Deserialize;
use serde_json::Value;

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct Output {
    pub on: String,
    #[serde(default)]
    pub off: String,
    #[serde(default)]
    pub method: String,
}

#[derive(Default)]
pub struct Outputs {
    defs: HashMap<String, Output>,
    /// name -> generation of the timer that may switch it off.
    timers: Mutex<HashMap<String, u64>>,
    gen: std::sync::atomic::AtomicU64,
    http: Option<reqwest::Client>,
}

pub fn clamp(secs: f64) -> Duration {
    Duration::from_secs_f64(if secs.is_finite() { secs } else { 0.0 }.clamp(1.0, 120.0))
}

impl Outputs {
    pub fn load(raw: &str) -> Arc<Outputs> {
        let defs = if raw.trim().is_empty() {
            HashMap::new()
        } else {
            serde_json::from_str(raw).unwrap_or_else(|e| {
                log::warn!("NW_OUTPUTS ignored: invalid JSON: {e}");
                HashMap::new()
            })
        };
        if !defs.is_empty() {
            log::info!("edge outputs configured: {}", defs.len());
        }
        Arc::new(Outputs { defs, http: Some(crate::api::client(Duration::from_secs(5))), ..Default::default() })
    }

    async fn call(&self, def: &Output, target: &str) -> Result<(), String> {
        let m = if def.method.is_empty() { "GET" } else { def.method.as_str() };
        let m = reqwest::Method::from_bytes(m.as_bytes()).map_err(|e| e.to_string())?;
        let r = self.http.as_ref().ok_or("no client")?.request(m, target).send().await.map_err(|e| e.to_string())?;
        if r.status().as_u16() >= 300 {
            return Err(format!("HTTP {}", r.status().as_u16()));
        }
        Ok(())
    }

    pub async fn handle(self: Arc<Self>, msg: &Value) {
        let name = msg["output"].as_str().unwrap_or_default().to_string();
        let Some(def) = self.defs.get(&name).filter(|d| !d.on.is_empty()).cloned() else {
            log::warn!("edge_output {name:?} ignored: not configured on this box");
            return;
        };
        let d = clamp(msg["duration_s"].as_f64().unwrap_or(0.0));
        let gen = self.gen.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1;
        let was_on = self.timers.lock().unwrap().insert(name.clone(), gen).is_some();
        let me = self.clone();
        let (n2, def2) = (name.clone(), def.clone());
        tokio::spawn(async move {
            tokio::time::sleep(d).await;
            let mine = {
                let mut t = me.timers.lock().unwrap();
                if t.get(&n2) == Some(&gen) {
                    t.remove(&n2);
                    true
                } else {
                    false
                }
            };
            if mine && !def2.off.is_empty() {
                if let Err(e) = me.call(&def2, &def2.off).await {
                    log::warn!("edge_output {n2:?} off failed: {e}");
                }
            }
        });
        if was_on {
            log::info!("edge_output {name:?} extended by {d:?}");
            return;
        }
        match self.call(&def, &def.on).await {
            Ok(()) => log::info!("edge_output {name:?} on for {d:?}"),
            Err(e) => log::warn!("edge_output {name:?} on failed: {e}"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pairing::{read_request, respond};

    #[tokio::test]
    async fn switches_on_extends_and_off() {
        assert_eq!(clamp(0.1), Duration::from_secs(1));
        assert_eq!(clamp(1e9), Duration::from_secs(120));
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", l.local_addr().unwrap());
        let hits: Arc<Mutex<Vec<String>>> = Arc::default();
        let h2 = hits.clone();
        tokio::spawn(async move {
            while let Ok((mut s, _)) = l.accept().await {
                let r = read_request(&mut s).await.unwrap();
                h2.lock().unwrap().push(r.path);
                respond(&mut s, 200, "text/plain", "ok").await;
            }
        });
        let o = Outputs::load(&format!(r#"{{"siren": {{"on": "{base}/on", "off": "{base}/off"}}}}"#));
        o.clone().handle(&serde_json::json!({"output": "siren", "duration_s": 1})).await;
        tokio::time::sleep(Duration::from_millis(500)).await;
        o.clone().handle(&serde_json::json!({"output": "siren", "duration_s": 1})).await; // extends
        o.clone().handle(&serde_json::json!({"output": "nope"})).await;
        tokio::time::sleep(Duration::from_millis(1300)).await;
        assert_eq!(*hits.lock().unwrap(), vec!["/on", "/off"]);
    }
}
