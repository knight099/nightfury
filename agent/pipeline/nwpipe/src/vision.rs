//! Vision providers for escalated frames and setup analysis:
//! `prompt_builder.py`, `gemini_client.py`, `openai_client.py`,
//! `vision_router.py`, `usage_meter.py`.
//!
//! Gemini is called over Vertex AI's REST API with the broker-issued
//! short-lived token (`POST /api/edge/gemini-token`). The static
//! `GEMINI_API_KEY` path is only for a run without a device token, never on
//! an edge box. OpenAI goes through the backend (`/api/edge/vision/openai`)
//! when a device token is present.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use base64::Engine as _;
use serde_json::{json, Value};
use tokio::sync::Semaphore;

use crate::api::Api;
use crate::config::Config;
use crate::models::{edge_only, BoundingBox, CameraConfig, DetectedEvent};

fn now() -> f64 {
    nwframe::frameloop::now()
}

fn b64(data: &[u8]) -> String {
    base64::engine::general_purpose::STANDARD.encode(data)
}

// ---------------------------------------------------------------- prompt

pub fn build_prompt(c: &CameraConfig, frame_w: usize, frame_h: usize) -> String {
    let mut zones_section = String::new();
    if !c.detection_zones.is_empty() {
        let descs: Vec<String> = c
            .detection_zones
            .iter()
            .map(|z| {
                let name = z.get("name").and_then(|n| n.as_str()).unwrap_or("unnamed");
                let pts = z.get("points").cloned().unwrap_or(json!([]));
                format!("- {name}: region at {}", py_list(&pts))
            })
            .collect();
        zones_section = format!("Detection zones:\n{}", descs.join("\n"));
    }
    let tz: chrono_tz::Tz = c.timezone.parse().unwrap_or(chrono_tz::UTC);
    let ts = chrono::Utc::now().with_timezone(&tz).format("%Y-%m-%d %H:%M:%S");
    let enabled: Vec<&str> = c.enabled_events.iter().map(String::as_str).filter(|e| !edge_only(e)).collect();
    let enabled = enabled.join(", ");
    format!(
        "You are a surveillance AI analyst. Analyze the camera frame for security events.

Camera: {name}
Location: {site}
Time: {ts} {tzname}
Enabled detections: {enabled}
{zones_section}
Sensitivity: {sens}

Respond ONLY with valid JSON matching this schema:
{{
  \"events\": [
    {{
      \"event_type\": \"<one of: {enabled}>\",
      \"confidence\": <float 0.0-1.0>,
      \"severity\": \"<low|medium|high|critical>\",
      \"description\": \"<one sentence a security guard would understand>\",
      \"bounding_boxes\": [{{\"x1\": <int>, \"y1\": <int>, \"x2\": <int>, \"y2\": <int>, \"label\": \"<string>\"}}],
      \"zone\": \"<zone name if in a defined zone, else null>\"
    }}
  ],
  \"person_count\": <int>,
  \"scene_summary\": \"<brief scene description>\"
}}

Rules:
- Only detect events from the enabled list above
- If nothing notable, return empty events array
- Confidence must reflect true certainty
- Severity guide: low=routine, medium=attention needed, high=immediate response, critical=emergency
- Bounding box coordinates are pixel values for {frame_w}x{frame_h} frame
- Do NOT hallucinate events that aren't clearly visible",
        name = c.name,
        site = c.site_name,
        tzname = c.timezone,
        sens = c.sensitivity,
    )
}

/// A JSON list written the way Python prints one (`[[0.1, 0.2], ...]`).
fn py_list(v: &Value) -> String {
    match v {
        Value::Array(a) => format!("[{}]", a.iter().map(py_list).collect::<Vec<_>>().join(", ")),
        Value::Number(n) => {
            if n.is_f64() {
                let f = n.as_f64().unwrap();
                if f.fract() == 0.0 { format!("{f:.1}") } else { format!("{f}") }
            } else {
                n.to_string()
            }
        }
        Value::String(s) => format!("'{s}'"),
        other => other.to_string(),
    }
}

// ---------------------------------------------------------------- parsing

pub fn threshold(sensitivity: &str) -> f64 {
    match sensitivity {
        "low" => 0.85,
        "high" => 0.50,
        _ => 0.70,
    }
}

/// A provider's JSON reply, filtered by the camera's events and sensitivity.
pub fn parse_events(text: &str, c: &CameraConfig, ai_model: Option<&str>) -> Vec<DetectedEvent> {
    let data: Value = match serde_json::from_str(text) {
        Ok(d) => d,
        Err(_) => {
            log::warn!("[{}] Malformed vision-model JSON response", c.name);
            return Vec::new();
        }
    };
    let th = threshold(&c.sensitivity);
    let mut out = Vec::new();
    for e in data.get("events").and_then(|v| v.as_array()).into_iter().flatten() {
        let t = e.get("event_type").and_then(|v| v.as_str()).unwrap_or("");
        let conf = e.get("confidence").and_then(|v| v.as_f64()).unwrap_or(0.0);
        if !c.enabled(t) || conf < th {
            continue;
        }
        let num = |b: &Value, k: &str| b.get(k).and_then(|v| v.as_f64()).unwrap_or(0.0) as i64;
        let boxes = e
            .get("bounding_boxes")
            .and_then(|v| v.as_array())
            .into_iter()
            .flatten()
            .map(|b| BoundingBox::new(num(b, "x1"), num(b, "y1"), num(b, "x2"), num(b, "y2"), b.get("label").and_then(|v| v.as_str()).unwrap_or("")))
            .collect();
        out.push(DetectedEvent {
            event_type: t.to_string(),
            confidence: conf,
            severity: e.get("severity").and_then(|v| v.as_str()).unwrap_or("low").to_string(),
            description: e.get("description").and_then(|v| v.as_str()).unwrap_or("").to_string(),
            bounding_boxes: boxes,
            zone: e.get("zone").and_then(|v| v.as_str()).map(str::to_string),
            ai_model: ai_model.map(str::to_string),
        });
    }
    out
}

// ---------------------------------------------------------------- usage

#[derive(Default)]
pub struct UsageMeter {
    buckets: Mutex<HashMap<String, HashMap<(String, String), [u64; 3]>>>,
}

impl UsageMeter {
    pub fn record(&self, camera_id: &str, provider: &str, model: &str, input: u64, output: u64) {
        let mut b = self.buckets.lock().unwrap();
        let row = b.entry(camera_id.to_string()).or_default().entry((provider.to_string(), model.to_string())).or_insert([0; 3]);
        row[0] += 1;
        row[1] += input;
        row[2] += output;
    }

    pub fn drain(&self, camera_id: &str) -> Vec<Value> {
        let rows = self.buckets.lock().unwrap().remove(camera_id).unwrap_or_default();
        rows.into_iter()
            .map(|((p, m), [c, i, o])| json!({"provider": p, "model": m, "calls": c, "input_tokens": i, "output_tokens": o}))
            .collect()
    }
}

#[derive(Default, Clone, Debug)]
pub struct SetupUsage {
    pub model: Option<String>,
    /// Which provider answered (set by the router).
    pub provider: Option<String>,
    pub calls: u64,
    pub input_tokens: u64,
    pub output_tokens: u64,
}

impl SetupUsage {
    pub fn to_json(&self) -> Option<Value> {
        self.model.as_ref().map(|m| json!({"model": m, "calls": self.calls, "input_tokens": self.input_tokens, "output_tokens": self.output_tokens}))
    }
    fn add(&mut self, model: &str, input: u64, output: u64) {
        self.model = Some(model.to_string());
        self.calls += 1;
        self.input_tokens += input;
        self.output_tokens += output;
    }
}

// ---------------------------------------------------------------- breaker

#[derive(Default)]
struct Breaker {
    failures: u32,
    open_until: f64,
    total_calls: u64,
    total_errors: u64,
}

impl Breaker {
    fn fail(&mut self, name: &str) {
        self.failures += 1;
        self.total_errors += 1;
        if self.failures > 10 {
            self.open_until = now() + 30.0;
            self.failures = 0;
            log::warn!("Circuit breaker OPEN — pausing {name} calls for 30s");
        }
    }
    fn stats(&self) -> Value {
        json!({"total_calls": self.total_calls, "total_errors": self.total_errors, "circuit_open": now() < self.open_until})
    }
}

/// One answer: text plus (input, output) token counts.
type Answer = (String, u64, u64);

// ---------------------------------------------------------------- Gemini

#[derive(Default)]
struct Token {
    token: Option<String>,
    expires_at: f64,
    project: String,
    location: String,
}

pub struct Gemini {
    cfg: Arc<Config>,
    api: Arc<Api>,
    http: reqwest::Client,
    token: tokio::sync::Mutex<Token>,
    breaker: Mutex<Breaker>,
    sem: Semaphore,
}

fn parse_expiry(s: &str) -> Option<f64> {
    if let Ok(t) = chrono::DateTime::parse_from_rfc3339(s) {
        return Some(t.timestamp() as f64 + t.timestamp_subsec_micros() as f64 / 1e6);
    }
    chrono::NaiveDateTime::parse_from_str(s, "%Y-%m-%dT%H:%M:%S%.f").ok().map(|n| n.and_utc().timestamp() as f64)
}

impl Gemini {
    pub fn new(cfg: Arc<Config>, api: Arc<Api>) -> Gemini {
        let http = reqwest::Client::builder().timeout(Duration::from_secs(120)).build().expect("http client");
        Gemini {
            token: tokio::sync::Mutex::new(Token {
                project: cfg.gemini_vertex_project.clone(),
                location: cfg.gemini_vertex_location.clone(),
                ..Default::default()
            }),
            sem: Semaphore::new(cfg.gemini_max_concurrent.max(1)),
            cfg,
            api,
            http,
            breaker: Mutex::new(Breaker::default()),
        }
    }

    pub fn available(&self) -> bool {
        now() >= self.breaker.lock().unwrap().open_until
    }

    pub fn stats(&self) -> Value {
        self.breaker.lock().unwrap().stats()
    }

    fn api_key_mode(&self) -> bool {
        // Never on an edge box: a broker outage must not revert the box to a
        // long-lived static credential.
        self.cfg.device_token.is_empty() && !self.cfg.gemini_api_key.is_empty()
    }

    async fn endpoint(&self) -> Result<(String, Option<String>), String> {
        let model = &self.cfg.gemini_model;
        if self.api_key_mode() {
            return Ok((format!("https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"), None));
        }
        let mut t = self.token.lock().await;
        if t.token.is_none() || now() >= t.expires_at - 60.0 {
            let resp = self.api.client.post(self.api.url("/api/edge/gemini-token")).send().await.map_err(|e| e.to_string())?;
            if !resp.status().is_success() {
                return Err(format!("gemini-token returned {}", resp.status().as_u16()));
            }
            let body: Value = resp.json().await.map_err(|e| e.to_string())?;
            t.token = Some(body.get("access_token").and_then(|v| v.as_str()).ok_or("no access_token")?.to_string());
            t.expires_at = body.get("expires_at").and_then(|v| v.as_str()).and_then(parse_expiry).unwrap_or(now() + 300.0);
            if let Some(p) = body.get("vertex_project").and_then(|v| v.as_str()) {
                t.project = p.to_string();
            }
            if let Some(l) = body.get("vertex_location").and_then(|v| v.as_str()) {
                t.location = l.to_string();
            }
        }
        let host = if t.location == "global" { "aiplatform.googleapis.com".to_string() } else { format!("{}-aiplatform.googleapis.com", t.location) };
        Ok((
            format!("https://{host}/v1/projects/{}/locations/{}/publishers/google/models/{model}:generateContent", t.project, t.location),
            t.token.clone(),
        ))
    }

    async fn generate(&self, prompt: &str, images: &[Vec<u8>], json_mode: bool) -> Result<Answer, String> {
        let (url, token) = self.endpoint().await?;
        let mut parts = vec![json!({"text": prompt})];
        parts.extend(images.iter().map(|i| json!({"inlineData": {"mimeType": "image/jpeg", "data": b64(i)}})));
        let mut body = json!({"contents": [{"role": "user", "parts": parts}]});
        if json_mode {
            body["generationConfig"] = json!({"responseMimeType": "application/json", "temperature": 0.1});
        }
        let mut req = self.http.post(url).json(&body);
        req = match token {
            Some(t) => req.bearer_auth(t),
            None => req.header("x-goog-api-key", &self.cfg.gemini_api_key),
        };
        let resp = req.send().await.map_err(|e| e.to_string())?;
        let code = resp.status().as_u16();
        let data: Value = resp.json().await.map_err(|e| format!("{code}: {e}"))?;
        if code != 200 {
            let msg = data.pointer("/error/message").and_then(|m| m.as_str()).unwrap_or("");
            if code == 401 || code == 403 {
                // Force a fresh token next time.
                self.token.lock().await.token = None;
            }
            return Err(format!("Gemini returned {code}: {msg}"));
        }
        let text: String = data
            .pointer("/candidates/0/content/parts")
            .and_then(|p| p.as_array())
            .map(|ps| ps.iter().filter_map(|p| p.get("text").and_then(|t| t.as_str())).collect())
            .unwrap_or_default();
        let u = |k: &str| data.pointer(&format!("/usageMetadata/{k}")).and_then(|v| v.as_u64()).unwrap_or(0);
        Ok((text, u("promptTokenCount"), u("candidatesTokenCount")))
    }

    /// `(events, failed)`: failed = could not get an answer (not "no events").
    pub async fn analyze(&self, jpeg: &[u8], c: &CameraConfig, frame_w: usize, frame_h: usize, usage: &UsageMeter) -> (Vec<DetectedEvent>, bool) {
        if !self.available() {
            return (Vec::new(), true);
        }
        let prompt = build_prompt(c, frame_w, frame_h);
        let _permit = self.sem.acquire().await;
        self.breaker.lock().unwrap().total_calls += 1;
        let timeout = Duration::from_secs_f64(self.cfg.gemini_timeout_seconds);
        let images = [jpeg.to_vec()];
        match tokio::time::timeout(timeout, self.generate(&prompt, &images, true)).await {
            Ok(Ok((text, i, o))) => {
                self.breaker.lock().unwrap().failures = 0;
                usage.record(&c.camera_id, "gemini", &self.cfg.gemini_model, i, o);
                (parse_events(&text, c, Some(&self.cfg.gemini_model)), false)
            }
            Ok(Err(e)) => {
                log::error!("[{}] Gemini error: {e}", c.name);
                self.breaker.lock().unwrap().fail("Gemini");
                (Vec::new(), true)
            }
            Err(_) => {
                log::warn!("[{}] Gemini timeout", c.name);
                self.breaker.lock().unwrap().fail("Gemini");
                (Vec::new(), true)
            }
        }
    }

    /// Setup-time analysis; bypasses the breaker, errors go to the caller.
    pub async fn text_with_images(&self, prompt: &str, images: &[Vec<u8>], usage: &mut SetupUsage) -> Result<String, String> {
        let (text, i, o) = self.generate(prompt, images, false).await?;
        usage.add(&self.cfg.gemini_model, i, o);
        Ok(text)
    }
}

// ---------------------------------------------------------------- OpenAI

pub struct OpenAi {
    cfg: Arc<Config>,
    api: Arc<Api>,
    http: reqwest::Client,
    breaker: Mutex<Breaker>,
    sem: Semaphore,
}

impl OpenAi {
    pub fn new(cfg: Arc<Config>, api: Arc<Api>) -> OpenAi {
        let http = reqwest::Client::builder().timeout(Duration::from_secs_f64(cfg.openai_timeout_seconds.max(1.0))).build().expect("http client");
        OpenAi { sem: Semaphore::new(cfg.gemini_max_concurrent.max(1)), cfg, api, http, breaker: Mutex::new(Breaker::default()) }
    }

    fn via_backend(&self) -> bool {
        !self.cfg.device_token.is_empty()
    }

    pub fn configured(&self) -> bool {
        self.via_backend() || !self.cfg.openai_api_key.is_empty()
    }

    pub fn available(&self) -> bool {
        self.configured() && now() >= self.breaker.lock().unwrap().open_until
    }

    pub fn stats(&self) -> Value {
        self.breaker.lock().unwrap().stats()
    }

    async fn complete(&self, prompt: &str, images: &[Vec<u8>], json_mode: bool) -> Result<Answer, String> {
        let tok = |u: &Value, k: &str| u.get(k).and_then(|v| v.as_u64()).unwrap_or(0);
        if self.via_backend() {
            let resp = self
                .api
                .client
                .post(self.api.url("/api/edge/vision/openai"))
                .timeout(Duration::from_secs_f64(self.cfg.openai_timeout_seconds + 5.0))
                .json(&json!({"prompt": prompt, "images": images.iter().map(|i| b64(i)).collect::<Vec<_>>(), "json_mode": json_mode}))
                .send()
                .await
                .map_err(|e| e.to_string())?;
            if resp.status().as_u16() != 200 {
                return Err(format!("backend returned {}", resp.status().as_u16()));
            }
            let body: Value = resp.json().await.map_err(|e| e.to_string())?;
            let usage = body.get("usage").cloned().unwrap_or(json!({}));
            let text = body.get("text").and_then(|t| t.as_str()).unwrap_or("").to_string();
            return Ok((text, tok(&usage, "prompt_tokens"), tok(&usage, "completion_tokens")));
        }
        if self.cfg.openai_api_key.is_empty() {
            return Err("OPENAI_API_KEY not set".into());
        }
        let mut content = vec![json!({"type": "text", "text": prompt})];
        content.extend(images.iter().map(|i| json!({"type": "image_url", "image_url": {"url": format!("data:image/jpeg;base64,{}", b64(i))}})));
        let mut body = json!({"model": self.cfg.openai_vision_model, "messages": [{"role": "user", "content": content}]});
        if json_mode {
            body["response_format"] = json!({"type": "json_object"});
        }
        let resp = self
            .http
            .post(format!("{}/chat/completions", self.cfg.openai_base_url.trim_end_matches('/')))
            .bearer_auth(&self.cfg.openai_api_key)
            .json(&body)
            .send()
            .await
            .map_err(|e| e.to_string())?;
        if resp.status().as_u16() != 200 {
            return Err(format!("OpenAI returned {}", resp.status().as_u16()));
        }
        let data: Value = resp.json().await.map_err(|e| e.to_string())?;
        let usage = data.get("usage").cloned().unwrap_or(json!({}));
        let text = data.pointer("/choices/0/message/content").and_then(|t| t.as_str()).unwrap_or("").to_string();
        Ok((text, tok(&usage, "prompt_tokens"), tok(&usage, "completion_tokens")))
    }

    pub async fn analyze(&self, jpeg: &[u8], c: &CameraConfig, frame_w: usize, frame_h: usize, usage: &UsageMeter) -> (Vec<DetectedEvent>, bool) {
        if !self.available() {
            return (Vec::new(), true);
        }
        let prompt = build_prompt(c, frame_w, frame_h);
        let _permit = self.sem.acquire().await;
        self.breaker.lock().unwrap().total_calls += 1;
        let images = [jpeg.to_vec()];
        let timeout = Duration::from_secs_f64(self.cfg.openai_timeout_seconds + 10.0);
        match tokio::time::timeout(timeout, self.complete(&prompt, &images, true)).await {
            Ok(Ok((text, i, o))) => {
                self.breaker.lock().unwrap().failures = 0;
                usage.record(&c.camera_id, "openai", &self.cfg.openai_vision_model, i, o);
                (parse_events(&text, c, Some(&self.cfg.openai_vision_model)), false)
            }
            Ok(Err(e)) => {
                log::error!("[{}] OpenAI vision error: {e}", c.name);
                self.breaker.lock().unwrap().fail("OpenAI");
                (Vec::new(), true)
            }
            Err(_) => {
                log::error!("[{}] OpenAI vision error: timeout", c.name);
                self.breaker.lock().unwrap().fail("OpenAI");
                (Vec::new(), true)
            }
        }
    }

    pub async fn text_with_images(&self, prompt: &str, images: &[Vec<u8>], usage: &mut SetupUsage) -> Result<String, String> {
        let (text, i, o) = self.complete(prompt, images, false).await?;
        usage.add(&self.cfg.openai_vision_model, i, o);
        Ok(text)
    }
}

// ---------------------------------------------------------------- router

pub enum Provider {
    Gemini(Gemini),
    OpenAi(OpenAi),
}

impl Provider {
    fn name(&self) -> &'static str {
        match self {
            Provider::Gemini(_) => "gemini",
            Provider::OpenAi(_) => "openai",
        }
    }
}

pub struct Router {
    pub providers: Vec<Provider>,
    pub usage: UsageMeter,
    last_provider: Mutex<Option<&'static str>>,
    fallbacks: Mutex<u64>,
}

impl Router {
    pub fn new(cfg: Arc<Config>, api: Arc<Api>) -> Router {
        let mut providers = Vec::new();
        for n in cfg.vision_providers.split(',').map(|s| s.trim().to_lowercase()).filter(|s| !s.is_empty()) {
            match n.as_str() {
                "gemini" => providers.push(Provider::Gemini(Gemini::new(cfg.clone(), api.clone()))),
                "openai" => providers.push(Provider::OpenAi(OpenAi::new(cfg.clone(), api.clone()))),
                other => log::warn!("unknown vision provider {other:?} ignored"),
            }
        }
        if providers.is_empty() {
            providers.push(Provider::Gemini(Gemini::new(cfg, api)));
        }
        Router { providers, usage: UsageMeter::default(), last_provider: Mutex::new(None), fallbacks: Mutex::new(0) }
    }

    /// The next provider only when the previous could not answer.
    pub async fn analyze(&self, jpeg: &[u8], c: &CameraConfig, frame_w: usize, frame_h: usize) -> Vec<DetectedEvent> {
        let mut tried = false;
        for p in &self.providers {
            let avail = match p {
                Provider::Gemini(g) => g.available(),
                Provider::OpenAi(o) => o.available(),
            };
            if !avail {
                continue;
            }
            if tried {
                *self.fallbacks.lock().unwrap() += 1;
                log::info!("[{}] falling back to {}", c.name, p.name());
            }
            tried = true;
            let (events, failed) = match p {
                Provider::Gemini(g) => g.analyze(jpeg, c, frame_w, frame_h, &self.usage).await,
                Provider::OpenAi(o) => o.analyze(jpeg, c, frame_w, frame_h, &self.usage).await,
            };
            if !failed {
                *self.last_provider.lock().unwrap() = Some(p.name());
                return events;
            }
        }
        Vec::new()
    }

    pub async fn text_with_images(&self, prompt: &str, images: &[Vec<u8>], usage: &mut SetupUsage) -> Result<String, String> {
        let mut last = "no vision provider configured".to_string();
        for p in &self.providers {
            let r = match p {
                Provider::Gemini(g) => g.text_with_images(prompt, images, usage).await,
                Provider::OpenAi(o) if o.configured() => o.text_with_images(prompt, images, usage).await,
                Provider::OpenAi(_) => continue,
            };
            match r {
                Ok(t) => {
                    usage.provider = Some(p.name().to_string());
                    return Ok(t);
                }
                Err(e) => {
                    log::warn!("scene analysis via {} failed: {e}", p.name());
                    last = e;
                }
            }
        }
        Err(last)
    }

    pub fn stats(&self) -> Value {
        let providers: serde_json::Map<String, Value> = self
            .providers
            .iter()
            .map(|p| {
                let s = match p {
                    Provider::Gemini(g) => g.stats(),
                    Provider::OpenAi(o) => o.stats(),
                };
                (p.name().to_string(), s)
            })
            .collect();
        json!({"providers": providers, "last_provider": *self.last_provider.lock().unwrap(), "fallbacks": *self.fallbacks.lock().unwrap()})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cam(sens: &str) -> CameraConfig {
        CameraConfig::from_assignment(&json!({
            "camera_id": "c1", "org_id": "o", "ingest_mode": "rtsp_pull", "name": "Gate",
            "enabled_events": ["person", "loitering", "person_down"], "sensitivity": sens,
            "detection_zones": [{"name": "door", "points": [[0.1, 0.2], [1, 0], [0, 1]]}],
        }))
        .unwrap()
    }

    #[test]
    fn parse_filters_type_and_confidence() {
        let text = r#"{"events": [
            {"event_type": "person", "confidence": 0.9, "severity": "medium", "description": "a", "bounding_boxes": [{"x1": 1, "y1": 2, "x2": 3.7, "y2": 4, "label": "p"}]},
            {"event_type": "person", "confidence": 0.6},
            {"event_type": "vehicle", "confidence": 0.99}
        ]}"#;
        let e = parse_events(text, &cam("medium"), Some("m"));
        assert_eq!(e.len(), 1);
        assert_eq!(e[0].bounding_boxes[0], BoundingBox::new(1, 2, 3, 4, "p"));
        assert_eq!(e[0].ai_model.as_deref(), Some("m"));
        assert_eq!(parse_events(text, &cam("high"), None).len(), 2);
        assert!(parse_events("not json", &cam("high"), None).is_empty());
    }

    #[test]
    fn prompt_leaves_out_edge_only_types() {
        let p = build_prompt(&cam("medium"), 1280, 720);
        assert!(p.contains("Enabled detections: person, loitering\n"));
        assert!(p.contains("- door: region at [[0.1, 0.2], [1, 0], [0, 1]]"));
        assert!(p.contains("1280x720 frame"));
    }

    #[test]
    fn usage_drains_once() {
        let u = UsageMeter::default();
        u.record("c", "gemini", "m", 10, 2);
        u.record("c", "gemini", "m", 5, 1);
        let d = u.drain("c");
        assert_eq!(d[0]["calls"], 2);
        assert_eq!(d[0]["input_tokens"], 15);
        assert!(u.drain("c").is_empty());
    }

    #[test]
    fn expiry_formats() {
        assert_eq!(parse_expiry("2026-01-01T00:00:00+00:00"), Some(1767225600.0));
        assert_eq!(parse_expiry("2026-01-01T00:00:00"), Some(1767225600.0));
    }
}
