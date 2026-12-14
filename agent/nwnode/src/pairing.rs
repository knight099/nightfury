//! Pairing, as the Go agent does it (`internal/devicepair`, `internal/pairing`,
//! `internal/localui`): a preconfigured token, an installer's one-time code,
//! the legacy local web UI, or (default) device-initiated provisioning with a
//! crypto-secure 6-digit code, a QR banner on the console and on the LAN
//! until claimed, and the token fetched once.

use std::sync::Arc;
use std::time::{Duration, Instant};

use rand::Rng;
use serde::Deserialize;
use serde_json::json;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use crate::api::{client, AGENT_VERSION};
use crate::store::{machine_id, Store, Token};

/// Six digits from the OS CSPRNG (never a weaker generator).
pub fn generate_code() -> String {
    format!("{:06}", rand::rngs::OsRng.gen_range(0..1_000_000u32))
}

pub fn spaced(code: &str) -> String {
    if code.len() == 6 {
        format!("{} {}", &code[..3], &code[3..])
    } else {
        code.to_string()
    }
}

pub fn banner(code: &str, claim_url: &str) -> String {
    let art = qrcode::QrCode::with_error_correction_level(claim_url, qrcode::EcLevel::M)
        .map(|q| q.render::<qrcode::render::unicode::Dense1x2>().quiet_zone(true).build())
        .unwrap_or_else(|_| "(QR unavailable — use the code below)".into());
    format!("\n  Nightwatch setup\n\n{art}\n  Scan this QR code or visit nightwatch.ai/connect\n\n  Code: {}\n\n", spaced(code))
}

pub fn banner_html(code: &str, claim_url: &str) -> String {
    let svg = qrcode::QrCode::with_error_correction_level(claim_url, qrcode::EcLevel::M)
        .map(|q| q.render::<qrcode::render::svg::Color>().min_dimensions(256, 256).build())
        .unwrap_or_default();
    let esc = |s: &str| s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;");
    format!(
        "<!doctype html><html><head><meta charset=\"utf-8\"><title>Nightwatch setup</title><style>body{{background:#111;color:#eee;font-family:system-ui,sans-serif;text-align:center;padding:2rem}}.qr{{display:inline-block;background:#fff;padding:1rem;border-radius:8px}}.code{{font-size:2rem;letter-spacing:.3rem;margin-top:1.5rem}}</style></head><body><h1>Nightwatch setup</h1><p>Scan this QR code, or visit nightwatch.ai/connect and enter the code below.</p><div class=\"qr\">{svg}</div><div class=\"code\">{}</div></body></html>",
        esc(&spaced(code))
    )
}

#[derive(Deserialize, Default)]
struct StatusResp {
    #[serde(default)]
    status: String,
    #[serde(default)]
    device_token: String,
    #[serde(default)]
    relay_url: String,
    #[serde(default)]
    org_id: String,
    #[serde(default)]
    agent_id: String,
}

/// Exchange an installer / local-UI code for a device token.
pub async fn pair_with_code(backend: &str, code: &str, machine: &str, pubkey: &str) -> Result<Token, String> {
    let r = client(Duration::from_secs(10))
        .post(format!("{backend}/api/agents/pair"))
        .json(&json!({"code": code, "machine_id": machine, "pubkey": pubkey, "version": AGENT_VERSION}))
        .send()
        .await
        .map_err(|e| e.to_string())?;
    if r.status() != 200 {
        return Err(format!("pair failed: {}", r.status().as_u16()));
    }
    let s: StatusResp = r.json().await.map_err(|e| e.to_string())?;
    Ok(Token { device_token: s.device_token, relay_url: s.relay_url, org_id: s.org_id, agent_id: s.agent_id })
}

/// POST /api/devices/provision → (display code, claim URL).
pub async fn provision(backend: &str, device_id: &str, code: &str, pubkey: &str, machine: &str) -> Result<(String, String), String> {
    let r = client(Duration::from_secs(15))
        .post(format!("{backend}/api/devices/provision"))
        .json(&json!({"device_id": device_id, "code": code, "pubkey": pubkey, "machine_id": machine, "version": AGENT_VERSION}))
        .send()
        .await
        .map_err(|e| format!("provision request failed: {e}"))?;
    if r.status() != 201 {
        return Err(format!("provision failed: HTTP {}", r.status().as_u16()));
    }
    let v: serde_json::Value = r.json().await.map_err(|e| e.to_string())?;
    Ok((v["code"].as_str().unwrap_or_default().to_string(), v["claim_url"].as_str().unwrap_or_default().to_string()))
}

/// Poll every 5 s for up to 10 min until the device is claimed.
pub async fn poll_until_claimed(backend: &str, device_id: &str, every: Duration, limit: Duration) -> Result<Token, String> {
    let http = client(Duration::from_secs(15));
    let deadline = Instant::now() + limit;
    loop {
        if Instant::now() > deadline {
            return Err("provisioning timed out — code expired; restart device to generate a new code".into());
        }
        if let Ok(r) = http.get(format!("{backend}/api/devices/{device_id}/status")).send().await {
            if r.status() == 200 {
                if let Ok(s) = r.json::<StatusResp>().await {
                    match s.status.as_str() {
                        "claimed" => return Ok(Token { device_token: s.device_token, relay_url: s.relay_url, org_id: s.org_id, agent_id: s.agent_id }),
                        "expired" => return Err("code expired before it was claimed; restart device to generate a new code".into()),
                        "delivered" => return Err("device token was already delivered; restart device to pair again".into()),
                        _ => {}
                    }
                }
            }
        }
        tokio::time::sleep(every).await;
    }
}

// ---------- tiny local HTTP server (banner page; legacy pair UI) ----------

pub struct Request {
    pub method: String,
    pub path: String,
    pub body: Vec<u8>,
}

pub async fn read_request(s: &mut tokio::net::TcpStream) -> Option<Request> {
    let mut buf = Vec::new();
    let mut tmp = [0u8; 2048];
    let head_end = loop {
        let n = tokio::time::timeout(Duration::from_secs(5), s.read(&mut tmp)).await.ok()?.ok()?;
        if n == 0 {
            return None;
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(i) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break i + 4;
        }
        if buf.len() > 16 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let mut lines = head.lines();
    let mut first = lines.next()?.split_whitespace();
    let (method, path) = (first.next()?.to_string(), first.next()?.to_string());
    let len: usize = lines.filter_map(|l| l.split_once(':')).find(|(k, _)| k.eq_ignore_ascii_case("content-length")).and_then(|(_, v)| v.trim().parse().ok()).unwrap_or(0).min(64 * 1024);
    let mut body = buf[head_end..].to_vec();
    while body.len() < len {
        let n = tokio::time::timeout(Duration::from_secs(5), s.read(&mut tmp)).await.ok()?.ok()?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&tmp[..n]);
    }
    body.truncate(len);
    Some(Request { method, path, body })
}

pub async fn respond(s: &mut tokio::net::TcpStream, status: u16, ctype: &str, body: &str) {
    let reason = match status {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        _ => "",
    };
    let _ = s.write_all(format!("HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await;
}

/// Read-only banner page on the LAN until `stop` fires.
pub async fn serve_banner(addr: String, html: String, mut stop: tokio::sync::watch::Receiver<bool>) {
    let Ok(l) = tokio::net::TcpListener::bind(&addr).await else {
        log::warn!("local UI banner: cannot listen on {addr}");
        return;
    };
    let html = Arc::new(html);
    loop {
        tokio::select! {
            _ = stop.changed() => return,
            a = l.accept() => {
                let Ok((mut s, _)) = a else { continue };
                let html = html.clone();
                tokio::spawn(async move {
                    match read_request(&mut s).await {
                        Some(r) if r.path == "/" => respond(&mut s, 200, "text/html; charset=utf-8", &html).await,
                        _ => respond(&mut s, 404, "text/plain", "not found").await,
                    }
                });
            }
        }
    }
}

const LOCAL_PAGE: &str = r#"<!doctype html><html><head><meta charset="utf-8"><title>Nightwatch</title></head><body style="font-family:system-ui;background:#111;color:#eee;text-align:center;padding:2rem"><h1>Pair this box</h1><p>Enter the 6-digit code from the dashboard.</p><input id="c" maxlength="6" style="font-size:2rem;width:8rem"><button onclick="fetch('/api/pair',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:document.getElementById('c').value})}).then(r=>r.text()).then(t=>document.getElementById('o').textContent=t)">Pair</button><p id="o"></p></body></html>"#;

/// Legacy AGENT_PAIR_MODE=localui: a page that takes the dashboard's code.
pub async fn serve_pair_ui(addr: String, backend: String, store: Arc<Store>) {
    let Ok(l) = tokio::net::TcpListener::bind(&addr).await else {
        log::warn!("local UI: cannot listen on {addr}");
        return;
    };
    let re = regex::Regex::new(r"^\d{6}$").unwrap();
    while let Ok((mut s, _)) = l.accept().await {
        let (backend, store, re) = (backend.clone(), store.clone(), re.clone());
        tokio::spawn(async move {
            let Some(r) = read_request(&mut s).await else { return };
            match (r.method.as_str(), r.path.as_str()) {
                ("POST", "/api/pair") => {
                    let code = serde_json::from_slice::<serde_json::Value>(&r.body).ok().and_then(|v| v["code"].as_str().map(str::to_string));
                    let Some(code) = code else { return respond(&mut s, 400, "text/plain", "bad json").await };
                    if !re.is_match(&code) {
                        return respond(&mut s, 400, "text/plain", "code must be 6 digits").await;
                    }
                    match pair_with_code(&backend, &code, &machine_id(), &store.pubkey()).await.and_then(|t| store.save(&t).map_err(|e| e.to_string())) {
                        Ok(()) => respond(&mut s, 200, "application/json", r#"{"ok":true}"#).await,
                        Err(e) => respond(&mut s, 400, "text/plain", &e).await,
                    }
                }
                ("GET", "/api/status") => respond(&mut s, 200, "application/json", &json!({"paired": store.exists()}).to_string()).await,
                ("GET", "/") => respond(&mut s, 200, "text/html; charset=utf-8", LOCAL_PAGE).await,
                _ => respond(&mut s, 404, "text/plain", "not found").await,
            }
        });
    }
}

/// Make sure this box holds a device token; returns it.
pub async fn ensure_paired(cfg: &crate::config::Config, store: Arc<Store>, shutdown: &mut tokio::sync::watch::Receiver<bool>) -> Result<Token, String> {
    if store.exists() {
        return store.load();
    }
    if !cfg.device_token.is_empty() {
        let t = Token { device_token: cfg.device_token.clone(), org_id: cfg.org_id.clone(), agent_id: cfg.agent_id.clone(), ..Default::default() };
        store.save(&t).map_err(|e| e.to_string())?;
        log::info!("using preconfigured agent token; skipping pairing");
        return Ok(t);
    }
    let (mid, pubkey) = (machine_id(), store.pubkey());
    if !cfg.pair_code.is_empty() {
        let t = pair_with_code(&cfg.backend, &cfg.pair_code, &mid, &pubkey).await.map_err(|e| format!("automatic installer pairing failed: {e}"))?;
        store.save(&t).map_err(|e| e.to_string())?;
        log::info!("installer pairing complete");
        return Ok(t);
    }
    if cfg.pair_mode == "localui" {
        log::info!("pairing via local UI on {}", cfg.local_ui_addr);
        let srv = tokio::spawn(serve_pair_ui(cfg.ui_bind(), cfg.backend.clone(), store.clone()));
        while !store.exists() {
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(2)) => {}
                _ = shutdown.changed() => { srv.abort(); return Err("shutting down before pairing completed".into()); }
            }
        }
        srv.abort();
        return store.load();
    }
    let device_id = store.device_id();
    let code = generate_code();
    let (display, claim) = provision(&cfg.backend, &device_id, &code, &pubkey, &mid).await?;
    print!("{}", banner(&display, &claim));
    log::info!("DEVICE PAIRING CODE: {display} — enter at nightwatch.ai → Cameras → Connect Device");
    let (stop_tx, stop_rx) = tokio::sync::watch::channel(false);
    let page = tokio::spawn(serve_banner(cfg.ui_bind(), banner_html(&display, &claim), stop_rx));
    let (d2, c2) = (display.clone(), claim.clone());
    let reprint = tokio::spawn(async move {
        loop {
            tokio::time::sleep(Duration::from_secs(30)).await;
            print!("{}", banner(&d2, &c2));
        }
    });
    let res = tokio::select! {
        r = poll_until_claimed(&cfg.backend, &device_id, Duration::from_secs(5), Duration::from_secs(600)) => r,
        _ = shutdown.changed() => Err("shutting down before pairing completed".into()),
    };
    let _ = stop_tx.send(true);
    reprint.abort();
    let _ = page.await;
    let t = res?;
    store.save(&t).map_err(|e| e.to_string())?;
    log::info!("device claimed (agent {})", t.agent_id);
    Ok(t)
}

pub fn validate_identity(t: &Token, cfg: &crate::config::Config) -> Result<(), String> {
    if !cfg.org_id.is_empty() && !t.org_id.is_empty() && cfg.org_id != t.org_id {
        return Err(format!("token org_id {} does not match configured AGENT_ORG_ID {}", t.org_id, cfg.org_id));
    }
    if !cfg.agent_id.is_empty() && !t.agent_id.is_empty() && cfg.agent_id != t.agent_id {
        return Err(format!("token agent_id {} does not match configured AGENT_ID {}", t.agent_id, cfg.agent_id));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codes_and_banners() {
        for _ in 0..100 {
            let c = generate_code();
            assert!(c.len() == 6 && c.chars().all(|x| x.is_ascii_digit()));
        }
        assert_eq!(spaced("123456"), "123 456");
        let b = banner("123456", "https://x/claim/abc");
        assert!(b.contains("Code: 123 456") && b.contains('█'));
        let h = banner_html("123456", "https://x/claim/abc");
        assert!(h.contains("<svg") && h.contains("123 456"));
    }

    /// Provision + poll + banner page against an in-process fake backend.
    #[tokio::test]
    async fn device_initiated_pairing() {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", l.local_addr().unwrap());
        tokio::spawn(async move {
            let mut polls = 0;
            while let Ok((mut s, _)) = l.accept().await {
                let r = read_request(&mut s).await.unwrap();
                if r.path == "/api/devices/provision" {
                    let v: serde_json::Value = serde_json::from_slice(&r.body).unwrap();
                    assert_eq!(v["code"].as_str().unwrap().len(), 6);
                    let body = json!({"code": "NW-123456", "claim_url": "https://x/c/1"}).to_string();
                    let _ = s.write_all(format!("HTTP/1.1 201 Created\r\nContent-Length: {}\r\n\r\n{body}", body.len()).as_bytes()).await;
                } else {
                    polls += 1;
                    let body = if polls < 2 { json!({"status": "pending"}) } else { json!({"status": "claimed", "device_token": "dt", "org_id": "o", "agent_id": "a"}) }.to_string();
                    respond(&mut s, 200, "application/json", &body).await;
                }
            }
        });
        let (code, claim) = provision(&base, "dev", &generate_code(), "pk", "m").await.unwrap();
        assert_eq!((code.as_str(), claim.as_str()), ("NW-123456", "https://x/c/1"));
        let t = poll_until_claimed(&base, "dev", Duration::from_millis(20), Duration::from_secs(5)).await.unwrap();
        assert_eq!(t.device_token, "dt");
    }
}
