//! Backend HTTP client (`api_client.py` + `gcs_uploader.py`).

use std::sync::Mutex;
use std::time::Duration;

use reqwest::{header, Client, StatusCode};
use serde_json::{json, Value};

use crate::config::Config;

pub const PROTOCOL_HEADER: &str = "X-Nightwatch-Protocol";
pub const PROTOCOL_VERSION: &str = "1";
pub const EVENT_SCHEMA_VERSION: i64 = 1;

#[derive(Debug, PartialEq, Clone, Copy)]
pub enum PostResult {
    Sent,
    Rejected,
    Retry,
}

pub struct Api {
    pub base: String,
    pub client: Client,
    /// For signed-URL PUTs: no backend headers.
    plain: Client,
    worker_id: String,
    assignments: Mutex<(Option<String>, Vec<Value>)>,
    /// Task-agent plans from the last assignments answer.
    agents: Mutex<Vec<Value>>,
}

/// Status codes that mean "never going to work": drop the event.
pub fn is_rejection(code: u16) -> bool {
    (400..500).contains(&code) && ![401, 403, 408, 426, 429].contains(&code)
}

impl Api {
    pub fn new(cfg: &Config) -> Api {
        let mut h = header::HeaderMap::new();
        if !cfg.device_token.is_empty() {
            h.insert(header::AUTHORIZATION, format!("Bearer {}", cfg.device_token).parse().expect("token header"));
        } else {
            h.insert("X-Worker-Key", cfg.worker_api_key.parse().expect("worker key header"));
        }
        h.insert(PROTOCOL_HEADER, PROTOCOL_VERSION.parse().unwrap());
        let client = Client::builder()
            .default_headers(h)
            .timeout(Duration::from_secs(15))
            .build()
            .expect("http client");
        let plain = Client::builder().timeout(Duration::from_secs(60)).build().expect("http client");
        Api {
            base: cfg.backend_url.trim_end_matches('/').to_string(),
            client,
            plain,
            worker_id: cfg.worker_id.clone(),
            assignments: Mutex::new((None, Vec::new())),
            agents: Mutex::new(Vec::new()),
        }
    }

    pub fn url(&self, path: &str) -> String {
        format!("{}{}", self.base, path)
    }

    pub async fn post_event(&self, payload: &Value) -> PostResult {
        let resp = match self.client.post(self.url("/internal/events")).json(payload).send().await {
            Ok(r) => r,
            Err(e) => {
                log::warn!("Event post error: {e}");
                return PostResult::Retry;
            }
        };
        let code = resp.status().as_u16();
        if code == 200 || code == 201 {
            return PostResult::Sent;
        }
        let text: String = resp.text().await.unwrap_or_default().chars().take(200).collect();
        if is_rejection(code) {
            log::warn!("Event post rejected ({code}), dropping: {text}");
            return PostResult::Rejected;
        }
        log::warn!("Event post failed ({code}): {text}");
        PostResult::Retry
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn send_heartbeat(
        &self, cameras: Vec<Value>, capacity: usize, capacity_source: &str, load_state: &str,
        load_reason: Option<String>, rejected: Vec<String>, event_backlog: Option<Value>, system: Option<Value>, agents: Vec<Value>, extra: Value,
    ) -> bool {
        let mut payload = json!({
            "worker_id": self.worker_id,
            "cameras": cameras,
            "capacity_cameras": capacity,
            "capacity_source": capacity_source,
            "load_state": load_state,
            "load_reason": load_reason,
            "rejected_cameras": rejected,
        });
        if let Some(b) = event_backlog {
            payload["event_backlog"] = b;
        }
        if let Some(s) = system {
            payload["system"] = s;
        }
        if !agents.is_empty() {
            payload["agents"] = Value::Array(agents);
        }
        if let Value::Object(m) = extra {
            for (k, v) in m {
                payload[k] = v;
            }
        }
        match self.client.post(self.url("/internal/heartbeat")).json(&payload).send().await {
            Ok(r) => r.status() == StatusCode::OK,
            Err(e) => {
                log::debug!("Heartbeat failed: {e}");
                false
            }
        }
    }

    /// This agent's assignments, or None when the backend could not answer.
    /// An unchanged set (304) returns the last known one.
    pub async fn get_assignments(&self) -> Option<Vec<Value>> {
        let etag = self.assignments.lock().unwrap().0.clone();
        let mut req = self.client.get(self.url("/internal/assignments"));
        if let Some(e) = etag {
            req = req.header(header::IF_NONE_MATCH, e);
        }
        let resp = match req.send().await {
            Ok(r) => r,
            Err(e) => {
                log::warn!("assignments fetch error: {e}");
                return None;
            }
        };
        if resp.status() == StatusCode::NOT_MODIFIED {
            return Some(self.assignments.lock().unwrap().1.clone());
        }
        if resp.status() != StatusCode::OK {
            log::warn!("assignments fetch failed: {}", resp.status().as_u16());
            return None;
        }
        let etag = resp.headers().get(header::ETAG).and_then(|v| v.to_str().ok()).map(str::to_string);
        let body: Value = match resp.json().await {
            Ok(b) => b,
            Err(e) => {
                log::warn!("assignments fetch error: {e}");
                return None;
            }
        };
        let list = body.get("assignments").and_then(|a| a.as_array()).cloned().unwrap_or_default();
        *self.agents.lock().unwrap() = body.get("agents").and_then(|a| a.as_array()).cloned().unwrap_or_default();
        *self.assignments.lock().unwrap() = (etag, list.clone());
        Some(list)
    }

    /// One NTP-style exchange with the backend clock.
    pub async fn time_sample(&self) -> Option<crate::clock::Sample> {
        let t0 = crate::clock::system_ms();
        let r = self.client.get(self.url("/internal/time")).send().await.ok()?;
        if r.status() != StatusCode::OK {
            return None;
        }
        let b: Value = r.json().await.ok()?;
        let t3 = crate::clock::system_ms();
        Some(crate::clock::ntp_sample(t0, b.get("t1")?.as_f64()?, b.get("t2")?.as_f64()?, t3))
    }

    /// Task-agent plans placed on this box (from the last assignments answer).
    pub fn agent_plans(&self) -> Vec<Value> {
        self.agents.lock().unwrap().clone()
    }

    pub async fn get_setup_jobs(&self) -> Vec<Value> {
        match self.client.get(self.url("/api/agents/me/setup-jobs")).send().await {
            Ok(r) if r.status() == StatusCode::OK => r
                .json::<Value>()
                .await
                .ok()
                .and_then(|b| b.get("jobs").and_then(|j| j.as_array()).cloned())
                .unwrap_or_default(),
            Ok(_) => Vec::new(),
            Err(e) => {
                log::debug!("setup jobs fetch failed: {e}");
                Vec::new()
            }
        }
    }

    pub async fn post_setup_result(&self, camera_id: &str, payload: &Value) -> bool {
        match self.client.post(self.url(&format!("/api/agents/me/setup-jobs/{camera_id}"))).json(payload).send().await {
            Ok(r) => matches!(r.status().as_u16(), 200 | 204),
            Err(e) => {
                log::warn!("setup result post failed for {camera_id}: {e}");
                false
            }
        }
    }

    /// Upload through a backend-issued signed URL; returns the gs:// URI.
    pub async fn upload(&self, path: &str, data: Vec<u8>, content_type: &str) -> Result<String, String> {
        let resp = self
            .client
            .post(self.url("/api/edge/upload-url"))
            .json(&json!({"path": path, "content_type": content_type}))
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if !resp.status().is_success() {
            return Err(format!("upload-url returned {}", resp.status().as_u16()));
        }
        let body: Value = resp.json().await.map_err(|e| e.to_string())?;
        let upload_url = body.get("upload_url").and_then(|v| v.as_str()).ok_or("no upload_url")?;
        let gs_uri = body.get("gs_uri").and_then(|v| v.as_str()).ok_or("no gs_uri")?.to_string();
        let put = self
            .plain
            .put(upload_url)
            .header(header::CONTENT_TYPE, content_type)
            .body(data)
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if !put.status().is_success() {
            return Err(format!("upload PUT returned {}", put.status().as_u16()));
        }
        Ok(gs_uri)
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn rejection_codes() {
        assert!(super::is_rejection(400));
        assert!(super::is_rejection(422));
        for c in [401, 403, 408, 426, 429, 500, 503] {
            assert!(!super::is_rejection(c), "{c}");
        }
    }
}
