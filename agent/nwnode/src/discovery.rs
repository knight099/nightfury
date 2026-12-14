//! ONVIF on the LAN, as the Go agent (`internal/discovery`): WS-Discovery
//! probe on 239.255.255.250:3702, GetProfiles / GetStreamUri with a
//! WS-Security PasswordDigest, the periodic reporter, the resolve-job poller
//! and `resolve_channels`. NVR credentials are never logged; a SOAP failure
//! is logged by fault code only, and channel reports carry no stream URI.

use std::collections::HashSet;
use std::time::Duration;

use base64::Engine;
use rand::RngCore;
use serde::Deserialize;
use serde_json::json;
use sha1::{Digest, Sha1};

use crate::api::Api;

#[derive(Debug, Clone, PartialEq)]
pub struct Device {
    pub uuid: String,
    pub name: String,
    pub xaddr: String,
}

const MEDIA_NS: &str = "http://www.onvif.org/ver10/media/wsdl";

pub fn probe(msg_id: &str) -> String {
    format!(
        r#"<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">
  <e:Header><w:MessageID>uuid:{msg_id}</w:MessageID><w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To><w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
  <e:Body><d:Probe><d:Types xmlns:dn="http://www.onvif.org/ver10/network/wsdl">dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body>
</e:Envelope>"#
    )
}

fn child<'a>(n: roxmltree::Node<'a, 'a>, name: &str) -> Option<roxmltree::Node<'a, 'a>> {
    n.children().find(|c| c.tag_name().name() == name)
}

fn desc<'a>(doc: &'a roxmltree::Document<'a>, name: &str) -> impl Iterator<Item = roxmltree::Node<'a, 'a>> + 'a {
    let name = name.to_string();
    doc.descendants().filter(move |n| n.tag_name().name() == name)
}

fn text(n: Option<roxmltree::Node>) -> String {
    n.and_then(|n| n.text()).unwrap_or_default().trim().to_string()
}

pub fn extract_name(scopes: &str) -> String {
    scopes.split_whitespace().find_map(|s| s.find("/name/").map(|i| s[i + 6..].to_string())).unwrap_or_else(|| "unknown".into())
}

pub fn parse_probe_matches(xml: &str) -> Result<Vec<Device>, String> {
    let doc = roxmltree::Document::parse(xml).map_err(|e| e.to_string())?;
    Ok(desc(&doc, "ProbeMatch")
        .map(|m| Device {
            uuid: text(child(m, "EndpointReference").and_then(|e| child(e, "Address"))),
            xaddr: text(child(m, "XAddrs")).split_whitespace().next().unwrap_or_default().to_string(),
            name: extract_name(&text(child(m, "Scopes"))),
        })
        .collect())
}

pub async fn discover(timeout: Duration) -> Result<Vec<Device>, String> {
    let sock = tokio::net::UdpSocket::bind("0.0.0.0:0").await.map_err(|e| e.to_string())?;
    sock.send_to(probe(&uuid::Uuid::new_v4().to_string()).as_bytes(), "239.255.255.250:3702").await.map_err(|e| e.to_string())?;
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    let deadline = tokio::time::Instant::now() + timeout;
    let mut buf = vec![0u8; 32 * 1024];
    while let Ok(Ok((n, _))) = tokio::time::timeout_at(deadline, sock.recv_from(&mut buf)).await {
        if let Ok(devs) = parse_probe_matches(&String::from_utf8_lossy(&buf[..n])) {
            for d in devs {
                if seen.insert(d.uuid.clone()) {
                    out.push(d);
                }
            }
        }
    }
    Ok(out)
}

/// WS-Security UsernameToken with PasswordDigest = b64(sha1(nonce + created + password)).
pub fn ws_security(user: &str, pass: &str, nonce: &[u8], created: &str) -> String {
    let mut h = Sha1::new();
    h.update(nonce);
    h.update(created.as_bytes());
    h.update(pass.as_bytes());
    let b64 = base64::engine::general_purpose::STANDARD;
    let esc = |s: &str| s.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
    format!(
        r#"<wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"><wsse:UsernameToken><wsse:Username>{}</wsse:Username><wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">{}</wsse:Password><wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">{}</wsse:Nonce><wsu:Created>{created}</wsu:Created></wsse:UsernameToken></wsse:Security>"#,
        esc(user),
        b64.encode(h.finalize()),
        b64.encode(nonce)
    )
}

fn fresh_security(user: &str, pass: &str) -> String {
    let mut nonce = [0u8; 16];
    rand::rngs::OsRng.fill_bytes(&mut nonce);
    ws_security(user, pass, &nonce, &chrono::Utc::now().format("%Y-%m-%dT%H:%M:%S%.3fZ").to_string())
}

/// A SOAP failure: Display never carries the body.
#[derive(Debug)]
pub struct SoapError {
    pub action: String,
    pub status: u16,
    pub body: String,
}

impl std::fmt::Display for SoapError {
    fn fmt(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
        if self.status == 0 {
            write!(f, "onvif {}: {}", self.action.rsplit('/').next().unwrap_or(""), self.body)
        } else {
            write!(f, "onvif {}: status {}", self.action.rsplit('/').next().unwrap_or(""), self.status)
        }
    }
}

impl SoapError {
    pub fn fault_code(&self) -> String {
        roxmltree::Document::parse(&self.body)
            .ok()
            .and_then(|d| desc(&d, "Fault").next().and_then(|f| child(f, "Code")).and_then(|c| child(c, "Value")).and_then(|v| v.text()).map(str::to_string))
            .unwrap_or_default()
    }
}

fn onvif_client() -> reqwest::Client {
    // LAN cameras often present self-signed certificates; this device is
    // already trusted with the NVR's admin credentials on the LAN.
    reqwest::Client::builder().timeout(Duration::from_secs(10)).danger_accept_invalid_certs(true).build().expect("client")
}

async fn post_soap(c: &reqwest::Client, xaddr: &str, action: &str, security: &str, body: &str) -> Result<String, SoapError> {
    let env = format!(r#"<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Header>{security}</s:Header><s:Body>{body}</s:Body></s:Envelope>"#);
    let err = |status: u16, body: String| SoapError { action: action.to_string(), status, body };
    let r = c
        .post(xaddr)
        .header("Content-Type", "application/soap+xml; charset=utf-8")
        .header("SOAPAction", action)
        .body(env)
        .send()
        .await
        .map_err(|e| err(0, if e.is_timeout() { "timeout".into() } else { "request failed".into() }))?;
    let status = r.status().as_u16();
    let text = r.text().await.unwrap_or_default();
    if status >= 300 {
        return Err(err(status, text));
    }
    Ok(text)
}

pub fn parse_profile_tokens(xml: &str) -> Result<Vec<String>, String> {
    let doc = roxmltree::Document::parse(xml).map_err(|e| e.to_string())?;
    let t: Vec<String> = desc(&doc, "Profiles").filter_map(|p| p.attribute("token").map(str::to_string)).filter(|t| !t.is_empty()).collect();
    if t.is_empty() {
        return Err("no media profiles found".into());
    }
    Ok(t)
}

pub fn parse_stream_uri(xml: &str) -> Result<String, String> {
    let doc = roxmltree::Document::parse(xml).map_err(|e| e.to_string())?;
    let u = desc(&doc, "MediaUri").next().map(|m| text(child(m, "Uri"))).unwrap_or_default();
    if u.is_empty() {
        return Err("no Uri element found".into());
    }
    Ok(u)
}

fn stream_uri_body(token: &str) -> String {
    let esc = token.replace('&', "&amp;").replace('<', "&lt;");
    format!(r#"<trt:GetStreamUri xmlns:trt="{MEDIA_NS}" xmlns:tt="http://www.onvif.org/ver10/schema"><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup><trt:ProfileToken>{esc}</trt:ProfileToken></trt:GetStreamUri>"#)
}

pub fn with_credentials(raw: &str, user: &str, pass: &str) -> Result<String, String> {
    let mut u = url::Url::parse(raw).map_err(|e| format!("parse stream uri: {e}"))?;
    let _ = u.set_username(user);
    let _ = u.set_password(Some(pass));
    Ok(u.to_string())
}

async fn profiles(c: &reqwest::Client, xaddr: &str, user: &str, pass: &str) -> Result<Vec<String>, String> {
    let body = format!(r#"<trt:GetProfiles xmlns:trt="{MEDIA_NS}"/>"#);
    let r = post_soap(c, xaddr, &format!("{MEDIA_NS}/GetProfiles"), &fresh_security(user, pass), &body).await.map_err(|e| format!("GetProfiles: {e} {}", e.fault_code()))?;
    parse_profile_tokens(&r).map_err(|e| format!("GetProfiles: {e}"))
}

async fn stream_uri(c: &reqwest::Client, xaddr: &str, user: &str, pass: &str, token: &str) -> Result<String, SoapError> {
    let r = post_soap(c, xaddr, &format!("{MEDIA_NS}/GetStreamUri"), &fresh_security(user, pass), &stream_uri_body(token)).await?;
    parse_stream_uri(&r).map_err(|e| SoapError { action: "GetStreamUri".into(), status: 0, body: e })
}

/// The RTSP URL (credentials embedded) for one profile, or the first one.
pub async fn resolve_stream_uri(xaddr: &str, user: &str, pass: &str, profile: Option<&str>) -> Result<String, String> {
    let c = onvif_client();
    let token = match profile {
        Some(t) if !t.is_empty() => t.to_string(),
        _ => profiles(&c, xaddr, user, pass).await?.remove(0),
    };
    let uri = stream_uri(&c, xaddr, user, pass, &token).await.map_err(|e| format!("GetStreamUri: {e}"))?;
    with_credentials(&uri, user, pass)
}

/// Profile tokens of every channel that resolves (dead channels skipped).
pub async fn resolve_all(xaddr: &str, user: &str, pass: &str) -> Result<Vec<String>, String> {
    let c = onvif_client();
    let mut out = Vec::new();
    for t in profiles(&c, xaddr, user, pass).await? {
        match stream_uri(&c, xaddr, user, pass, &t).await {
            Ok(_) => out.push(t),
            Err(e) => log::warn!("nvr channel skipped: profile_token={t} fault_code={}", e.fault_code()),
        }
    }
    if out.is_empty() {
        return Err("no profile resolved a stream uri".into());
    }
    Ok(out)
}

pub async fn report(api: &Api, devs: &[Device]) -> Result<(), String> {
    let d: Vec<_> = devs.iter().map(|d| json!({"uuid": d.uuid, "name": d.name, "xaddr": d.xaddr})).collect();
    api.post_json("/api/agents/me/discovered", &json!({"devices": d})).await
}

pub async fn run_reporter(api: Api, every: Duration) {
    loop {
        match discover(Duration::from_secs(5)).await {
            Ok(d) => {
                log::info!("onvif discovery complete: {} device(s)", d.len());
                if let Err(e) = report(&api, &d).await {
                    log::warn!("discovery report failed: {e}");
                }
            }
            Err(e) => log::warn!("onvif discovery failed: {e}"),
        }
        tokio::time::sleep(every).await;
    }
}

#[derive(Deserialize)]
struct Job {
    camera_id: String,
    xaddr: String,
    #[serde(default)]
    user: String,
    #[serde(default)]
    pass: String,
    #[serde(default)]
    profile_token: String,
}

#[derive(Deserialize)]
struct Jobs {
    #[serde(default)]
    jobs: Vec<Job>,
}

pub async fn resolve_once(api: &Api) {
    let jobs = match api.get_json::<Jobs>("/api/agents/me/resolve-jobs").await {
        Ok(j) => j.map(|j| j.jobs).unwrap_or_default(),
        Err(e) => {
            log::warn!("fetch resolve jobs failed: {e}");
            return;
        }
    };
    for j in jobs {
        let body = match resolve_stream_uri(&j.xaddr, &j.user, &j.pass, Some(&j.profile_token)).await {
            Ok(u) => {
                log::info!("resolved stream uri for camera {}", j.camera_id);
                json!({"rtsp_url": u})
            }
            Err(e) => {
                log::warn!("resolve stream uri failed for camera {}: {e}", j.camera_id);
                json!({"error": e})
            }
        };
        if let Err(e) = api.post_json(&format!("/api/agents/me/resolve-jobs/{}", j.camera_id), &body).await {
            log::warn!("post resolve result failed for camera {}: {e}", j.camera_id);
        }
    }
}

pub async fn run_resolver(api: Api, every: Duration) {
    loop {
        resolve_once(&api).await;
        tokio::time::sleep(every).await;
    }
}

#[derive(Deserialize)]
struct Creds {
    xaddr: String,
    username: String,
    password: String,
}

/// `resolve_channels`: read (and, server-side, delete) the staged NVR
/// credentials, enumerate channels, report profile tokens only.
pub async fn resolve_channels(api: &Api) {
    let creds = match api.get_json::<Creds>("/api/agents/me/nvr-credentials").await {
        Ok(Some(c)) => c,
        Ok(None) => return,
        Err(e) => {
            log::warn!("fetch nvr credentials failed: {e}");
            return;
        }
    };
    match resolve_all(&creds.xaddr, &creds.username, &creds.password).await {
        Ok(ch) => {
            log::info!("resolved nvr channels: xaddr={} channels={}", creds.xaddr, ch.len());
            let c: Vec<_> = ch.iter().map(|t| json!({"profile_token": t})).collect();
            if let Err(e) = api.post_json("/api/agents/me/channels", &json!({"xaddr": creds.xaddr, "channels": c})).await {
                log::warn!("report nvr channels failed: {e}");
            }
        }
        Err(_) => log::warn!("resolve nvr channels failed: xaddr={}", creds.xaddr),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const MATCHES: &str = r#"<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" xmlns:a="http://schemas.xmlsoap.org/ws/2004/08/addressing"><s:Body><d:ProbeMatches><d:ProbeMatch><a:EndpointReference><a:Address>urn:uuid:1</a:Address></a:EndpointReference><d:Scopes>onvif://www.onvif.org/type/video onvif://www.onvif.org/name/CP-Plus</d:Scopes><d:XAddrs>http://10.0.0.5/onvif/device_service http://[fe80::1]/x</d:XAddrs></d:ProbeMatch></d:ProbeMatches></s:Body></s:Envelope>"#;

    #[test]
    fn parsing() {
        let d = parse_probe_matches(MATCHES).unwrap();
        assert_eq!(d, vec![Device { uuid: "urn:uuid:1".into(), name: "CP-Plus".into(), xaddr: "http://10.0.0.5/onvif/device_service".into() }]);
        let p = r#"<s:Envelope xmlns:s="x" xmlns:t="y"><s:Body><t:GetProfilesResponse><t:Profiles token="p1"/><t:Profiles token="p2"/></t:GetProfilesResponse></s:Body></s:Envelope>"#;
        assert_eq!(parse_profile_tokens(p).unwrap(), vec!["p1", "p2"]);
        let u = r#"<s:Envelope xmlns:s="x" xmlns:t="y"><s:Body><t:GetStreamUriResponse><t:MediaUri><t:Uri>rtsp://10.0.0.5:554/ch1</t:Uri></t:MediaUri></t:GetStreamUriResponse></s:Body></s:Envelope>"#;
        assert_eq!(parse_stream_uri(u).unwrap(), "rtsp://10.0.0.5:554/ch1");
        assert_eq!(with_credentials("rtsp://10.0.0.5:554/ch1", "admin", "p@ss").unwrap(), "rtsp://admin:p%40ss@10.0.0.5:554/ch1");
        let f = SoapError { action: "x/GetProfiles".into(), status: 400, body: r#"<s:Envelope xmlns:s="x"><s:Body><s:Fault><s:Code><s:Value>s:Sender</s:Value></s:Code></s:Fault></s:Body></s:Envelope>"#.into() };
        assert_eq!(f.fault_code(), "s:Sender");
        assert!(!f.to_string().contains("Sender"));
    }

    #[test]
    fn password_digest_matches_reference() {
        // Digest of a known nonce/created/password (same formula as the Go agent).
        let s = ws_security("admin", "secret", b"0123456789abcdef", "2026-01-01T00:00:00.000Z");
        let mut h = Sha1::new();
        h.update(b"0123456789abcdef2026-01-01T00:00:00.000Zsecret");
        assert!(s.contains(&base64::engine::general_purpose::STANDARD.encode(h.finalize())));
        assert!(!s.contains("secret<"));
    }

    /// GetProfiles + GetStreamUri against an in-process ONVIF stub.
    #[tokio::test]
    async fn resolves_against_stub() {
        use crate::pairing::{read_request, respond};
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let xaddr = format!("http://{}/onvif/media", l.local_addr().unwrap());
        tokio::spawn(async move {
            while let Ok((mut s, _)) = l.accept().await {
                let r = read_request(&mut s).await.unwrap();
                let b = String::from_utf8_lossy(&r.body).to_string();
                assert!(b.contains("PasswordDigest") && !b.contains(">pw<"));
                if b.contains("GetProfiles") {
                    respond(&mut s, 200, "application/soap+xml", r#"<E xmlns:t="y"><t:Profiles token="ch1"/><t:Profiles token="ch2"/></E>"#).await;
                } else if b.contains(">ch2<") {
                    respond(&mut s, 500, "application/soap+xml", "<E><Fault><Code><Value>NoStream</Value></Code></Fault></E>").await;
                } else {
                    respond(&mut s, 200, "application/soap+xml", "<E><MediaUri><Uri>rtsp://cam/ch1</Uri></MediaUri></E>").await;
                }
            }
        });
        assert_eq!(resolve_stream_uri(&xaddr, "u", "pw", None).await.unwrap(), "rtsp://u:pw@cam/ch1");
        assert_eq!(resolve_all(&xaddr, "u", "pw").await.unwrap(), vec!["ch1"]);
    }
}
