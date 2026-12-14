//! The control WebSocket (Go `internal/control`): dials
//! `/api/agents/me/control` with the device token in the Authorization
//! header (never the query string), reconnects with backoff (≤30 s), answers
//! `signal_offer` with `signal_answer` (always, with `error` on failure, so
//! the backend never waits out its timeout), and runs `scan_now` (one probe
//! at a time, 10 s cooldown), `edge_output` and `resolve_channels`. Power
//! notices queue while disconnected (32 kept) and go out in order.

use std::collections::VecDeque;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use futures::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tokio::sync::{mpsc, Notify};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message;

use crate::api::{Api, PROTOCOL_HEADER, PROTOCOL_VERSION};
use crate::outputs::Outputs;
use crate::viewer::Viewer;

pub const MAX_NOTICES: usize = 32;
pub const SCAN_COOLDOWN: Duration = Duration::from_secs(10);

pub struct Control {
    api: Api,
    viewer: Arc<Viewer>,
    outputs: Arc<Outputs>,
    notices: Mutex<VecDeque<Value>>,
    wake: Notify,
    scan: tokio::sync::Mutex<Option<Instant>>,
}

pub fn ws_url(backend: &str) -> Result<String, String> {
    let mut u = url::Url::parse(backend).map_err(|e| e.to_string())?;
    let scheme = if u.scheme() == "http" { "ws" } else { "wss" };
    u.set_scheme(scheme).map_err(|_| "bad scheme".to_string())?;
    u.set_path("/api/agents/me/control");
    u.set_query(None);
    Ok(u.to_string())
}

impl Control {
    pub fn new(api: Api, viewer: Arc<Viewer>, outputs: Arc<Outputs>) -> Arc<Control> {
        Arc::new(Control { api, viewer, outputs, notices: Mutex::new(VecDeque::new()), wake: Notify::new(), scan: tokio::sync::Mutex::new(None) })
    }

    pub fn send_notice(&self, n: Value) {
        let mut q = self.notices.lock().unwrap();
        if q.len() >= MAX_NOTICES {
            q.pop_front();
        }
        q.push_back(n);
        drop(q);
        self.wake.notify_one();
    }

    pub fn pending_notices(&self) -> usize {
        self.notices.lock().unwrap().len()
    }

    pub async fn flush_notices(&self, d: Duration) {
        let end = Instant::now() + d;
        while self.pending_notices() > 0 && Instant::now() < end {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    pub async fn run(self: Arc<Self>, mut shutdown: tokio::sync::watch::Receiver<bool>) {
        let mut backoff = Duration::from_secs(1);
        loop {
            let started = Instant::now();
            let r = tokio::select! {
                r = self.clone().run_once() => r,
                _ = shutdown.changed() => return,
            };
            if started.elapsed() > Duration::from_secs(60) {
                backoff = Duration::from_secs(1);
            }
            log::warn!("control channel disconnected: {}, retrying in {backoff:?}", r.err().unwrap_or_else(|| "closed".into()));
            tokio::select! {
                _ = tokio::time::sleep(backoff) => {}
                _ = shutdown.changed() => return,
            }
            backoff = (backoff * 2).min(Duration::from_secs(30));
        }
    }

    async fn run_once(self: Arc<Self>) -> Result<(), String> {
        let mut req = ws_url(&self.api.base)?.into_client_request().map_err(|e| e.to_string())?;
        req.headers_mut().insert("Authorization", format!("Bearer {}", self.api.token).parse().map_err(|_| "bad token")?);
        req.headers_mut().insert(PROTOCOL_HEADER, PROTOCOL_VERSION.parse().unwrap());
        let (ws, _) = tokio::time::timeout(Duration::from_secs(15), tokio_tungstenite::connect_async(req)).await.map_err(|_| "connect timeout".to_string())?.map_err(|e| e.to_string())?;
        log::info!("control channel connected");
        let (mut sink, mut stream) = ws.split();
        let (tx, mut rx) = mpsc::channel::<Message>(64);
        let writer = tokio::spawn(async move {
            while let Some(m) = rx.recv().await {
                if sink.send(m).await.is_err() {
                    break;
                }
            }
        });
        let me = self.clone();
        let tx2 = tx.clone();
        let notices = tokio::spawn(async move {
            loop {
                loop {
                    let Some(n) = me.notices.lock().unwrap().front().cloned() else { break };
                    if tx2.send(Message::Text(n.to_string().into())).await.is_err() {
                        return;
                    }
                    me.notices.lock().unwrap().pop_front();
                }
                me.wake.notified().await;
            }
        });
        let res = loop {
            let msg = match stream.next().await {
                None => break Ok(()),
                Some(Err(e)) => break Err(e.to_string()),
                Some(Ok(m)) => m,
            };
            match msg {
                Message::Text(t) => {
                    let Ok(v) = serde_json::from_str::<Value>(&t) else { continue };
                    self.clone().dispatch(v, tx.clone());
                }
                Message::Ping(p) => {
                    let _ = tx.send(Message::Pong(p)).await;
                }
                Message::Close(f) => break Err(format!("closed by server ({})", f.map(|f| f.code.to_string()).unwrap_or_default())),
                _ => {}
            }
        };
        notices.abort();
        writer.abort();
        res
    }

    fn dispatch(self: Arc<Self>, v: Value, tx: mpsc::Sender<Message>) {
        match v["type"].as_str().unwrap_or_default() {
            "signal_offer" => {
                tokio::spawn(async move {
                    let reply = self.answer(&v).await;
                    let _ = tx.send(Message::Text(reply.to_string().into())).await;
                });
            }
            "scan_now" => {
                tokio::spawn(async move { self.scan_now().await });
            }
            "edge_output" => {
                let o = self.outputs.clone();
                tokio::spawn(async move { o.handle(&v).await });
            }
            "resolve_channels" => {
                tokio::spawn(async move { crate::discovery::resolve_channels(&self.api).await });
            }
            _ => {}
        }
    }

    pub async fn answer(&self, v: &Value) -> Value {
        let s = |k: &str| v[k].as_str().unwrap_or_default().to_string();
        let (cam, request_id) = (s("camera_id"), s("request_id"));
        let mut out = json!({"type": "signal_answer", "request_id": request_id});
        let offer = s("offer");
        if offer.is_empty() {
            out["error"] = json!("offer must be a non-empty SDP string");
            return out;
        }
        match self.viewer.handle_offer(&cam, &s("view_token"), &s("quality"), &offer).await {
            Ok(sdp) => out["answer"] = json!(sdp),
            Err(e) => {
                log::warn!("live view offer for camera {cam} refused: {e}");
                out["error"] = json!(e);
            }
        }
        out
    }

    /// One probe at a time; a request within the cooldown is dropped.
    pub async fn scan_now(&self) -> bool {
        let mut last = self.scan.lock().await;
        if last.is_some_and(|t| t.elapsed() < SCAN_COOLDOWN) {
            log::info!("scan_now dropped: within the {SCAN_COOLDOWN:?} cooldown");
            return false;
        }
        *last = Some(Instant::now());
        match crate::discovery::discover(Duration::from_secs(5)).await {
            Ok(d) => {
                log::info!("scan_now: {} device(s) found", d.len());
                if let Err(e) = crate::discovery::report(&self.api, &d).await {
                    log::warn!("scan_now: report failed: {e}");
                }
            }
            Err(e) => log::warn!("scan_now: discovery failed: {e}"),
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::live::Live;

    #[test]
    fn urls() {
        assert_eq!(ws_url("http://localhost:8080").unwrap(), "ws://localhost:8080/api/agents/me/control");
        assert_eq!(ws_url("https://api.x.com/").unwrap(), "wss://api.x.com/api/agents/me/control");
    }

    /// Against an in-process WebSocket "backend": auth header, offer refused
    /// with an explicit error, queued notices delivered after connecting.
    #[tokio::test]
    async fn talks_to_a_backend() {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", l.local_addr().unwrap());
        let (got_tx, mut got_rx) = mpsc::channel::<Value>(8);
        tokio::spawn(async move {
            let (s, _) = l.accept().await.unwrap();
            let mut auth = String::new();
            let ws = tokio_tungstenite::accept_hdr_async(s, |r: &tokio_tungstenite::tungstenite::handshake::server::Request, resp| {
                auth = r.headers().get("authorization").unwrap().to_str().unwrap().to_string();
                assert_eq!(r.headers().get(PROTOCOL_HEADER).unwrap(), PROTOCOL_VERSION);
                assert!(r.uri().query().is_none());
                Ok(resp)
            })
            .await
            .unwrap();
            assert_eq!(auth, "Bearer devtok");
            let (mut sink, mut st) = ws.split();
            sink.send(Message::Text(json!({"type": "signal_offer", "camera_id": "c", "request_id": "r1", "offer": "v=0", "view_token": "bad"}).to_string().into())).await.unwrap();
            while let Some(Ok(Message::Text(t))) = st.next().await {
                got_tx.send(serde_json::from_str(&t).unwrap()).await.unwrap();
            }
        });
        let live = Live::new(vec![], crate::live::retina_puller());
        let c = Control::new(Api::new(&base, "devtok"), Arc::new(Viewer::new("s", live, vec![])), Outputs::load(""));
        c.send_notice(json!({"type": "power", "state": "awake"}));
        let (_tx, rx) = tokio::sync::watch::channel(false);
        tokio::spawn(c.clone().run(rx));
        let mut seen = Vec::new();
        for _ in 0..2 {
            seen.push(tokio::time::timeout(Duration::from_secs(5), got_rx.recv()).await.unwrap().unwrap());
        }
        seen.sort_by_key(|v| v["type"].as_str().unwrap().to_string());
        assert_eq!(seen[0]["state"], "awake");
        assert_eq!(seen[1]["type"], "signal_answer");
        assert_eq!(seen[1]["request_id"], "r1");
        assert_eq!(seen[1]["error"], "invalid view token");
        assert_eq!(c.pending_notices(), 0);
    }
}
