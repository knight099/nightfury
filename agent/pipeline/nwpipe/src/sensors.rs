//! Sensors for task agents (`SENSORS`, a JSON list). A sensor is read only
//! while a placed agent names it in its sources; each reading becomes one
//! Sensor observation (`{key: number}`) for the agents, whose events are
//! packaged by a camera of the agent. Readings stay on the box.
//!
//! Kinds:
//! - `mqtt`:   `{"id","kind":"mqtt","url":"mqtt://host:1883","topic":"zigbee2mqtt/door","keys":{"contact":"/contact"},"username","password"}`
//!   (`keys` maps a value name to a JSON pointer into the message; no `keys` = a number payload as `value`, or every top-level number/bool)
//! - `modbus`: `{"id","kind":"modbus","host":"10.0.0.5:502","unit":1,"interval_s":1,"registers":[{"key":"temp","address":100,"type":"i16|u16|i32|u32|f32","scale":0.1,"input":false}]}`
//! - `http`:   `{"id","kind":"http","url":"http://10.0.0.9/status","interval_s":5,"keys":{"power":"/meters/0/power"}}`
//! - `serial`: `{"id","kind":"serial","port":"/dev/ttyUSB0","baud":9600}` (each line `key=value[,key=value]` or a JSON object)
//!
//! Booleans and on/off/open/closed/true/false strings read as 1 / 0.

use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Duration;

use serde::Deserialize;
use serde_json::Value;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::task::JoinHandle;

pub type OnReading = Arc<dyn Fn(&str, BTreeMap<String, f64>) + Send + Sync>;

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct Register {
    pub key: String,
    pub address: u16,
    #[serde(default = "default_type", rename = "type")]
    pub kind: String,
    #[serde(default = "one")]
    pub scale: f64,
    /// Input register (function 0x04) instead of holding (0x03).
    #[serde(default)]
    pub input: bool,
}

fn default_type() -> String {
    "u16".into()
}
fn one() -> f64 {
    1.0
}
fn interval() -> f64 {
    1.0
}
fn baud() -> u32 {
    9600
}
fn unit() -> u8 {
    1
}

#[derive(Debug, Clone, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Kind {
    Mqtt {
        url: String,
        topic: String,
        #[serde(default)]
        keys: BTreeMap<String, String>,
        #[serde(default)]
        username: Option<String>,
        #[serde(default)]
        password: Option<String>,
    },
    Modbus {
        host: String,
        #[serde(default = "unit")]
        unit: u8,
        #[serde(default = "interval")]
        interval_s: f64,
        registers: Vec<Register>,
    },
    Http {
        url: String,
        #[serde(default = "interval")]
        interval_s: f64,
        #[serde(default)]
        keys: BTreeMap<String, String>,
    },
    Serial {
        port: String,
        #[serde(default = "baud")]
        baud: u32,
    },
}

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct SensorConfig {
    pub id: String,
    #[serde(flatten)]
    pub kind: Kind,
}

pub fn parse(v: &str) -> Vec<SensorConfig> {
    if v.trim().is_empty() {
        return Vec::new();
    }
    let text = if v.trim_start().starts_with('[') { v.to_string() } else { std::fs::read_to_string(v).unwrap_or_default() };
    let raw: Vec<Value> = serde_json::from_str(&text).unwrap_or_else(|e| {
        log::warn!("SENSORS ignored: {e}");
        Vec::new()
    });
    raw.into_iter()
        .filter_map(|r| match serde_json::from_value::<SensorConfig>(r) {
            Ok(c) => Some(c),
            Err(e) => {
                log::warn!("sensor ignored: {e}");
                None
            }
        })
        .collect()
}

pub fn as_number(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::String(s) => match s.trim().to_ascii_lowercase().as_str() {
            "on" | "open" | "true" | "yes" | "active" | "detected" => Some(1.0),
            "off" | "closed" | "close" | "false" | "no" | "inactive" | "clear" => Some(0.0),
            t => t.parse().ok(),
        },
        _ => None,
    }
}

/// Values from one JSON document: by pointer when `keys` is set, else every
/// top-level number/bool, else the document itself as `value`.
pub fn extract(doc: &Value, keys: &BTreeMap<String, String>) -> BTreeMap<String, f64> {
    let mut out = BTreeMap::new();
    if !keys.is_empty() {
        for (k, ptr) in keys {
            if let Some(n) = doc.pointer(ptr).and_then(as_number) {
                out.insert(k.clone(), n);
            }
        }
        return out;
    }
    if let Value::Object(m) = doc {
        for (k, v) in m {
            if let Some(n) = as_number(v) {
                out.insert(k.clone(), n);
            }
        }
    } else if let Some(n) = as_number(doc) {
        out.insert("value".into(), n);
    }
    out
}

/// A raw payload (MQTT message, serial line): JSON, `k=v,k=v`, or one number.
pub fn parse_payload(text: &str, keys: &BTreeMap<String, String>) -> BTreeMap<String, f64> {
    let t = text.trim();
    if let Ok(doc) = serde_json::from_str::<Value>(t) {
        return extract(&doc, keys);
    }
    let mut out = BTreeMap::new();
    if t.contains('=') {
        for part in t.split([',', ';', ' ']) {
            if let Some((k, v)) = part.split_once('=') {
                if let Some(n) = as_number(&Value::String(v.into())) {
                    out.insert(k.trim().to_string(), n);
                }
            }
        }
    } else if let Some(n) = as_number(&Value::String(t.into())) {
        out.insert("value".into(), n);
    }
    out
}

// ---------- Modbus TCP (hand-written MBAP, read holding/input registers) ----------

pub fn modbus_request(tid: u16, unit: u8, function: u8, address: u16, count: u16) -> [u8; 12] {
    let mut b = [0u8; 12];
    b[0..2].copy_from_slice(&tid.to_be_bytes());
    // protocol id 0
    b[4..6].copy_from_slice(&6u16.to_be_bytes());
    b[6] = unit;
    b[7] = function;
    b[8..10].copy_from_slice(&address.to_be_bytes());
    b[10..12].copy_from_slice(&count.to_be_bytes());
    b
}

pub fn words(kind: &str) -> u16 {
    if matches!(kind, "u32" | "i32" | "f32") {
        2
    } else {
        1
    }
}

pub fn decode(kind: &str, regs: &[u16]) -> Option<f64> {
    Some(match kind {
        "u16" => *regs.first()? as f64,
        "i16" => *regs.first()? as i16 as f64,
        "u32" => (((*regs.first()? as u32) << 16) | *regs.get(1)? as u32) as f64,
        "i32" => ((((*regs.first()? as u32) << 16) | *regs.get(1)? as u32) as i32) as f64,
        "f32" => f32::from_bits(((*regs.first()? as u32) << 16) | *regs.get(1)? as u32) as f64,
        _ => return None,
    })
}

pub async fn modbus_read(stream: &mut tokio::net::TcpStream, tid: u16, unit: u8, input: bool, address: u16, count: u16) -> Result<Vec<u16>, String> {
    let f = if input { 0x04 } else { 0x03 };
    stream.write_all(&modbus_request(tid, unit, f, address, count)).await.map_err(|e| e.to_string())?;
    let mut head = [0u8; 7];
    stream.read_exact(&mut head).await.map_err(|e| e.to_string())?;
    let len = u16::from_be_bytes([head[4], head[5]]) as usize;
    if !(2..=260).contains(&len) {
        return Err(format!("bad length {len}"));
    }
    let mut body = vec![0u8; len - 1];
    stream.read_exact(&mut body).await.map_err(|e| e.to_string())?;
    if u16::from_be_bytes([head[0], head[1]]) != tid {
        return Err("transaction id mismatch".into());
    }
    if body[0] & 0x80 != 0 {
        return Err(format!("exception code {}", body.get(1).copied().unwrap_or(0)));
    }
    let n = *body.get(1).ok_or("short reply")? as usize;
    let data = body.get(2..2 + n).ok_or("short reply")?;
    Ok(data.chunks(2).map(|c| u16::from_be_bytes([c[0], *c.get(1).unwrap_or(&0)])).collect())
}

async fn run_modbus(id: String, host: String, unit: u8, interval_s: f64, regs: Vec<Register>, on: OnReading) {
    let mut tid = 0u16;
    let mut backoff = 1u64;
    loop {
        let Ok(Ok(mut s)) = tokio::time::timeout(Duration::from_secs(5), tokio::net::TcpStream::connect(&host)).await else {
            log::warn!("sensor {id}: Modbus connect failed (retry in {backoff}s)");
            tokio::time::sleep(Duration::from_secs(backoff)).await;
            backoff = (backoff * 2).min(60);
            continue;
        };
        backoff = 1;
        'poll: loop {
            let mut values = BTreeMap::new();
            for r in &regs {
                tid = tid.wrapping_add(1);
                match tokio::time::timeout(Duration::from_secs(3), modbus_read(&mut s, tid, unit, r.input, r.address, words(&r.kind))).await {
                    Ok(Ok(w)) => {
                        if let Some(v) = decode(&r.kind, &w) {
                            values.insert(r.key.clone(), v * r.scale);
                        }
                    }
                    Ok(Err(e)) if e.starts_with("exception") => log::warn!("sensor {id}: register {}: {e}", r.address),
                    _ => {
                        log::warn!("sensor {id}: Modbus read failed, reconnecting");
                        break 'poll;
                    }
                }
            }
            if !values.is_empty() {
                on(&id, values);
            }
            tokio::time::sleep(Duration::from_secs_f64(interval_s.max(0.1))).await;
        }
    }
}

// ---------- HTTP poll ----------

async fn run_http(id: String, url: String, interval_s: f64, keys: BTreeMap<String, String>, on: OnReading) {
    let client = reqwest::Client::builder().timeout(Duration::from_secs(5)).build().expect("http client");
    loop {
        match client.get(&url).send().await {
            Ok(r) => match r.text().await {
                Ok(t) => {
                    let v = parse_payload(&t, &keys);
                    if !v.is_empty() {
                        on(&id, v);
                    }
                }
                Err(_) => log::warn!("sensor {id}: unreadable reply"),
            },
            Err(_) => log::warn!("sensor {id}: HTTP poll failed"),
        }
        tokio::time::sleep(Duration::from_secs_f64(interval_s.max(0.2))).await;
    }
}

// ---------- MQTT 3.1.1 (QoS 0 subscribe, hand-written) ----------

fn mqtt_str(out: &mut Vec<u8>, s: &str) {
    out.extend((s.len() as u16).to_be_bytes());
    out.extend(s.as_bytes());
}

fn mqtt_len(mut n: usize) -> Vec<u8> {
    let mut v = Vec::new();
    loop {
        let mut b = (n % 128) as u8;
        n /= 128;
        if n > 0 {
            b |= 0x80;
        }
        v.push(b);
        if n == 0 {
            return v;
        }
    }
}

pub fn mqtt_connect(client_id: &str, user: Option<&str>, pass: Option<&str>, keepalive: u16) -> Vec<u8> {
    let mut body = Vec::new();
    mqtt_str(&mut body, "MQTT");
    body.push(4);
    let mut flags = 0x02u8;
    if user.is_some() {
        flags |= 0x80;
    }
    if pass.is_some() {
        flags |= 0x40;
    }
    body.push(flags);
    body.extend(keepalive.to_be_bytes());
    mqtt_str(&mut body, client_id);
    if let Some(u) = user {
        mqtt_str(&mut body, u);
    }
    if let Some(p) = pass {
        mqtt_str(&mut body, p);
    }
    let mut out = vec![0x10];
    out.extend(mqtt_len(body.len()));
    out.extend(body);
    out
}

pub fn mqtt_subscribe(pid: u16, topic: &str) -> Vec<u8> {
    let mut body = pid.to_be_bytes().to_vec();
    mqtt_str(&mut body, topic);
    body.push(0);
    let mut out = vec![0x82];
    out.extend(mqtt_len(body.len()));
    out.extend(body);
    out
}

async fn read_packet<R: AsyncReadExt + Unpin>(r: &mut R) -> std::io::Result<(u8, Vec<u8>)> {
    let mut h = [0u8; 1];
    r.read_exact(&mut h).await?;
    let (mut len, mut mult) = (0usize, 1usize);
    for _ in 0..4 {
        let mut b = [0u8; 1];
        r.read_exact(&mut b).await?;
        len += (b[0] & 0x7f) as usize * mult;
        mult *= 128;
        if b[0] & 0x80 == 0 {
            break;
        }
    }
    if len > 1 << 20 {
        return Err(std::io::Error::other("packet too large"));
    }
    let mut body = vec![0u8; len];
    r.read_exact(&mut body).await?;
    Ok((h[0], body))
}

/// A PUBLISH packet's (topic, payload).
pub fn mqtt_publish(flags: u8, body: &[u8]) -> Option<(String, Vec<u8>)> {
    let tl = u16::from_be_bytes([*body.first()?, *body.get(1)?]) as usize;
    let topic = String::from_utf8(body.get(2..2 + tl)?.to_vec()).ok()?;
    let mut at = 2 + tl;
    if (flags >> 1) & 3 > 0 {
        at += 2; // packet id
    }
    Some((topic, body.get(at..)?.to_vec()))
}

pub fn topic_matches(filter: &str, topic: &str) -> bool {
    let f: Vec<&str> = filter.split('/').collect();
    let t: Vec<&str> = topic.split('/').collect();
    for (i, p) in f.iter().enumerate() {
        match *p {
            "#" => return true,
            "+" => {
                if i >= t.len() {
                    return false;
                }
            }
            x => {
                if t.get(i) != Some(&x) {
                    return false;
                }
            }
        }
    }
    f.len() == t.len()
}

async fn run_mqtt(id: String, url: String, topic: String, keys: BTreeMap<String, String>, user: Option<String>, pass: Option<String>, on: OnReading) {
    let host = url.trim_start_matches("mqtt://").trim_start_matches("tcp://").trim_end_matches('/').to_string();
    let host = if host.contains(':') { host } else { format!("{host}:1883") };
    let mut backoff = 1u64;
    loop {
        let res: std::io::Result<()> = async {
            let s = tokio::time::timeout(Duration::from_secs(5), tokio::net::TcpStream::connect(&host)).await.map_err(std::io::Error::other)??;
            let (mut rd, mut wr) = s.into_split();
            let cid = format!("nwpipe-{}", &uuid::Uuid::new_v4().simple().to_string()[..12]);
            wr.write_all(&mqtt_connect(&cid, user.as_deref(), pass.as_deref(), 60)).await?;
            let (t, b) = read_packet(&mut rd).await?;
            if t >> 4 != 2 || b.get(1).copied().unwrap_or(1) != 0 {
                return Err(std::io::Error::other(format!("CONNACK refused ({})", b.get(1).copied().unwrap_or(255))));
            }
            wr.write_all(&mqtt_subscribe(1, &topic)).await?;
            backoff = 1;
            log::info!("sensor {id}: MQTT subscribed");
            let mut ping = tokio::time::interval(Duration::from_secs(30));
            ping.tick().await;
            loop {
                tokio::select! {
                    p = read_packet(&mut rd) => {
                        let (t, b) = p?;
                        if t >> 4 == 3 {
                            if let Some((tp, payload)) = mqtt_publish(t & 0x0f, &b) {
                                if topic_matches(&topic, &tp) {
                                    let v = parse_payload(&String::from_utf8_lossy(&payload), &keys);
                                    if !v.is_empty() {
                                        on(&id, v);
                                    }
                                }
                                if (t >> 1) & 3 == 1 && b.len() >= 2 {
                                    // QoS 1 from a broker that upgraded: PUBACK.
                                    let tl = u16::from_be_bytes([b[0], b[1]]) as usize;
                                    if let Some(pid) = b.get(2 + tl..4 + tl) {
                                        wr.write_all(&[0x40, 2, pid[0], pid[1]]).await?;
                                    }
                                }
                            }
                        }
                    }
                    _ = ping.tick() => wr.write_all(&[0xc0, 0]).await?,
                }
            }
        }
        .await;
        if let Err(e) = res {
            log::warn!("sensor {id}: MQTT {e} (retry in {backoff}s)");
        }
        tokio::time::sleep(Duration::from_secs(backoff)).await;
        backoff = (backoff * 2).min(60);
    }
}

// ---------- Serial (termios, Linux/macOS) ----------

#[cfg(unix)]
fn open_serial(port: &str, baud: u32) -> std::io::Result<std::fs::File> {
    use std::os::unix::io::AsRawFd;
    let f = std::fs::OpenOptions::new().read(true).write(true).custom_flags_noctty().open(port)?;
    let fd = f.as_raw_fd();
    let speed = match baud {
        1200 => libc::B1200,
        2400 => libc::B2400,
        4800 => libc::B4800,
        19200 => libc::B19200,
        38400 => libc::B38400,
        57600 => libc::B57600,
        115200 => libc::B115200,
        _ => libc::B9600,
    };
    unsafe {
        let mut t: libc::termios = std::mem::zeroed();
        if libc::tcgetattr(fd, &mut t) == 0 {
            libc::cfmakeraw(&mut t);
            libc::cfsetispeed(&mut t, speed);
            libc::cfsetospeed(&mut t, speed);
            t.c_cflag |= libc::CLOCAL | libc::CREAD;
            t.c_cc[libc::VMIN] = 1;
            t.c_cc[libc::VTIME] = 0;
            libc::tcsetattr(fd, libc::TCSANOW, &t);
        }
    }
    Ok(f)
}

#[cfg(unix)]
trait NoCtty {
    fn custom_flags_noctty(&mut self) -> &mut Self;
}
#[cfg(unix)]
impl NoCtty for std::fs::OpenOptions {
    fn custom_flags_noctty(&mut self) -> &mut Self {
        use std::os::unix::fs::OpenOptionsExt;
        self.custom_flags(libc::O_NOCTTY)
    }
}

fn run_serial(id: String, port: String, baud: u32, on: OnReading, stop: Arc<std::sync::atomic::AtomicBool>) {
    use std::io::BufRead;
    let mut backoff = 1u64;
    while !stop.load(std::sync::atomic::Ordering::SeqCst) {
        #[cfg(unix)]
        let f = open_serial(&port, baud);
        #[cfg(not(unix))]
        let f = std::fs::File::open(&port);
        match f {
            Ok(f) => {
                backoff = 1;
                for line in std::io::BufReader::new(f).lines() {
                    if stop.load(std::sync::atomic::Ordering::SeqCst) {
                        return;
                    }
                    let Ok(line) = line else { break };
                    let v = parse_payload(&line, &BTreeMap::new());
                    if !v.is_empty() {
                        on(&id, v);
                    }
                }
            }
            Err(e) => log::warn!("sensor {id}: serial {e}"),
        }
        std::thread::sleep(Duration::from_secs(backoff));
        backoff = (backoff * 2).min(60);
    }
}

// ---------- Manager ----------

enum Handle {
    Task(JoinHandle<()>),
    Thread(Arc<std::sync::atomic::AtomicBool>),
}

impl Handle {
    fn stop(self) {
        match self {
            Handle::Task(t) => t.abort(),
            Handle::Thread(s) => s.store(true, std::sync::atomic::Ordering::SeqCst),
        }
    }
}

fn start(c: &SensorConfig, on: OnReading) -> Handle {
    let id = c.id.clone();
    match c.kind.clone() {
        Kind::Mqtt { url, topic, keys, username, password } => Handle::Task(tokio::spawn(run_mqtt(id, url, topic, keys, username, password, on))),
        Kind::Modbus { host, unit, interval_s, registers } => Handle::Task(tokio::spawn(run_modbus(id, host, unit, interval_s, registers, on))),
        Kind::Http { url, interval_s, keys } => Handle::Task(tokio::spawn(run_http(id, url, interval_s, keys, on))),
        Kind::Serial { port, baud } => {
            let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
            let s2 = stop.clone();
            std::thread::Builder::new().name(format!("sensor-{id}")).spawn(move || run_serial(id, port, baud, on, s2)).expect("serial thread");
            Handle::Thread(stop)
        }
    }
}

/// Sensors read while an agent wants them.
#[derive(Default)]
pub struct Sensors {
    pub configs: Vec<SensorConfig>,
    running: std::sync::Mutex<BTreeMap<String, Handle>>,
}

impl Sensors {
    pub fn new(configs: Vec<SensorConfig>) -> Sensors {
        Sensors { configs, running: Default::default() }
    }

    pub fn sync(&self, wanted: &std::collections::BTreeSet<String>, on: OnReading) {
        let mut run = self.running.lock().unwrap();
        let stale: Vec<String> = run.keys().filter(|k| !wanted.contains(*k)).cloned().collect();
        for k in stale {
            if let Some(h) = run.remove(&k) {
                h.stop();
                log::info!("sensor {k} stopped");
            }
        }
        for c in &self.configs {
            if wanted.contains(&c.id) && !run.contains_key(&c.id) {
                log::info!("sensor {} started", c.id);
                run.insert(c.id.clone(), start(c, on.clone()));
            }
        }
    }

    pub fn ids(&self) -> Vec<String> {
        self.running.lock().unwrap().keys().cloned().collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    #[test]
    fn parsing() {
        let c = parse(
            r#"[{"id":"plc","kind":"modbus","host":"h:502","registers":[{"key":"t","address":1,"type":"i16","scale":0.1}]},
                {"id":"door","kind":"mqtt","url":"mqtt://b","topic":"z/door","keys":{"open":"/contact"}},
                {"id":"bad","kind":"nope"}]"#,
        );
        assert_eq!(c.len(), 2);
        assert!(matches!(&c[0].kind, Kind::Modbus { unit: 1, registers, .. } if registers[0].scale == 0.1));
        let p = parse_payload(r#"{"contact": false, "battery": 87, "name": "x"}"#, &BTreeMap::new());
        assert_eq!(p, BTreeMap::from([("battery".into(), 87.0), ("contact".into(), 0.0)]));
        let k = BTreeMap::from([("open".to_string(), "/contact".to_string())]);
        assert_eq!(parse_payload(r#"{"contact": "open"}"#, &k)["open"], 1.0);
        assert_eq!(parse_payload("temp=21.5,door=closed", &BTreeMap::new()), BTreeMap::from([("door".into(), 0.0), ("temp".into(), 21.5)]));
        assert_eq!(parse_payload("42", &BTreeMap::new())["value"], 42.0);
        assert_eq!(decode("i16", &[0xffff]), Some(-1.0));
        assert_eq!(decode("u32", &[1, 2]), Some(65538.0));
        assert_eq!(decode("f32", &[0x41a8, 0]), Some(21.0));
        assert!(topic_matches("a/+/c", "a/b/c") && topic_matches("a/#", "a/b/c") && !topic_matches("a/b", "a/b/c"));
    }

    /// Modbus TCP against an in-process slave holding registers 100.. = [215, 0xffff, 0x41a8, 0].
    #[tokio::test]
    async fn modbus_against_local_server() {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move {
            let (mut s, _) = l.accept().await.unwrap();
            let regs: [u16; 4] = [215, 0xffff, 0x41a8, 0];
            let mut req = [0u8; 12];
            while s.read_exact(&mut req).await.is_ok() {
                let addr = u16::from_be_bytes([req[8], req[9]]) as usize - 100;
                let n = u16::from_be_bytes([req[10], req[11]]) as usize;
                let mut data = Vec::new();
                for r in &regs[addr..addr + n] {
                    data.extend(r.to_be_bytes());
                }
                let mut rep = vec![req[0], req[1], 0, 0];
                rep.extend(((3 + data.len()) as u16).to_be_bytes());
                rep.extend([req[6], req[7], data.len() as u8]);
                rep.extend(data);
                s.write_all(&rep).await.unwrap();
            }
        });
        let got: Arc<Mutex<Vec<BTreeMap<String, f64>>>> = Arc::default();
        let g2 = got.clone();
        let regs = vec![
            Register { key: "temp".into(), address: 100, kind: "u16".into(), scale: 0.1, input: false },
            Register { key: "delta".into(), address: 101, kind: "i16".into(), scale: 1.0, input: false },
            Register { key: "flow".into(), address: 102, kind: "f32".into(), scale: 1.0, input: false },
        ];
        let t = tokio::spawn(run_modbus("plc".into(), addr.to_string(), 1, 0.05, regs, Arc::new(move |_, v| g2.lock().unwrap().push(v))));
        for _ in 0..100 {
            if !got.lock().unwrap().is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        t.abort();
        let v = got.lock().unwrap()[0].clone();
        assert!((v["temp"] - 21.5).abs() < 1e-9);
        assert_eq!(v["delta"], -1.0);
        assert_eq!(v["flow"], 21.0);
    }

    /// MQTT against an in-process broker that accepts, acks the subscribe and publishes once.
    #[tokio::test]
    async fn mqtt_against_local_broker() {
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move {
            let (mut s, _) = l.accept().await.unwrap();
            let (t, _) = read_packet(&mut s).await.unwrap();
            assert_eq!(t, 0x10);
            s.write_all(&[0x20, 2, 0, 0]).await.unwrap();
            let (t, b) = read_packet(&mut s).await.unwrap();
            assert_eq!(t, 0x82);
            s.write_all(&[0x90, 3, b[0], b[1], 0]).await.unwrap();
            let mut body = Vec::new();
            mqtt_str(&mut body, "z/door");
            body.extend(br#"{"contact": false}"#);
            let mut p = vec![0x30];
            p.extend(mqtt_len(body.len()));
            p.extend(body);
            s.write_all(&p).await.unwrap();
            tokio::time::sleep(Duration::from_secs(5)).await;
        });
        let got: Arc<Mutex<Vec<BTreeMap<String, f64>>>> = Arc::default();
        let g2 = got.clone();
        let keys = BTreeMap::from([("open".to_string(), "/contact".to_string())]);
        let t = tokio::spawn(run_mqtt("door".into(), format!("mqtt://{addr}"), "z/+".into(), keys, None, None, Arc::new(move |_, v| g2.lock().unwrap().push(v))));
        for _ in 0..100 {
            if !got.lock().unwrap().is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        t.abort();
        assert_eq!(got.lock().unwrap()[0]["open"], 0.0);
    }
}
