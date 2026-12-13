//! Escalation broker: the one way a task agent's "verify" question reaches a
//! cloud model.
//!
//! The engine already caps verifications a day per agent
//! (`budget.verify_per_day`) and asks only in the grey zone
//! (`verify.below_confidence`). Here, per box:
//! - a **verdict cache**: the same agent, rule, camera and subjects
//!   (track ids) reuse the last answer for `VERIFY_CACHE_SECONDS`;
//! - **token buckets**: `VERIFY_PER_MINUTE` for the box, a quarter of that
//!   (at least 1) per agent, so one noisy agent cannot starve the others;
//! - **crops and a grid**: the subjects' boxes (padded) tiled into one image,
//!   plus the whole frame small, so the model sees what fired and where;
//! - the **cascade**: the vision router's provider order (Gemini, then
//!   OpenAI only when Gemini could not answer);
//! - **metering**: provider-reported tokens go to the camera's usage meter
//!   (the heartbeat's `ai_usage`), like every other vision call.
//! A "no" drops the event; "yes" keeps it; anything else (no budget, no
//! provider, an unclear answer) keeps it marked `unverified`.

use std::collections::HashMap;
use std::sync::Mutex;

use serde_json::{json, Value};

pub struct TokenBucket {
    capacity: f64,
    per_sec: f64,
    tokens: f64,
    at: f64,
}

impl TokenBucket {
    pub fn new(per_minute: f64, now: f64) -> TokenBucket {
        let cap = per_minute.max(1.0);
        TokenBucket { capacity: cap, per_sec: per_minute / 60.0, tokens: cap, at: now }
    }

    pub fn take(&mut self, now: f64) -> bool {
        self.tokens = (self.tokens + (now - self.at).max(0.0) * self.per_sec).min(self.capacity);
        self.at = now;
        if self.tokens >= 1.0 {
            self.tokens -= 1.0;
            true
        } else {
            false
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Verdict {
    pub answer: String,
    pub reason: String,
    pub provider: Option<String>,
    pub model: Option<String>,
    pub cached: bool,
}

impl Verdict {
    pub fn unverified(why: &str) -> Verdict {
        Verdict { answer: "unverified".into(), reason: why.into(), provider: None, model: None, cached: false }
    }

    pub fn rejects(&self) -> bool {
        self.answer == "no"
    }

    pub fn to_json(&self) -> Value {
        json!({"answer": self.answer, "reason": self.reason, "provider": self.provider, "model": self.model, "cached": self.cached})
    }
}

pub fn cache_key(agent: &str, rule: &str, camera: &str, tracks: &[u64]) -> String {
    let mut t = tracks.to_vec();
    t.sort_unstable();
    format!("{agent}|{rule}|{camera}|{t:?}")
}

pub struct Broker {
    per_minute: f64,
    cache_seconds: f64,
    box_bucket: Mutex<Option<TokenBucket>>,
    agent_buckets: Mutex<HashMap<String, TokenBucket>>,
    cache: Mutex<HashMap<String, (f64, Verdict)>>,
    pub stats: Mutex<BrokerStats>,
}

#[derive(Default, Clone, Debug)]
pub struct BrokerStats {
    pub asked: u64,
    pub cached: u64,
    pub throttled: u64,
    pub rejected: u64,
    pub failed: u64,
}

pub enum Gate {
    Cached(Verdict),
    Throttled,
    Ask,
}

impl Broker {
    pub fn new(per_minute: f64, cache_seconds: f64) -> Broker {
        Broker {
            per_minute,
            cache_seconds,
            box_bucket: Mutex::new(None),
            agent_buckets: Mutex::new(HashMap::new()),
            cache: Mutex::new(HashMap::new()),
            stats: Mutex::new(BrokerStats::default()),
        }
    }

    /// Cache first, then both buckets (the agent's, then the box's).
    pub fn gate(&self, key: &str, agent: &str, now: f64) -> Gate {
        {
            let mut c = self.cache.lock().unwrap();
            c.retain(|_, (t, _)| now - *t < self.cache_seconds);
            if let Some((_, v)) = c.get(key) {
                self.stats.lock().unwrap().cached += 1;
                return Gate::Cached(Verdict { cached: true, ..v.clone() });
            }
        }
        let agent_ok = {
            let mut b = self.agent_buckets.lock().unwrap();
            let per_agent = (self.per_minute / 4.0).max(1.0);
            b.entry(agent.to_string()).or_insert_with(|| TokenBucket::new(per_agent, now)).take(now)
        };
        let box_ok = agent_ok && self.box_bucket.lock().unwrap().get_or_insert_with(|| TokenBucket::new(self.per_minute, now)).take(now);
        if !box_ok {
            self.stats.lock().unwrap().throttled += 1;
            return Gate::Throttled;
        }
        self.stats.lock().unwrap().asked += 1;
        Gate::Ask
    }

    pub fn remember(&self, key: &str, v: &Verdict, now: f64) {
        if v.answer == "yes" || v.answer == "no" {
            self.cache.lock().unwrap().insert(key.to_string(), (now, v.clone()));
        }
        let mut s = self.stats.lock().unwrap();
        match v.answer.as_str() {
            "no" => s.rejected += 1,
            "yes" => {}
            _ => s.failed += 1,
        }
    }

    pub fn stats_json(&self) -> Value {
        let s = self.stats.lock().unwrap().clone();
        json!({"asked": s.asked, "cached": s.cached, "throttled": s.throttled, "rejected": s.rejected, "failed": s.failed})
    }
}

/// The question is the operator's (from the spec); the frame is the box's.
/// Everything else is fixed text, and the model must answer in JSON.
pub fn prompt(question: &str, agent: &str, rule: &str, n_crops: usize) -> String {
    let q: String = question.chars().filter(|c| !c.is_control()).take(500).collect();
    let first = if n_crops > 0 {
        "Image 1 shows the people or objects that triggered the alert, cropped. Image 2 is the whole camera view."
    } else {
        "The image is the whole camera view."
    };
    format!(
        "You are checking an automated CCTV alert before anyone is notified.\n\
         Alert: task agent \"{agent}\", rule \"{rule}\".\n{first}\n\
         Question: {q}\n\
         Answer only with JSON: {{\"answer\": \"yes\" | \"no\" | \"unsure\", \"reason\": \"at most 15 words\"}}. \
         Say \"yes\" only if the images clearly show it, \"no\" only if they clearly do not."
    )
}

/// Tolerates code fences and prose around the JSON; anything unclear is "unsure".
pub fn parse_verdict(text: &str) -> (String, String) {
    let start = text.find('{');
    let end = text.rfind('}');
    let parsed: Option<Value> = match (start, end) {
        (Some(a), Some(b)) if b > a => serde_json::from_str(&text[a..=b]).ok(),
        _ => None,
    };
    let Some(v) = parsed else { return ("unsure".into(), String::new()) };
    let answer = v.get("answer").and_then(Value::as_str).unwrap_or("").trim().to_lowercase();
    let answer = match answer.as_str() {
        "yes" | "no" => answer,
        _ => "unsure".into(),
    };
    let reason: String = v.get("reason").and_then(Value::as_str).unwrap_or("").chars().filter(|c| !c.is_control()).take(200).collect();
    (answer, reason)
}

/// Pad a box by 20% and clip it to the frame.
pub fn padded(b: [f64; 4], w: usize, h: usize) -> Option<[usize; 4]> {
    let (bw, bh) = (b[2] - b[0], b[3] - b[1]);
    nwframe::skills::clip_box([b[0] - bw * 0.2, b[1] - bh * 0.2, b[2] + bw * 0.2, b[3] + bh * 0.2], w, h)
}

/// Tile up to four crops into a 2x2 grid (`cell` px square each), BGR.
/// Returns (pixels, width, height); None with no crops.
pub fn grid(frame: &[u8], w: usize, regions: &[[usize; 4]], cell: usize) -> Option<(Vec<u8>, usize, usize)> {
    let regions = &regions[..regions.len().min(4)];
    if regions.is_empty() {
        return None;
    }
    let cols = if regions.len() == 1 { 1 } else { 2 };
    let rows = regions.len().div_ceil(cols);
    let (gw, gh) = (cols * cell, rows * cell);
    let mut out = vec![0u8; gw * gh * 3];
    for (i, r) in regions.iter().enumerate() {
        let (cw, ch) = (r[2] - r[0], r[3] - r[1]);
        // Keep the aspect ratio inside the cell.
        let s = (cell as f64 / cw as f64).min(cell as f64 / ch as f64);
        let (nw, nh) = (((cw as f64 * s) as usize).max(1), ((ch as f64 * s) as usize).max(1));
        let px = nwframe::detect::resize_region(frame, w, r[0], r[1], cw, ch, nw, nh);
        let (ox, oy) = ((i % cols) * cell + (cell - nw) / 2, (i / cols) * cell + (cell - nh) / 2);
        for y in 0..nh {
            let dst = ((oy + y) * gw + ox) * 3;
            out[dst..dst + nw * 3].copy_from_slice(&px[y * nw * 3..(y + 1) * nw * 3]);
        }
    }
    Some((out, gw, gh))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn buckets_refill_and_cap() {
        let mut b = TokenBucket::new(2.0, 0.0);
        assert!(b.take(0.0) && b.take(0.0));
        assert!(!b.take(0.0));
        assert!(!b.take(10.0));
        assert!(b.take(30.0));
    }

    #[test]
    fn gate_caches_and_throttles_per_agent() {
        let br = Broker::new(4.0, 60.0);
        let k = cache_key("a", "r", "c", &[2, 1]);
        assert_eq!(k, cache_key("a", "r", "c", &[1, 2]));
        assert!(matches!(br.gate(&k, "a", 0.0), Gate::Ask));
        // Per-agent bucket is 1/min: the next ask is throttled.
        assert!(matches!(br.gate("other", "a", 0.0), Gate::Throttled));
        // Another agent still gets through.
        assert!(matches!(br.gate("x", "b", 0.0), Gate::Ask));
        let v = Verdict { answer: "no".into(), reason: "empty".into(), provider: Some("gemini".into()), model: None, cached: false };
        br.remember(&k, &v, 1.0);
        match br.gate(&k, "a", 2.0) {
            Gate::Cached(c) => assert!(c.cached && c.rejects()),
            _ => panic!("expected cache hit"),
        }
        assert!(matches!(br.gate(&k, "a", 100.0), Gate::Throttled | Gate::Ask));
        let s = br.stats_json();
        assert_eq!(s["rejected"], 1);
        assert_eq!(s["cached"], 1);
    }

    #[test]
    fn verdict_parsing_is_strict() {
        assert_eq!(parse_verdict("```json\n{\"answer\": \"YES\", \"reason\": \"a forklift\"}\n```"), ("yes".into(), "a forklift".into()));
        assert_eq!(parse_verdict("{\"answer\": \"maybe\"}").0, "unsure");
        assert_eq!(parse_verdict("no json here").0, "unsure");
        let p = prompt("Is anyone\u{7} without a helmet?", "ppe", "helmet", 1);
        assert!(p.contains("Is anyone without a helmet?") && p.contains("Image 1"));
    }

    #[test]
    fn grid_tiles_crops() {
        let (w, h) = (40, 20);
        let f = vec![200u8; w * h * 3];
        assert!(grid(&f, w, &[], 16).is_none());
        let (g, gw, gh) = grid(&f, w, &[[0, 0, 10, 20], [10, 0, 40, 10], [0, 0, 5, 5]], 16).unwrap();
        assert_eq!((gw, gh), (32, 32));
        assert_eq!(g.len(), 32 * 32 * 3);
        assert_eq!(padded([10.0, 10.0, 20.0, 20.0], 40, 20), Some([8, 8, 22, 20]));
    }
}
