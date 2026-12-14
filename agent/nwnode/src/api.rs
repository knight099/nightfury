//! Backend calls with the device token and the edge protocol header
//! (`X-Nightwatch-Protocol`, keep in step with backend/app/core/edge_protocol.py).

use std::time::Duration;

use serde::de::DeserializeOwned;
use serde_json::Value;

pub const PROTOCOL_HEADER: &str = "X-Nightwatch-Protocol";
pub const PROTOCOL_VERSION: &str = "1";
pub const AGENT_VERSION: &str = concat!(env!("CARGO_PKG_VERSION"), "-rs");

#[derive(Clone)]
pub struct Api {
    pub base: String,
    pub token: String,
    pub http: reqwest::Client,
}

impl Api {
    pub fn new(base: &str, token: &str) -> Api {
        Api { base: base.trim_end_matches('/').to_string(), token: token.to_string(), http: client(Duration::from_secs(15)) }
    }

    fn req(&self, m: reqwest::Method, path: &str) -> reqwest::RequestBuilder {
        self.http.request(m, format!("{}{}", self.base, path)).bearer_auth(&self.token).header(PROTOCOL_HEADER, PROTOCOL_VERSION)
    }

    pub async fn get_json<T: DeserializeOwned>(&self, path: &str) -> Result<Option<T>, String> {
        let r = self.req(reqwest::Method::GET, path).send().await.map_err(|e| e.to_string())?;
        if r.status() == 404 {
            return Ok(None);
        }
        if !r.status().is_success() {
            return Err(format!("GET {path}: {}", r.status()));
        }
        r.json().await.map(Some).map_err(|e| e.to_string())
    }

    pub async fn post_json(&self, path: &str, body: &Value) -> Result<(), String> {
        let r = self.req(reqwest::Method::POST, path).json(body).send().await.map_err(|e| e.to_string())?;
        if r.status().as_u16() >= 300 {
            return Err(format!("POST {path} rejected: {}", r.status()));
        }
        Ok(())
    }

    /// GET with an ETag; Ok(None) on 304.
    pub async fn get_etag(&self, path: &str, etag: &str) -> Result<Option<(Value, String)>, String> {
        let mut rq = self.req(reqwest::Method::GET, path);
        if !etag.is_empty() {
            rq = rq.header("If-None-Match", etag);
        }
        let r = rq.send().await.map_err(|e| e.to_string())?;
        if r.status() == 304 {
            return Ok(None);
        }
        if !r.status().is_success() {
            return Err(format!("GET {path}: {}", r.status()));
        }
        let tag = r.headers().get("etag").and_then(|v| v.to_str().ok()).unwrap_or_default().to_string();
        Ok(Some((r.json().await.map_err(|e| e.to_string())?, tag)))
    }
}

pub fn client(timeout: Duration) -> reqwest::Client {
    reqwest::Client::builder().timeout(timeout).build().expect("http client")
}
