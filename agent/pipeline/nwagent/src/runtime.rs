//! The runtime: a compiled plan as state machines over observations.
//!
//! Time is the observation's own timestamp (milliseconds on the node's
//! aligned clock), never the wall clock at evaluation, so a recorded
//! session replays to the same emissions and sources fused across
//! cameras and microphones compare like with like.

use std::collections::{BTreeMap, BTreeSet, HashMap, VecDeque};

use chrono::{Datelike, TimeZone, Timelike, Weekday};
use serde::{Deserialize, Serialize};

use crate::compile::Plan;
use crate::spec::{Condition, Direction, PlateMode, Rule, ZoneEvent};

// ─── Observations ───────────────────────────────────────────────────────────

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Detection {
    pub class: String,
    pub confidence: f64,
    /// Pixels: x1, y1, x2, y2.
    pub bbox: [f64; 4],
    #[serde(default)]
    pub track_id: Option<u64>,
    #[serde(default)]
    pub pose: Option<String>,
    /// Text read on this box (plate_ocr).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Payload {
    Frame {
        width: f64,
        height: f64,
        detections: Vec<Detection>,
        /// prompt -> similarity (scene_embed).
        #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
        scene: BTreeMap<String, f64>,
    },
    Audio {
        #[serde(default)]
        onset: bool,
        #[serde(default)]
        rms_db: Option<f64>,
        #[serde(default)]
        classes: Vec<(String, f64)>,
    },
    Sensor {
        values: BTreeMap<String, f64>,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Observation {
    pub source: String,
    pub ts_ms: i64,
    #[serde(flatten)]
    pub payload: Payload,
}

/// What the runtime decided.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Emission {
    pub agent: String,
    pub plan_hash: String,
    pub rule_id: String,
    pub event_type: String,
    pub severity: String,
    pub ts_ms: i64,
    pub sources: Vec<String>,
    pub confidence: f64,
    pub track_ids: Vec<u64>,
    /// Evidence window to keep (clip) around ts_ms.
    pub pre_ms: i64,
    pub post_ms: i64,
    /// Present when the rule asks for cloud verification and today's budget
    /// allows it. The escalation broker decides how.
    pub verify: Option<String>,
    pub route: Option<String>,
    /// Text that made the rule fire (plates).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub texts: Vec<String>,
}

// ─── Helpers ────────────────────────────────────────────────────────────────

pub fn parse_between(s: &str) -> Option<(u32, u32)> {
    let (a, b) = s.split_once('-')?;
    let m = |t: &str| -> Option<u32> {
        let (h, mi) = t.trim().split_once(':')?;
        let (h, mi): (u32, u32) = (h.parse().ok()?, mi.parse().ok()?);
        (h < 24 && mi < 60).then_some(h * 60 + mi)
    };
    Some((m(a)?, m(b)?))
}

pub fn weekday(s: &str) -> Option<Weekday> {
    match s.to_ascii_lowercase().get(..3)? {
        "mon" => Some(Weekday::Mon),
        "tue" => Some(Weekday::Tue),
        "wed" => Some(Weekday::Wed),
        "thu" => Some(Weekday::Thu),
        "fri" => Some(Weekday::Fri),
        "sat" => Some(Weekday::Sat),
        "sun" => Some(Weekday::Sun),
        _ => None,
    }
}

fn point_in_polygon(x: f64, y: f64, poly: &[[f64; 2]]) -> bool {
    let mut inside = false;
    let n = poly.len();
    let mut j = n - 1;
    for i in 0..n {
        let (xi, yi) = (poly[i][0], poly[i][1]);
        let (xj, yj) = (poly[j][0], poly[j][1]);
        if ((yi > y) != (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi + f64::EPSILON) + xi) {
            inside = !inside;
        }
        j = i;
    }
    inside
}

fn center(b: &[f64; 4]) -> (f64, f64) {
    ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
}

fn foot(b: &[f64; 4]) -> (f64, f64) {
    ((b[0] + b[2]) / 2.0, b[3])
}

fn overlaps(a: &[f64; 4], b: &[f64; 4]) -> bool {
    let (cx, cy) = center(b);
    // Required item's centre inside the subject box (slightly enlarged: a
    // helmet sits on the top edge of a person box).
    let pad_y = (a[3] - a[1]) * 0.1;
    cx >= a[0] && cx <= a[2] && cy >= a[1] - pad_y && cy <= a[3]
}

fn side(a: [f64; 2], b: [f64; 2], p: (f64, f64)) -> f64 {
    (b[0] - a[0]) * (p.1 - a[1]) - (b[1] - a[1]) * (p.0 - a[0])
}

fn segments_cross(a: [f64; 2], b: [f64; 2], p: (f64, f64), q: (f64, f64)) -> bool {
    let d1 = side(a, b, p);
    let d2 = side(a, b, q);
    let d3 = side([p.0, p.1], [q.0, q.1], (a[0], a[1]));
    let d4 = side([p.0, p.1], [q.0, q.1], (b[0], b[1]));
    d1 * d2 < 0.0 && d3 * d4 < 0.0
}

pub const STALE_FRAME_MS: i64 = 10_000;

// ─── State ──────────────────────────────────────────────────────────────────

#[derive(Default)]
struct FrameState {
    width: f64,
    height: f64,
    ts_ms: i64,
    detections: Vec<Detection>,
    scene: BTreeMap<String, f64>,
}

/// Mutable state for one condition node (indexed in walk order).
#[derive(Default)]
struct Node {
    since: Option<i64>,
    last_true: Option<i64>,
    // per (source, track)
    inside: HashMap<(String, u64), i64>,
    last_pos: HashMap<(String, u64), (i64, f64, f64)>,
    missing_since: HashMap<(String, u64), i64>,
    seq: HashMap<(String, u64), (usize, i64)>,
    seen_tracks: BTreeSet<(String, u64)>,
    window: VecDeque<i64>,
    seen_text: HashMap<String, i64>,
    consumed: Option<i64>,
    pending: VecDeque<i64>,
    children: Vec<Option<i64>>,
}

struct RuleState {
    nodes: Vec<Node>,
    was_true: bool,
    last_emit: Option<i64>,
}

pub struct Engine {
    plan: Plan,
    rules: Vec<RuleState>,
    frames: HashMap<String, FrameState>,
    audio: HashMap<String, (i64, bool, Option<f64>, Vec<(String, f64)>)>,
    sensors: HashMap<String, (i64, BTreeMap<String, f64>)>,
    events: VecDeque<(String, i64)>,
    emitted_hour: VecDeque<i64>,
    verify_day: (i32, u32, u32),
    verify_used: u32,
    started_ms: Option<i64>,
    tz: Option<chrono_tz::Tz>,
    /// Emissions muted by the hourly cap (reported in the heartbeat).
    pub muted: u64,
}

fn count_nodes(c: &Condition) -> usize {
    1 + match c {
        Condition::Fuse { all, .. } | Condition::All(all) | Condition::Any(all) => all.iter().map(count_nodes).sum(),
        Condition::Not(x) => count_nodes(x),
        _ => 0,
    }
}

/// Result of evaluating one condition now.
#[derive(Default, Clone)]
struct Hit {
    on: bool,
    conf: f64,
    tracks: Vec<u64>,
    sources: BTreeSet<String>,
    texts: Vec<String>,
}

impl Hit {
    fn off() -> Hit {
        Hit::default()
    }
}

impl Engine {
    pub fn new(plan: Plan) -> Engine {
        let rules = plan
            .spec
            .rules
            .iter()
            .map(|r| RuleState {
                nodes: (0..count_nodes(&r.when)).map(|_| Node::default()).collect(),
                was_true: false,
                last_emit: None,
            })
            .collect();
        let tz = plan.spec.timezone.as_deref().and_then(|t| t.parse().ok());
        Engine {
            plan,
            rules,
            frames: HashMap::new(),
            audio: HashMap::new(),
            sensors: HashMap::new(),
            events: VecDeque::new(),
            emitted_hour: VecDeque::new(),
            verify_day: (0, 0, 0),
            verify_used: 0,
            started_ms: None,
            tz,
            muted: 0,
        }
    }

    pub fn plan(&self) -> &Plan {
        &self.plan
    }

    /// Feed one observation; returns what fired.
    pub fn observe(&mut self, obs: Observation) -> Vec<Emission> {
        if !self.plan.spec.sources.iter().any(|s| s == &obs.source) {
            return vec![];
        }
        let ts = obs.ts_ms;
        self.started_ms.get_or_insert(ts);
        match obs.payload {
            Payload::Frame { width, height, detections, scene } => {
                self.frames.insert(obs.source.clone(), FrameState { width, height, ts_ms: ts, detections, scene });
            }
            Payload::Audio { onset, rms_db, classes } => {
                self.audio.insert(obs.source.clone(), (ts, onset, rms_db, classes));
            }
            Payload::Sensor { values } => {
                let e = self.sensors.entry(obs.source.clone()).or_insert((ts, BTreeMap::new()));
                e.0 = ts;
                e.1.extend(values);
            }
        }
        self.evaluate(ts, Some(&obs.source))
    }

    /// Advance time without a new observation (absence, timeouts, schedules).
    pub fn tick(&mut self, now_ms: i64) -> Vec<Emission> {
        self.started_ms.get_or_insert(now_ms);
        self.evaluate(now_ms, None)
    }

    fn evaluate(&mut self, now: i64, fresh: Option<&str>) -> Vec<Emission> {
        let mut out = vec![];
        // Old events fall out after 10 minutes (longest compare/fuse window).
        while self.events.front().is_some_and(|(_, t)| now - t > 600_000) {
            self.events.pop_front();
        }
        for i in 0..self.rules.len() {
            let rule = self.plan.spec.rules[i].clone();
            let mut nodes = std::mem::take(&mut self.rules[i].nodes);
            let mut idx = 0;
            let hit = self.cond(&rule.when, &mut nodes, &mut idx, now, fresh);
            self.rules[i].nodes = nodes;
            let rising = hit.on && !self.rules[i].was_true;
            self.rules[i].was_true = hit.on;
            if !rising {
                continue;
            }
            if let Some(last) = self.rules[i].last_emit {
                if (now - last) as f64 / 1000.0 < rule.cooldown_s {
                    continue;
                }
            }
            if let Some(e) = self.emit(&rule, &hit, now) {
                self.rules[i].last_emit = Some(now);
                self.events.push_back((e.event_type.clone(), now));
                out.push(e);
            }
        }
        out
    }

    fn emit(&mut self, rule: &Rule, hit: &Hit, now: i64) -> Option<Emission> {
        while self.emitted_hour.front().is_some_and(|t| now - t > 3_600_000) {
            self.emitted_hour.pop_front();
        }
        if self.emitted_hour.len() as u32 >= self.plan.spec.budget.max_events_per_hour {
            self.muted += 1;
            return None;
        }
        self.emitted_hour.push_back(now);
        let verify = rule.verify.as_ref().and_then(|v| {
            let grey = v.below_confidence.map_or(true, |t| hit.conf < t);
            if !grey {
                return None;
            }
            let day = self.local(now).map(|d| (d.year(), d.month(), d.day())).unwrap_or((0, 0, 0));
            if day != self.verify_day {
                self.verify_day = day;
                self.verify_used = 0;
            }
            if self.verify_used >= self.plan.spec.budget.verify_per_day {
                return None;
            }
            self.verify_used += 1;
            Some(v.question.clone())
        });
        let rec = rule.record.clone().unwrap_or(crate::spec::Record { pre_s: 5.0, post_s: 5.0 });
        let mut sources: Vec<String> = hit.sources.iter().cloned().collect();
        if sources.is_empty() {
            sources = self.plan.spec.sources.clone();
        }
        let mut tracks = hit.tracks.clone();
        tracks.sort_unstable();
        tracks.dedup();
        Some(Emission {
            agent: self.plan.spec.agent.clone(),
            plan_hash: self.plan.hash.clone(),
            rule_id: rule.id.clone(),
            event_type: rule.emit.clone().unwrap_or_else(|| rule.id.clone()),
            severity: rule.severity.clone(),
            ts_ms: now,
            sources,
            confidence: if hit.conf > 0.0 { hit.conf } else { 1.0 },
            track_ids: tracks,
            pre_ms: (rec.pre_s * 1000.0) as i64,
            post_ms: (rec.post_s * 1000.0) as i64,
            verify,
            route: rule.route.clone(),
            texts: hit.texts.clone(),
        })
    }

    fn local(&self, ms: i64) -> Option<chrono::DateTime<chrono_tz::Tz>> {
        let tz = self.tz.unwrap_or(chrono_tz::UTC);
        tz.timestamp_millis_opt(ms).single()
    }

    fn targets(&self, src: &Option<String>) -> Vec<String> {
        match src {
            Some(s) => vec![s.clone()],
            None => self.plan.spec.sources.clone(),
        }
    }

    fn zone_poly(&self, name: &str) -> Option<(Option<String>, Vec<[f64; 2]>)> {
        self.plan.spec.zones.get(name).map(|z| (z.source.clone(), z.points.clone()))
    }

    fn in_zone(f: &FrameState, d: &Detection, poly: &[[f64; 2]]) -> bool {
        let (x, y) = center(&d.bbox);
        point_in_polygon(x / f.width.max(1.0), y / f.height.max(1.0), poly)
    }

    /// A frame older than this is a source that stopped reporting; it must
    /// not keep "presence" true (or "absence" false) forever.
    fn frame(&self, s: &str, now: i64) -> Option<&FrameState> {
        self.frames.get(s).filter(|f| now - f.ts_ms <= STALE_FRAME_MS)
    }

    fn px_per_m(&self, src: &str) -> Option<f64> {
        self.plan.spec.calibration.get(src).map(|c| c.px_per_m)
    }

    /// Hold a level condition for `for_s`.
    fn hold(node: &mut Node, raw: bool, now: i64, for_s: f64) -> bool {
        if !raw {
            node.since = None;
            return false;
        }
        let since = *node.since.get_or_insert(now);
        (now - since) as f64 / 1000.0 >= for_s
    }

    fn cond(&self, c: &Condition, nodes: &mut [Node], idx: &mut usize, now: i64, fresh: Option<&str>) -> Hit {
        let me = *idx;
        *idx += 1;
        let hit = self.cond_inner(c, nodes, me, idx, now, fresh);
        if hit.on {
            nodes[me].last_true = Some(now);
        }
        hit
    }

    fn cond_inner(&self, c: &Condition, nodes: &mut [Node], me: usize, idx: &mut usize, now: i64, fresh: Option<&str>) -> Hit {
        match c {
            Condition::Plate { list, mode, source, repeat_s } => {
                let mut h = Hit::off();
                let repeat = (*repeat_s * 1000.0) as i64;
                nodes[me].seen_text.retain(|_, t| now - *t < repeat);
                for s in self.targets(source) {
                    if fresh.is_some_and(|x| x != s) {
                        continue;
                    }
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in &f.detections {
                        let Some(raw) = &d.text else { continue };
                        let plate = crate::spec::normalise_plate(raw);
                        if plate.len() < 2 {
                            continue;
                        }
                        let listed = list.iter().any(|p| crate::spec::normalise_plate(p) == plate);
                        let wanted = match mode {
                            PlateMode::OnList => listed,
                            PlateMode::OffList => !listed,
                            PlateMode::Any => true,
                        };
                        if !wanted || nodes[me].seen_text.contains_key(&plate) {
                            continue;
                        }
                        nodes[me].seen_text.insert(plate.clone(), now);
                        h.on = true;
                        h.conf = h.conf.max(d.confidence);
                        h.tracks.extend(d.track_id);
                        h.sources.insert(s.clone());
                        h.texts.push(plate);
                    }
                }
                h
            }
            Condition::Scene { prompt, min_score, source, for_s } => {
                let mut h = Hit::off();
                let mut best: f64 = 0.0;
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    if let Some(v) = f.scene.get(prompt) {
                        if *v >= *min_score {
                            h.sources.insert(s.clone());
                        }
                        best = best.max(*v);
                    }
                }
                h.conf = best.clamp(0.0, 1.0);
                h.on = Self::hold(&mut nodes[me], best >= *min_score, now, *for_s);
                h
            }
            Condition::Presence { class, source, zone, min_count, for_s } => {
                let poly = zone.as_ref().and_then(|z| self.zone_poly(z));
                let mut h = Hit::off();
                let mut count = 0;
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in f.detections.iter().filter(|d| &d.class == class) {
                        if let Some((zs, p)) = &poly {
                            if zs.as_ref().is_some_and(|z| z != &s) || !Self::in_zone(f, d, p) {
                                continue;
                            }
                        }
                        count += 1;
                        h.conf = h.conf.max(d.confidence);
                        h.tracks.extend(d.track_id);
                        h.sources.insert(s.clone());
                    }
                }
                h.on = Self::hold(&mut nodes[me], count >= *min_count, now, *for_s);
                h
            }
            Condition::Absence { class, source, zone, for_s } => {
                let poly = zone.as_ref().and_then(|z| self.zone_poly(z));
                let mut any = false;
                let mut have_frames = false;
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    have_frames = true;
                    any |= f.detections.iter().any(|d| {
                        &d.class == class
                            && poly.as_ref().map_or(true, |(zs, p)| zs.as_ref().map_or(true, |z| z == &s) && Self::in_zone(f, d, p))
                    });
                }
                let mut h = Hit::off();
                h.on = Self::hold(&mut nodes[me], have_frames && !any, now, *for_s);
                h.sources = self.targets(source).into_iter().collect();
                h
            }
            Condition::Zone { zone, class, event, seconds, min_count } => {
                let Some((zsrc, poly)) = self.zone_poly(zone) else { return Hit::off() };
                let mut h = Hit::off();
                let mut entered = false;
                let mut exited = false;
                let mut dwelling = false;
                let mut count = 0usize;
                for s in self.targets(&zsrc) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    if fresh.is_some_and(|x| x != s) {
                        // Only re-diff tracks on the source that just reported.
                        for (k, t0) in nodes[me].inside.iter().filter(|(k, _)| k.0 == s) {
                            count += 1;
                            dwelling |= (now - t0) as f64 / 1000.0 >= *seconds;
                            h.tracks.push(k.1);
                        }
                        continue;
                    }
                    let mut now_in: BTreeSet<u64> = BTreeSet::new();
                    for d in f.detections.iter().filter(|d| &d.class == class) {
                        let Some(t) = d.track_id else { continue };
                        if Self::in_zone(f, d, &poly) {
                            now_in.insert(t);
                            let key = (s.clone(), t);
                            if !nodes[me].inside.contains_key(&key) {
                                nodes[me].inside.insert(key.clone(), now);
                                entered = true;
                                h.tracks.push(t);
                                h.conf = h.conf.max(d.confidence);
                            }
                        }
                    }
                    let gone: Vec<(String, u64)> = nodes[me]
                        .inside
                        .keys()
                        .filter(|k| k.0 == s && !now_in.contains(&k.1))
                        .cloned()
                        .collect();
                    for k in gone {
                        nodes[me].inside.remove(&k);
                        exited = true;
                        h.tracks.push(k.1);
                    }
                    for (k, t0) in nodes[me].inside.iter().filter(|(k, _)| k.0 == s) {
                        count += 1;
                        if (now - t0) as f64 / 1000.0 >= *seconds {
                            dwelling = true;
                            h.tracks.push(k.1);
                        }
                    }
                    if entered || exited || count > 0 {
                        h.sources.insert(s.clone());
                    }
                }
                h.on = match event {
                    ZoneEvent::Enter => entered,
                    ZoneEvent::Exit => exited,
                    ZoneEvent::Dwell => dwelling,
                    ZoneEvent::Occupancy => Self::hold(&mut nodes[me], count >= min_count.unwrap_or(1), now, *seconds),
                };
                h
            }
            Condition::LineCross { line, class, direction, count, window_s } => {
                let Some(l) = self.plan.spec.lines.get(line) else { return Hit::off() };
                let mut h = Hit::off();
                let mut crossed = 0;
                for s in self.targets(&l.source) {
                    if fresh.is_some_and(|x| x != s) {
                        continue;
                    }
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in f.detections.iter().filter(|d| &d.class == class) {
                        let Some(t) = d.track_id else { continue };
                        let (x, y) = foot(&d.bbox);
                        let p = (x / f.width.max(1.0), y / f.height.max(1.0));
                        let key = (s.clone(), t);
                        if let Some((_, px, py)) = nodes[me].last_pos.insert(key, (now, p.0, p.1)) {
                            let prev = (px, py);
                            if segments_cross(l.a, l.b, prev, p) {
                                // "in" = from the side where side() < 0 to
                                // the other; with y pointing down that is
                                // top-to-bottom across a left-to-right line.
                                let going_in = side(l.a, l.b, prev) < 0.0;
                                let ok = match direction {
                                    Direction::Any => true,
                                    Direction::In => going_in,
                                    Direction::Out => !going_in,
                                };
                                if ok {
                                    crossed += 1;
                                    h.tracks.push(t);
                                    h.conf = h.conf.max(d.confidence);
                                    h.sources.insert(s.clone());
                                }
                            }
                        }
                    }
                    nodes[me].last_pos.retain(|_, v| now - v.0 < 30_000);
                }
                let win = (*window_s * 1000.0) as i64;
                for _ in 0..crossed {
                    nodes[me].window.push_back(now);
                }
                while nodes[me].window.front().is_some_and(|t| now - t > win) {
                    nodes[me].window.pop_front();
                }
                h.on = crossed > 0 && nodes[me].window.len() >= *count;
                if h.on && *count > 1 {
                    nodes[me].window.clear();
                }
                h
            }
            Condition::MissingWith { subject, required, source, zone, for_s } => {
                let poly = zone.as_ref().and_then(|z| self.zone_poly(z));
                let mut h = Hit::off();
                let mut alive: BTreeSet<(String, u64)> = BTreeSet::new();
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    let req: Vec<&Detection> = f.detections.iter().filter(|d| &d.class == required).collect();
                    for d in f.detections.iter().filter(|d| &d.class == subject) {
                        let Some(t) = d.track_id else { continue };
                        if let Some((zs, p)) = &poly {
                            if zs.as_ref().is_some_and(|z| z != &s) || !Self::in_zone(f, d, p) {
                                continue;
                            }
                        }
                        let key = (s.clone(), t);
                        alive.insert(key.clone());
                        if req.iter().any(|r| overlaps(&d.bbox, &r.bbox)) {
                            nodes[me].missing_since.remove(&key);
                            continue;
                        }
                        let t0 = *nodes[me].missing_since.entry(key).or_insert(now);
                        if (now - t0) as f64 / 1000.0 >= *for_s {
                            h.on = true;
                            h.tracks.push(t);
                            h.conf = h.conf.max(d.confidence);
                            h.sources.insert(s.clone());
                        }
                    }
                }
                nodes[me].missing_since.retain(|k, _| alive.contains(k));
                h
            }
            Condition::Proximity { a, b, max_m, max_px, source, for_s } => {
                let mut h = Hit::off();
                let mut close = false;
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    let limit_px = match (max_px, max_m) {
                        (Some(p), _) => *p,
                        (None, Some(m)) => match self.px_per_m(&s) {
                            Some(k) => m * k,
                            None => continue,
                        },
                        _ => continue,
                    };
                    for da in f.detections.iter().filter(|d| &d.class == a) {
                        for db in f.detections.iter().filter(|d| &d.class == b) {
                            if std::ptr::eq(da, db) {
                                continue;
                            }
                            let (ax, ay) = foot(&da.bbox);
                            let (bx, by) = foot(&db.bbox);
                            if ((ax - bx).powi(2) + (ay - by).powi(2)).sqrt() <= limit_px {
                                close = true;
                                h.conf = h.conf.max(da.confidence.min(db.confidence));
                                h.tracks.extend(da.track_id);
                                h.tracks.extend(db.track_id);
                                h.sources.insert(s.clone());
                            }
                        }
                    }
                }
                h.on = Self::hold(&mut nodes[me], close, now, *for_s);
                h
            }
            Condition::Speed { class, min_m_s, min_px_s, source, for_s } => {
                let mut h = Hit::off();
                let mut fast = false;
                for s in self.targets(source) {
                    if fresh.is_some_and(|x| x != s) {
                        continue;
                    }
                    let Some(f) = self.frame(&s, now) else { continue };
                    let limit = match (min_px_s, min_m_s) {
                        (Some(p), _) => *p,
                        (None, Some(m)) => match self.px_per_m(&s) {
                            Some(k) => m * k,
                            None => continue,
                        },
                        _ => continue,
                    };
                    for d in f.detections.iter().filter(|d| &d.class == class) {
                        let Some(t) = d.track_id else { continue };
                        let (x, y) = foot(&d.bbox);
                        let key = (s.clone(), t);
                        if let Some(&(t0, x0, y0)) = nodes[me].last_pos.get(&key) {
                            let dt = (now - t0) as f64 / 1000.0;
                            if dt < 0.15 {
                                continue;
                            }
                            let v = ((x - x0).powi(2) + (y - y0).powi(2)).sqrt() / dt;
                            if v >= limit {
                                fast = true;
                                h.tracks.push(t);
                                h.conf = h.conf.max(d.confidence);
                                h.sources.insert(s.clone());
                            }
                        }
                        nodes[me].last_pos.insert(key, (now, x, y));
                    }
                    nodes[me].last_pos.retain(|_, v| now - v.0 < 10_000);
                }
                if fresh.is_none() {
                    return Hit::off();
                }
                h.on = Self::hold(&mut nodes[me], fast, now, *for_s);
                h
            }
            Condition::PoseState { state, source, for_s } => {
                let mut h = Hit::off();
                let mut any = false;
                for s in self.targets(source) {
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in f.detections.iter().filter(|d| d.pose.as_deref() == Some(state)) {
                        any = true;
                        h.tracks.extend(d.track_id);
                        h.conf = h.conf.max(d.confidence);
                        h.sources.insert(s.clone());
                    }
                }
                h.on = Self::hold(&mut nodes[me], any, now, *for_s);
                h
            }
            Condition::PoseSequence { steps, within_s, source } => {
                let mut h = Hit::off();
                for s in self.targets(source) {
                    if fresh.is_some_and(|x| x != s) {
                        continue;
                    }
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in &f.detections {
                        let (Some(t), Some(p)) = (d.track_id, d.pose.as_deref()) else { continue };
                        let key = (s.clone(), t);
                        let e = nodes[me].seq.entry(key.clone()).or_insert((0, now));
                        if (now - e.1) as f64 / 1000.0 > *within_s {
                            *e = (0, now);
                        }
                        if steps.get(e.0).map(|x| x.as_str()) == Some(p) {
                            if e.0 == 0 {
                                e.1 = now;
                            }
                            e.0 += 1;
                            if e.0 == steps.len() {
                                h.on = true;
                                h.tracks.push(t);
                                h.conf = h.conf.max(d.confidence);
                                h.sources.insert(s.clone());
                                nodes[me].seq.remove(&key);
                            }
                        }
                    }
                }
                h
            }
            Condition::AudioEvent { source, class, min_score, min_db, onset } => {
                let mut h = Hit::off();
                for s in self.targets(source) {
                    if fresh.is_some_and(|x| x != s) || fresh.is_none() {
                        continue;
                    }
                    let Some((ts, on, db, classes)) = self.audio.get(&s) else { continue };
                    if *ts != now {
                        continue;
                    }
                    let mut ok = true;
                    if *onset {
                        ok &= *on;
                    }
                    if let Some(m) = min_db {
                        ok &= db.is_some_and(|d| d >= *m);
                    }
                    let mut score = 1.0;
                    if let Some(c) = class {
                        let best = classes.iter().filter(|(n, _)| n == c).map(|(_, v)| *v).fold(0.0, f64::max);
                        ok &= best >= min_score.unwrap_or(0.5);
                        score = best;
                    }
                    if ok {
                        h.on = true;
                        h.conf = h.conf.max(score);
                        h.sources.insert(s.clone());
                    }
                }
                h
            }
            Condition::SensorThreshold { sensor, key, op, value, for_s } => {
                let raw = self.sensors.get(sensor).and_then(|(_, v)| v.get(key)).is_some_and(|v| op.test(*v, *value));
                let mut h = Hit::off();
                h.on = Self::hold(&mut nodes[me], raw, now, *for_s);
                h.sources.insert(sensor.clone());
                h
            }
            Condition::CountRate { class, window_s, min, max, source } => {
                let win = (*window_s * 1000.0) as i64;
                for s in self.targets(source) {
                    if fresh.is_some_and(|x| x != s) {
                        continue;
                    }
                    let Some(f) = self.frame(&s, now) else { continue };
                    for d in f.detections.iter().filter(|d| &d.class == class) {
                        if let Some(t) = d.track_id {
                            if nodes[me].seen_tracks.insert((s.clone(), t)) {
                                nodes[me].window.push_back(now);
                            }
                        }
                    }
                }
                while nodes[me].window.front().is_some_and(|t| now - t > win) {
                    nodes[me].window.pop_front();
                }
                if nodes[me].seen_tracks.len() > 100_000 {
                    nodes[me].seen_tracks.clear();
                }
                let n = nodes[me].window.len();
                let warmed = self.started_ms.is_some_and(|t| now - t >= win);
                let mut h = Hit::off();
                h.on = min.is_some_and(|m| n >= m) || (warmed && max.is_some_and(|m| n <= m));
                h.sources = self.targets(source).into_iter().collect();
                h
            }
            Condition::Schedule { between, days } => {
                let mut h = Hit::off();
                let (Some((a, b)), Some(t)) = (parse_between(between), self.local(now)) else { return h };
                let m = t.hour() * 60 + t.minute();
                let in_window = if a <= b { m >= a && m < b } else { m >= a || m < b };
                let day_ok = days.is_empty() || days.iter().filter_map(|d| weekday(d)).any(|d| d == t.weekday());
                h.on = in_window && day_ok;
                h
            }
            Condition::Event { name } => {
                let mut h = Hit::off();
                let consumed = nodes[me].consumed;
                if let Some(&(_, t)) = self.events.iter().rev().find(|(n, t)| n == name && consumed.map_or(true, |c| *t > c)) {
                    nodes[me].consumed = Some(t);
                    h.on = true;
                }
                h
            }
            Condition::Fuse { all, within_ms } => {
                if nodes[me].children.len() != all.len() {
                    nodes[me].children = vec![None; all.len()];
                }
                let mut h = Hit::off();
                let mut any_now = false;
                for (i, c) in all.iter().enumerate() {
                    let r = self.cond(c, nodes, idx, now, fresh);
                    // A level condition re-read because ANOTHER source
                    // reported is old evidence, not a new moment: only the
                    // source that just observed it may stamp its time.
                    let touches = fresh.map_or(true, |f| r.sources.is_empty() || r.sources.contains(f));
                    if r.on && touches {
                        nodes[me].children[i] = Some(now);
                        any_now = true;
                        h.conf = h.conf.max(r.conf);
                        h.tracks.extend(r.tracks);
                        h.sources.extend(r.sources);
                        h.texts.extend(r.texts);
                    }
                }
                let times: Vec<i64> = nodes[me].children.iter().flatten().copied().collect();
                if any_now && times.len() == all.len() {
                    let spread = times.iter().max().unwrap() - times.iter().min().unwrap();
                    if spread as f64 <= *within_ms {
                        h.on = true;
                        nodes[me].children = vec![None; all.len()];
                    }
                }
                h
            }
            Condition::Compare { decision, evidence, within_s, conflict_when } => {
                let win = (*within_s * 1000.0) as i64;
                let (trigger, other) = if conflict_when == "missing" { (decision, evidence) } else { (evidence, decision) };
                let consumed = nodes[me].consumed;
                let new: Vec<i64> = self
                    .events
                    .iter()
                    .filter(|(n, t)| n == trigger && consumed.map_or(true, |c| *t > c))
                    .map(|(_, t)| *t)
                    .collect();
                if let Some(&last) = new.last() {
                    nodes[me].consumed = Some(last);
                }
                nodes[me].pending.extend(new);
                let mut h = Hit::off();
                while let Some(&t) = nodes[me].pending.front() {
                    let near = self.events.iter().any(|(n, e)| n == other && (e - t).abs() <= win);
                    if near {
                        nodes[me].pending.pop_front();
                        continue;
                    }
                    if now - t > win {
                        nodes[me].pending.pop_front();
                        h.on = true;
                        continue;
                    }
                    break;
                }
                h
            }
            Condition::All(cs) => {
                let mut h = Hit { on: true, ..Hit::default() };
                for c in cs {
                    let r = self.cond(c, nodes, idx, now, fresh);
                    h.on &= r.on;
                    h.conf = h.conf.max(r.conf);
                    h.tracks.extend(r.tracks);
                    h.sources.extend(r.sources);
                    h.texts.extend(r.texts);
                }
                if !h.on {
                    return Hit::off();
                }
                h
            }
            Condition::Any(cs) => {
                let mut h = Hit::off();
                for c in cs {
                    let r = self.cond(c, nodes, idx, now, fresh);
                    if r.on {
                        h.on = true;
                        h.conf = h.conf.max(r.conf);
                        h.tracks.extend(r.tracks);
                        h.sources.extend(r.sources);
                        h.texts.extend(r.texts);
                    }
                }
                h
            }
            Condition::Not(c) => {
                let r = self.cond(c, nodes, idx, now, fresh);
                Hit { on: !r.on, ..Hit::default() }
            }
        }
    }
}
