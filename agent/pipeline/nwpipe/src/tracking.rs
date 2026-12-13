//! Per-camera state over sampled frames: pose tracks + step sequences,
//! person down, occupancy / crowd, footfall (`person_tracker.py`,
//! `sequence_engine.py`, `person_down.py`, `occupancy.py`, `footfall.py`).

use std::collections::{BTreeMap, HashMap};

use nwframe::track::{self, Anchor, Box4, ByteTrack, LineZone, Smoother};
use serde_json::{json, Value};

use crate::detection::Pose;
use crate::models::{BoundingBox, CameraConfig, DetectedEvent, Zone};

/// ByteTrack + 3-frame smoother. `update` returns `(box, id)` of tracked boxes.
pub struct Tracker {
    bt: ByteTrack,
    smoother: Smoother,
}

impl Tracker {
    pub fn new(matching: f64, lost_buffer: u32, frame_rate: u32) -> Tracker {
        Tracker { bt: ByteTrack::new(0.25, lost_buffer, matching, frame_rate, 1), smoother: Smoother::new(3) }
    }

    pub fn update(&mut self, boxes: &[Box4]) -> Vec<(Box4, i64)> {
        let conf = vec![1.0; boxes.len()];
        let ids = self.bt.update(boxes, &conf);
        if boxes.is_empty() {
            // Advance the tracker only; the smoother stays as it was.
            return Vec::new();
        }
        let tracked: Vec<(Box4, f64, i64)> = boxes.iter().zip(&ids).filter(|(_, &id)| id != -1).map(|(b, &id)| (*b, 1.0, id)).collect();
        self.smoother.update(&tracked).into_iter().map(|(b, _, id)| (b, id)).collect()
    }
}

// ---------------------------------------------------------------- step sequences

#[derive(Default, Clone, Debug)]
pub struct SequenceState {
    pub current: usize,
    pub entered_at: Option<f64>,
    pub completed: bool,
}

#[derive(Debug, PartialEq)]
pub enum SequenceEvent {
    Skipped { step: String, zone: String },
    Timeout { step: String, max_seconds: f64 },
    Completed { names: Vec<String> },
}

fn sget<'a>(s: &'a Value, k: &str) -> Option<&'a str> {
    s.get(k).and_then(|v| v.as_str())
}

pub fn advance(st: &mut SequenceState, steps: &[Value], zone: Option<&str>, pose: &str, now: f64) -> Option<SequenceEvent> {
    if st.completed || steps.is_empty() {
        return None;
    }
    let entered = *st.entered_at.get_or_insert(now);
    let cur = &steps[st.current];
    let step_zone = sget(cur, "zone");
    let step_pose = sget(cur, "pose");
    if zone == step_zone && step_pose.is_none_or(|p| p == pose) {
        st.current += 1;
        st.entered_at = Some(now);
        if st.current >= steps.len() {
            st.completed = true;
            return Some(SequenceEvent::Completed { names: steps.iter().map(|s| sget(s, "name").unwrap_or("").to_string()).collect() });
        }
        return None;
    }
    let name = sget(cur, "name").unwrap_or("").to_string();
    if let Some(z) = zone {
        let later = steps[st.current + 1..].iter().any(|s| sget(s, "zone") != step_zone && sget(s, "zone") == Some(z));
        if later {
            st.completed = true;
            return Some(SequenceEvent::Skipped { step: name, zone: z.to_string() });
        }
    }
    if let Some(max) = cur.get("max_seconds").and_then(|v| v.as_f64()) {
        if now - entered > max {
            st.completed = true;
            return Some(SequenceEvent::Timeout { step: name, max_seconds: max });
        }
    }
    None
}

/// Python's `f"{x}"` for a float that came from JSON.
fn py_num(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e16 { format!("{v:.1}") } else { format!("{v}") }
}

pub fn sequence_event(e: SequenceEvent, bbox: &BoundingBox, raw_max: Option<&Value>) -> DetectedEvent {
    let (t, sev, desc, zone) = match e {
        SequenceEvent::Skipped { step, zone } => ("step_skipped", "medium", format!("Skipped step '{step}' — reached '{zone}' early"), Some(zone)),
        SequenceEvent::Timeout { step, max_seconds } => {
            let shown = match raw_max {
                Some(v) if v.is_i64() || v.is_u64() => v.to_string(),
                _ => py_num(max_seconds),
            };
            ("step_timeout", "medium", format!("Stalled at step '{step}' for over {shown}s"), None)
        }
        SequenceEvent::Completed { names } => ("sequence_completed", "low", format!("Completed sequence: {}", names.join(" → ")), None),
    };
    DetectedEvent {
        event_type: t.into(),
        confidence: 1.0,
        severity: sev.into(),
        description: desc,
        bounding_boxes: vec![bbox.clone()],
        zone,
        ai_model: Some("yolo26n-pose".into()),
    }
}

/// Pose tracking for step sequences and person down.
pub struct PersonTracker {
    tracker: Tracker,
    ttl: f64,
    states: HashMap<i64, (SequenceState, f64)>,
}

pub struct Track {
    pub id: i64,
    pub pose: Pose,
}

impl PersonTracker {
    pub fn new(iou: f64, ttl: f64) -> PersonTracker {
        let fr = 5;
        PersonTracker { tracker: Tracker::new(iou, (ttl * fr as f64).round() as u32, fr), ttl, states: HashMap::new() }
    }

    pub fn reset_sequences(&mut self) {
        self.states.clear();
    }

    pub fn update(&mut self, poses: &[Pose], now: f64) -> Vec<Track> {
        let boxes: Vec<Box4> = poses.iter().map(|p| p.bbox.xyxy()).collect();
        let mut out = Vec::new();
        for (b, id) in self.tracker.update(&boxes) {
            self.states.entry(id).or_insert_with(|| (SequenceState::default(), now)).1 = now;
            // ByteTrack reorders: match back to the nearest source pose.
            let pose = poses
                .iter()
                .min_by(|p, q| {
                    let d = |x: &Pose| { let a = x.bbox.xyxy(); (a[0] - b[0]).abs() + (a[1] - b[1]).abs() + (a[2] - b[2]).abs() + (a[3] - b[3]).abs() };
                    d(p).total_cmp(&d(q))
                })
                .cloned();
            if let Some(pose) = pose {
                out.push(Track { id, pose });
            }
        }
        let ttl = self.ttl;
        self.states.retain(|_, (_, seen)| now - *seen <= ttl);
        out
    }

    pub fn sequence(&mut self, id: i64) -> &mut SequenceState {
        &mut self.states.entry(id).or_insert_with(|| (SequenceState::default(), 0.0)).0
    }
}

// ---------------------------------------------------------------- person down

#[derive(Default)]
struct DownState {
    since: Option<f64>,
    samples: u32,
    alerted: bool,
    last_seen: f64,
}

pub struct PersonDown {
    hold: f64,
    min_samples: u32,
    ttl: f64,
    states: HashMap<i64, DownState>,
}

impl PersonDown {
    pub fn new(hold: f64, min_samples: u32) -> PersonDown {
        PersonDown { hold, min_samples, ttl: 30.0, states: HashMap::new() }
    }

    pub fn update(&mut self, tracks: &[Track], now: f64) -> Vec<DetectedEvent> {
        let mut events = Vec::new();
        for t in tracks {
            let st = self.states.entry(t.id).or_default();
            st.last_seen = now;
            if !t.pose.lying {
                *st = DownState { last_seen: now, ..Default::default() };
                continue;
            }
            let since = *st.since.get_or_insert(now);
            st.samples += 1;
            let held = now - since;
            if !st.alerted && held >= self.hold && st.samples >= self.min_samples {
                st.alerted = true;
                let b = &t.pose.bbox;
                events.push(DetectedEvent {
                    event_type: "person_down".into(),
                    confidence: 0.6,
                    severity: "high".into(),
                    description: format!("Possible person down: lying still for {}s (pose estimate, not verified)", held as i64),
                    bounding_boxes: vec![BoundingBox { label: "person_down".into(), ..b.clone() }],
                    zone: None,
                    ai_model: Some("yolo26n-pose".into()),
                });
            }
        }
        let ttl = self.ttl;
        self.states.retain(|_, s| now - s.last_seen <= ttl);
        events
    }
}

// ---------------------------------------------------------------- occupancy

pub const FRAME: &str = "_frame";
const CROWD_CONSECUTIVE: u32 = 2;
const CROWD_COOLDOWN: f64 = 300.0;

#[derive(Default)]
struct Bucket {
    peak: usize,
    total: usize,
    samples: usize,
}

pub struct Occupancy {
    alerts: bool,
    buckets: BTreeMap<String, Bucket>,
    order: Vec<String>,
    crowd: HashMap<String, (u32, f64)>,
}

impl Occupancy {
    pub fn for_camera(c: &CameraConfig) -> Option<Occupancy> {
        if !(c.enabled("occupancy_count") || c.enabled("crowd_spike")) {
            return None;
        }
        Some(Occupancy { alerts: c.enabled("crowd_spike"), buckets: BTreeMap::new(), order: Vec::new(), crowd: HashMap::new() })
    }

    fn add(&mut self, name: &str, n: usize) {
        if !self.buckets.contains_key(name) {
            self.order.push(name.to_string());
        }
        let b = self.buckets.entry(name.to_string()).or_default();
        b.peak = b.peak.max(n);
        b.total += n;
        b.samples += 1;
    }

    /// `zones` in frame pixels.
    pub fn update(&mut self, people: &[BoundingBox], now: f64, zones: &[Zone]) -> Vec<DetectedEvent> {
        self.add(FRAME, people.len());
        let mut events = Vec::new();
        for z in zones.iter().filter(|z| z.points.len() >= 3) {
            let name = z.name.clone().filter(|n| !n.is_empty()).unwrap_or_else(|| "zone".into());
            let inside: Vec<&BoundingBox> = people
                .iter()
                .filter(|b| {
                    let (x, y) = b.centre();
                    track::point_in_polygon(x, y, &z.points)
                })
                .collect();
            self.add(&name, inside.len());
            let Some(limit) = z.max_people.filter(|l| *l > 0.0) else { continue };
            if !self.alerts {
                continue;
            }
            let c = self.crowd.entry(name.clone()).or_insert((0, f64::MIN));
            c.0 = if inside.len() as f64 > limit { c.0 + 1 } else { 0 };
            if c.0 >= CROWD_CONSECUTIVE && now - c.1 >= CROWD_COOLDOWN {
                c.1 = now;
                events.push(DetectedEvent {
                    event_type: "crowd_spike".into(),
                    confidence: 0.8,
                    severity: "medium".into(),
                    description: format!("About {} people in {name} (limit {}; estimate)", inside.len(), limit as i64),
                    bounding_boxes: inside.iter().map(|b| BoundingBox { label: "person".into(), ..(*b).clone() }).collect(),
                    zone: Some(name),
                    ai_model: Some("yolo26n".into()),
                });
            }
        }
        events
    }

    pub fn drain(&mut self) -> Value {
        let mut out = serde_json::Map::new();
        for name in self.order.drain(..) {
            if let Some(b) = self.buckets.get(&name).filter(|b| b.samples > 0) {
                let mean = (b.total as f64 / b.samples as f64 * 1000.0).round() / 1000.0;
                out.insert(name, json!({"peak": b.peak, "mean": mean, "samples": b.samples}));
            }
        }
        self.buckets.clear();
        Value::Object(out)
    }
}

// ---------------------------------------------------------------- footfall

pub struct Footfall {
    tracker: Tracker,
    lines: Vec<(String, LineZone, (u64, u64))>,
}

impl Footfall {
    pub fn from_config(raw: &[Value]) -> Footfall {
        let mut lines = Vec::new();
        for item in raw {
            let num = |k: &str| item.get(k).and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));
            let name = item.get("name").map(|n| n.as_str().map(str::to_string).unwrap_or_else(|| n.to_string()));
            match (name, num("x1"), num("y1"), num("x2"), num("y2")) {
                (Some(n), Some(x1), Some(y1), Some(x2), Some(y2)) => {
                    let (x1, y1, x2, y2) = (x1.trunc(), y1.trunc(), x2.trunc(), y2.trunc());
                    match LineZone::new(x1, y1, x2, y2, vec![Anchor::BottomCenter], 1) {
                        Ok(z) => lines.push((n, z, (0, 0))),
                        Err(e) => log::warn!("skipping malformed counting line {item}: {e}"),
                    }
                }
                _ => log::warn!("skipping malformed counting line {item}"),
            }
        }
        Footfall { tracker: Tracker::new(0.8, 30, 30), lines }
    }

    pub fn has_lines(&self) -> bool {
        !self.lines.is_empty()
    }

    pub fn update(&mut self, people: &[BoundingBox]) {
        if self.lines.is_empty() {
            return;
        }
        let boxes: Vec<Box4> = people.iter().map(|b| b.xyxy()).collect();
        let tracked = self.tracker.update(&boxes);
        if tracked.is_empty() {
            return;
        }
        let (b, ids): (Vec<Box4>, Vec<i64>) = tracked.into_iter().unzip();
        for (_, z, _) in self.lines.iter_mut() {
            z.trigger(&b, &ids);
        }
    }

    pub fn drain(&mut self) -> Value {
        let mut out = serde_json::Map::new();
        for (name, z, last) in self.lines.iter_mut() {
            out.insert(name.clone(), json!({"in": z.in_count - last.0, "out": z.out_count - last.1}));
            *last = (z.in_count, z.out_count);
        }
        Value::Object(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn steps() -> Vec<Value> {
        serde_json::from_value(json!([
            {"name": "wash", "zone": "sink", "max_seconds": 5},
            {"name": "glove", "zone": "rack"},
            {"name": "enter", "zone": "room"},
        ]))
        .unwrap()
    }

    #[test]
    fn sequence_completes_skips_and_times_out() {
        let s = steps();
        let mut st = SequenceState::default();
        assert_eq!(advance(&mut st, &s, Some("sink"), "standing", 0.0), None);
        assert_eq!(advance(&mut st, &s, Some("rack"), "standing", 1.0), None);
        assert_eq!(advance(&mut st, &s, Some("room"), "standing", 2.0), Some(SequenceEvent::Completed { names: vec!["wash".into(), "glove".into(), "enter".into()] }));
        assert_eq!(advance(&mut st, &s, Some("room"), "standing", 3.0), None);

        let mut st = SequenceState::default();
        let e = advance(&mut st, &s, Some("room"), "x", 0.0).unwrap();
        assert_eq!(e, SequenceEvent::Skipped { step: "wash".into(), zone: "room".into() });

        let mut st = SequenceState::default();
        assert_eq!(advance(&mut st, &s, None, "x", 0.0), None);
        let e = advance(&mut st, &s, None, "x", 6.0).unwrap();
        let d = sequence_event(e, &BoundingBox::new(0, 0, 1, 1, "p"), s[0].get("max_seconds"));
        assert_eq!(d.description, "Stalled at step 'wash' for over 5s");
    }

    fn pose(x: i64, lying: bool) -> Pose {
        Pose { bbox: BoundingBox::new(x, 100, x + 80, 140, "person"), label: "unknown", lying }
    }

    #[test]
    fn person_down_after_hold() {
        let mut pt = PersonTracker::new(0.3, 5.0);
        let mut pd = PersonDown::new(10.0, 3);
        let mut fired = Vec::new();
        for i in 0..30 {
            let t = i as f64;
            let tracks = pt.update(&[pose(100, true)], t);
            fired.extend(pd.update(&tracks, t));
        }
        assert_eq!(fired.len(), 1, "once per spell");
        assert_eq!(fired[0].event_type, "person_down");
    }

    #[test]
    fn occupancy_and_crowd() {
        let c = CameraConfig::from_assignment(&json!({"camera_id": "c", "org_id": "o", "ingest_mode": "rtsp_pull", "enabled_events": ["crowd_spike"]})).unwrap();
        let mut o = Occupancy::for_camera(&c).unwrap();
        let zones = crate::models::scale_zones(&[json!({"name": "hall", "points": [[0, 0], [500, 0], [500, 500], [0, 500]], "max_people": 1})], 1280, 720);
        let people = vec![BoundingBox::new(10, 10, 20, 20, "person"), BoundingBox::new(30, 30, 40, 40, "person")];
        assert!(o.update(&people, 0.0, &zones).is_empty());
        let e = o.update(&people, 1.0, &zones);
        assert_eq!(e.len(), 1);
        assert_eq!(e[0].description, "About 2 people in hall (limit 1; estimate)");
        assert!(o.update(&people, 2.0, &zones).is_empty(), "cooldown");
        let d = o.drain();
        assert_eq!(d["_frame"]["peak"], 2);
        assert_eq!(d["hall"]["samples"], 3);
        assert_eq!(o.drain(), json!({}));
    }

    #[test]
    fn footfall_counts_a_crossing() {
        let mut f = Footfall::from_config(&[json!({"name": "door", "x1": 0, "y1": 300, "x2": 1280, "y2": 300}), json!({"name": "bad"})]);
        assert_eq!(f.lines.len(), 1);
        for i in 0..20 {
            let y = 200 + i * 10;
            f.update(&[BoundingBox::new(600, y - 80, 640, y, "person")]);
        }
        let d = f.drain();
        let total = d["door"]["in"].as_u64().unwrap() + d["door"]["out"].as_u64().unwrap();
        assert_eq!(total, 1);
        assert_eq!(f.drain()["door"]["in"], 0);
    }
}
