//! Validation and compilation: spec → plan.
//!
//! The backend runs this (through the Python module) before a spec is
//! saved or deployed, and the node runs the same code on the plan it
//! receives, so "valid in the dashboard" and "runs on the box" cannot drift.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::spec::{AgentSpec, Condition, Rule, SPEC_VERSION};

pub const PLAN_VERSION: u32 = 1;
pub const MAX_RULES: usize = 64;
pub const MAX_SOURCES: usize = 64;
pub const MAX_DEPTH: usize = 6;
pub const SEVERITIES: [&str; 4] = ["low", "medium", "high", "critical"];
pub const KNOWN_SKILLS: [&str; 12] = [
    "object_detect", "track", "pose", "ppe", "plate_ocr", "open_vocab", "scene_embed",
    "ball_track", "audio_onset", "audio_classify", "sensor", "reid",
];

/// One problem with a spec, with where it is.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Issue {
    pub path: String,
    pub message: String,
}

/// What the node runs. Self-contained: the spec, the skills each source
/// needs, and a content hash the node reports back so the backend knows
/// exactly which revision is live where.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Plan {
    pub plan_version: u32,
    pub hash: String,
    pub spec: AgentSpec,
    /// source id → skills that source must run.
    pub skills: BTreeMap<String, BTreeSet<String>>,
    /// classes the object detector must report, per source.
    pub classes: BTreeMap<String, BTreeSet<String>>,
    /// The smallest sampling rate any rule on a source needs (fps).
    pub min_fps: BTreeMap<String, f64>,
    /// Whether any rule may call cloud AI.
    pub uses_cloud: bool,
    /// Text prompts the scene embedder scores, per source.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub prompts: BTreeMap<String, BTreeSet<String>>,
}

/// The 80 classes the stock detector reports. Any other class needs the
/// open-vocabulary detector on that source.
pub const COCO: [&str; 80] = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
];

fn ident_ok(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

fn class_ok(s: &str) -> bool {
    !s.is_empty() && s.len() <= 48 && s.chars().all(|c| c.is_ascii_alphanumeric() || " _-".contains(c))
}

struct Ctx<'a> {
    spec: &'a AgentSpec,
    issues: Vec<Issue>,
    rule_ids: BTreeSet<String>,
    emits: BTreeSet<String>,
}

impl<'a> Ctx<'a> {
    fn err(&mut self, path: &str, msg: impl Into<String>) {
        self.issues.push(Issue { path: path.to_string(), message: msg.into() });
    }

    fn source(&mut self, path: &str, s: &Option<String>) {
        if let Some(s) = s {
            if !self.spec.sources.iter().any(|x| x == s) {
                self.err(path, format!("source '{s}' is not in sources"));
            }
        }
    }

    fn class(&mut self, path: &str, c: &str) {
        if !class_ok(c) {
            self.err(path, format!("bad class name '{c}'"));
        }
    }

    fn dur(&mut self, path: &str, v: f64, max: f64) {
        if !(0.0..=max).contains(&v) || !v.is_finite() {
            self.err(path, format!("must be between 0 and {max}"));
        }
    }

    fn cond(&mut self, path: &str, c: &Condition, depth: usize) {
        if depth > MAX_DEPTH {
            self.err(path, "conditions nested too deep");
            return;
        }
        match c {
            Condition::Presence { class, source, zone, min_count, for_s } => {
                self.class(&format!("{path}.class"), class);
                self.source(&format!("{path}.source"), source);
                self.zone(&format!("{path}.zone"), zone);
                if *min_count == 0 || *min_count > 1000 {
                    self.err(&format!("{path}.min_count"), "must be 1..1000");
                }
                self.dur(&format!("{path}.for_s"), *for_s, 86_400.0);
            }
            Condition::Absence { class, source, zone, for_s } => {
                self.class(&format!("{path}.class"), class);
                self.source(&format!("{path}.source"), source);
                self.zone(&format!("{path}.zone"), zone);
                self.dur(&format!("{path}.for_s"), *for_s, 86_400.0);
                if *for_s <= 0.0 {
                    self.err(&format!("{path}.for_s"), "absence needs a duration");
                }
            }
            Condition::Zone { zone, class, seconds, min_count, event } => {
                self.zone(&format!("{path}.zone"), &Some(zone.clone()));
                self.class(&format!("{path}.class"), class);
                self.dur(&format!("{path}.seconds"), *seconds, 86_400.0);
                use crate::spec::ZoneEvent::*;
                if matches!(event, Occupancy) && min_count.is_none() {
                    self.err(&format!("{path}.min_count"), "occupancy needs min_count");
                }
                if matches!(event, Dwell) && *seconds <= 0.0 {
                    self.err(&format!("{path}.seconds"), "dwell needs seconds");
                }
            }
            Condition::LineCross { line, class, count, window_s, .. } => {
                if !self.spec.lines.contains_key(line) {
                    self.err(&format!("{path}.line"), format!("no line named '{line}'"));
                }
                self.class(&format!("{path}.class"), class);
                if *count == 0 {
                    self.err(&format!("{path}.count"), "must be at least 1");
                }
                self.dur(&format!("{path}.window_s"), *window_s, 86_400.0);
            }
            Condition::MissingWith { subject, required, source, zone, for_s } => {
                self.class(&format!("{path}.subject"), subject);
                self.class(&format!("{path}.required"), required);
                self.source(&format!("{path}.source"), source);
                self.zone(&format!("{path}.zone"), zone);
                self.dur(&format!("{path}.for_s"), *for_s, 3600.0);
            }
            Condition::Plate { list, mode, source, repeat_s } => {
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.repeat_s"), *repeat_s, 86_400.0);
                if list.len() > 10_000 {
                    self.err(&format!("{path}.list"), "at most 10000 plates");
                }
                if *mode != crate::spec::PlateMode::Any && list.is_empty() {
                    self.err(&format!("{path}.list"), "on_list / off_list need a list (or use mode: any)");
                }
                for (i, p) in list.iter().enumerate() {
                    let n = crate::spec::normalise_plate(p).len();
                    if !(2..=16).contains(&n) {
                        self.err(&format!("{path}.list[{i}]"), "2..16 letters or digits");
                    }
                }
            }
            Condition::Scene { prompt, min_score, source, for_s } => {
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.for_s"), *for_s, 3600.0);
                if prompt.trim().is_empty() || prompt.chars().count() > 200 {
                    self.err(&format!("{path}.prompt"), "1..200 chars");
                }
                if !(*min_score > 0.0 && *min_score <= 1.0) {
                    self.err(&format!("{path}.min_score"), "in (0, 1]");
                }
            }
            Condition::Proximity { a, b, max_m, max_px, source, for_s } => {
                self.class(&format!("{path}.a"), a);
                self.class(&format!("{path}.b"), b);
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.for_s"), *for_s, 3600.0);
                match (max_m, max_px) {
                    (None, None) => self.err(path, "give max_m or max_px"),
                    (Some(m), _) if *m <= 0.0 => self.err(&format!("{path}.max_m"), "must be > 0"),
                    (_, Some(p)) if *p <= 0.0 => self.err(&format!("{path}.max_px"), "must be > 0"),
                    _ => {}
                }
                if max_m.is_some() {
                    self.calibrated(path, source);
                }
            }
            Condition::Speed { class, min_m_s, min_px_s, source, for_s } => {
                self.class(&format!("{path}.class"), class);
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.for_s"), *for_s, 3600.0);
                if min_m_s.is_none() && min_px_s.is_none() {
                    self.err(path, "give min_m_s or min_px_s");
                }
                if min_m_s.is_some() {
                    self.calibrated(path, source);
                }
            }
            Condition::PoseState { state, source, for_s } => {
                self.class(&format!("{path}.state"), state);
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.for_s"), *for_s, 3600.0);
            }
            Condition::PoseSequence { steps, within_s, source } => {
                if steps.len() < 2 || steps.len() > 16 {
                    self.err(&format!("{path}.steps"), "2 to 16 steps");
                }
                for (i, s) in steps.iter().enumerate() {
                    self.class(&format!("{path}.steps[{i}]"), s);
                }
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.within_s"), *within_s, 3600.0);
            }
            Condition::AudioEvent { source, class, min_score, min_db, onset } => {
                self.source(&format!("{path}.source"), source);
                if let Some(c) = class {
                    self.class(&format!("{path}.class"), c);
                }
                if let Some(s) = min_score {
                    if !(0.0..=1.0).contains(s) {
                        self.err(&format!("{path}.min_score"), "0..1");
                    }
                }
                if let Some(d) = min_db {
                    if !(-120.0..=20.0).contains(d) {
                        self.err(&format!("{path}.min_db"), "-120..20 dBFS");
                    }
                }
                if class.is_none() && min_db.is_none() && !onset {
                    self.err(path, "give class, min_db or onset: true");
                }
            }
            Condition::SensorThreshold { sensor, key, value, for_s, .. } => {
                if !self.spec.sources.iter().any(|s| s == sensor) {
                    self.err(&format!("{path}.sensor"), format!("sensor '{sensor}' is not in sources"));
                }
                if key.is_empty() || key.len() > 64 {
                    self.err(&format!("{path}.key"), "1..64 chars");
                }
                if !value.is_finite() {
                    self.err(&format!("{path}.value"), "must be a number");
                }
                self.dur(&format!("{path}.for_s"), *for_s, 86_400.0);
            }
            Condition::CountRate { class, window_s, min, max, source } => {
                self.class(&format!("{path}.class"), class);
                self.source(&format!("{path}.source"), source);
                self.dur(&format!("{path}.window_s"), *window_s, 7.0 * 86_400.0);
                if *window_s <= 0.0 {
                    self.err(&format!("{path}.window_s"), "must be > 0");
                }
                if min.is_none() && max.is_none() {
                    self.err(path, "give min or max");
                }
            }
            Condition::Schedule { between, days } => {
                if crate::runtime::parse_between(between).is_none() {
                    self.err(&format!("{path}.between"), "use HH:MM-HH:MM");
                }
                for (i, d) in days.iter().enumerate() {
                    if crate::runtime::weekday(d).is_none() {
                        self.err(&format!("{path}.days[{i}]"), "mon..sun");
                    }
                }
            }
            Condition::Event { name } => {
                if !ident_ok(name) {
                    self.err(&format!("{path}.name"), "bad event name");
                }
            }
            Condition::Fuse { all, within_ms } => {
                if all.len() < 2 || all.len() > 8 {
                    self.err(&format!("{path}.all"), "2 to 8 conditions");
                }
                if !(1.0..=600_000.0).contains(within_ms) {
                    self.err(&format!("{path}.within_ms"), "1..600000");
                }
                for (i, c) in all.iter().enumerate() {
                    self.cond(&format!("{path}.all[{i}]"), c, depth + 1);
                }
            }
            Condition::Compare { decision, evidence, within_s, conflict_when } => {
                for (k, v) in [("decision", decision), ("evidence", evidence)] {
                    if !ident_ok(v) {
                        self.err(&format!("{path}.{k}"), "bad event name");
                    }
                }
                self.dur(&format!("{path}.within_s"), *within_s, 3600.0);
                if conflict_when != "missing" && conflict_when != "present" {
                    self.err(&format!("{path}.conflict_when"), "missing or present");
                }
            }
            Condition::All(cs) | Condition::Any(cs) => {
                if cs.is_empty() || cs.len() > 16 {
                    self.err(path, "1 to 16 conditions");
                }
                for (i, c) in cs.iter().enumerate() {
                    self.cond(&format!("{path}[{i}]"), c, depth + 1);
                }
            }
            Condition::Not(c) => self.cond(&format!("{path}.not"), c, depth + 1),
        }
    }

    fn zone(&mut self, path: &str, z: &Option<String>) {
        if let Some(z) = z {
            if !self.spec.zones.contains_key(z) {
                self.err(path, format!("no zone named '{z}'"));
            }
        }
    }

    fn calibrated(&mut self, path: &str, source: &Option<String>) {
        let ok = match source {
            Some(s) => self.spec.calibration.contains_key(s),
            None => self.spec.sources.iter().all(|s| self.spec.calibration.contains_key(s)),
        };
        if !ok {
            self.err(path, "metres need calibration.px_per_m for the source");
        }
    }

    fn rule(&mut self, i: usize, r: &Rule) {
        let path = format!("rules[{i}]");
        if !ident_ok(&r.id) {
            self.err(&format!("{path}.id"), "lowercase letters, digits, - or _");
        }
        if !self.rule_ids.insert(r.id.clone()) {
            self.err(&format!("{path}.id"), "duplicate rule id");
        }
        let emit = r.emit.clone().unwrap_or_else(|| r.id.clone());
        if !ident_ok(&emit) {
            self.err(&format!("{path}.emit"), "bad event name");
        }
        self.emits.insert(emit);
        if !SEVERITIES.contains(&r.severity.as_str()) {
            self.err(&format!("{path}.severity"), "low, medium, high or critical");
        }
        self.dur(&format!("{path}.cooldown_s"), r.cooldown_s, 86_400.0);
        if let Some(rec) = &r.record {
            self.dur(&format!("{path}.record.pre_s"), rec.pre_s, 30.0);
            self.dur(&format!("{path}.record.post_s"), rec.post_s, 120.0);
        }
        if let Some(v) = &r.verify {
            if v.question.trim().is_empty() || v.question.len() > 500 {
                self.err(&format!("{path}.verify.question"), "1..500 chars");
            }
            if self.spec.budget.verify_per_day == 0 {
                self.err(&format!("{path}.verify"), "budget.verify_per_day is 0: this rule could never verify");
            }
        }
        self.cond(&format!("{path}.when"), &r.when, 0);
    }
}

fn walk<'c>(c: &'c Condition, out: &mut Vec<&'c Condition>) {
    out.push(c);
    match c {
        Condition::Fuse { all, .. } | Condition::All(all) | Condition::Any(all) => {
            for x in all {
                walk(x, out);
            }
        }
        Condition::Not(x) => walk(x, out),
        _ => {}
    }
}

/// Validate a spec. Empty means valid.
pub fn validate(spec: &AgentSpec) -> Vec<Issue> {
    let mut cx = Ctx { spec, issues: vec![], rule_ids: BTreeSet::new(), emits: BTreeSet::new() };
    if !ident_ok(&spec.agent) {
        cx.err("agent", "lowercase letters, digits, - or _ (max 64)");
    }
    if spec.version == 0 || spec.version > SPEC_VERSION {
        cx.err("version", format!("supported: 1..{SPEC_VERSION}"));
    }
    if spec.sources.is_empty() || spec.sources.len() > MAX_SOURCES {
        cx.err("sources", format!("1 to {MAX_SOURCES} sources"));
    }
    let mut seen = BTreeSet::new();
    for (i, s) in spec.sources.iter().enumerate() {
        if s.is_empty() || s.len() > 64 || !s.chars().all(|c| c.is_ascii_alphanumeric() || "-_".contains(c)) {
            cx.err(&format!("sources[{i}]"), "bad source id");
        }
        if !seen.insert(s) {
            cx.err(&format!("sources[{i}]"), "duplicate source");
        }
    }
    for (i, s) in spec.skills.iter().enumerate() {
        let base = s.split([':', '@']).next().unwrap_or("");
        if !KNOWN_SKILLS.contains(&base) {
            cx.err(&format!("skills[{i}]"), format!("unknown skill '{base}'"));
        }
    }
    for (name, z) in &spec.zones {
        let p = format!("zones.{name}");
        if !ident_ok(name) {
            cx.err(&p, "bad zone name");
        }
        if z.points.len() < 3 || z.points.len() > 64 {
            cx.err(&p, "3 to 64 points");
        }
        if z.points.iter().flatten().any(|v| !(0.0..=1.0).contains(v)) {
            cx.err(&p, "points are fractions of the frame, 0..1");
        }
        cx.source(&format!("{p}.source"), &z.source);
    }
    for (name, l) in &spec.lines {
        let p = format!("lines.{name}");
        if !ident_ok(name) {
            cx.err(&p, "bad line name");
        }
        if l.a.iter().chain(l.b.iter()).any(|v| !(0.0..=1.0).contains(v)) || l.a == l.b {
            cx.err(&p, "two different points, 0..1");
        }
        cx.source(&format!("{p}.source"), &l.source);
    }
    for (s, c) in &spec.calibration {
        if !spec.sources.contains(s) {
            cx.err(&format!("calibration.{s}"), "not in sources");
        }
        if !(c.px_per_m > 0.0 && c.px_per_m < 100_000.0) {
            cx.err(&format!("calibration.{s}.px_per_m"), "must be > 0");
        }
    }
    if let Some(tz) = &spec.timezone {
        if tz.parse::<chrono_tz::Tz>().is_err() {
            cx.err("timezone", "unknown IANA time zone");
        }
    }
    if spec.rules.is_empty() || spec.rules.len() > MAX_RULES {
        cx.err("rules", format!("1 to {MAX_RULES} rules"));
    }
    if spec.budget.max_events_per_hour == 0 || spec.budget.max_events_per_hour > 3600 {
        cx.err("budget.max_events_per_hour", "1..3600");
    }
    if spec.budget.verify_per_day > 10_000 {
        cx.err("budget.verify_per_day", "at most 10000");
    }
    for (i, r) in spec.rules.iter().enumerate() {
        cx.rule(i, r);
    }
    // Event / compare references must name something this agent emits.
    let emits = cx.emits.clone();
    for (i, r) in spec.rules.iter().enumerate() {
        let mut all = vec![];
        walk(&r.when, &mut all);
        for c in all {
            let names: Vec<&String> = match c {
                Condition::Event { name } => vec![name],
                Condition::Compare { decision, evidence, .. } => vec![decision, evidence],
                _ => vec![],
            };
            for n in names {
                if !emits.contains(n) {
                    cx.err(&format!("rules[{i}].when"), format!("no rule emits '{n}'"));
                }
                if r.emit.as_deref().unwrap_or(&r.id) == n {
                    cx.err(&format!("rules[{i}].when"), "a rule cannot trigger on its own event");
                }
            }
        }
    }
    cx.issues
}

fn need(map: &mut BTreeMap<String, BTreeSet<String>>, sources: &[String], src: &Option<String>, skill: &str) {
    let targets: Vec<String> = match src {
        Some(s) => vec![s.clone()],
        None => sources.to_vec(),
    };
    for t in targets {
        map.entry(t).or_default().insert(skill.to_string());
    }
}

/// Validate and compile. Err carries every issue at once.
pub fn compile(spec: &AgentSpec) -> Result<Plan, Vec<Issue>> {
    let issues = validate(spec);
    if !issues.is_empty() {
        return Err(issues);
    }
    let mut skills: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut classes: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut min_fps: BTreeMap<String, f64> = BTreeMap::new();
    let mut prompts: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let srcs = &spec.sources;
    let mut set_fps = |src: &Option<String>, fps: f64| {
        let targets: Vec<String> = match src {
            Some(s) => vec![s.clone()],
            None => srcs.clone(),
        };
        for t in targets {
            let e = min_fps.entry(t).or_insert(0.0);
            *e = e.max(fps);
        }
    };
    let mut add_class = |src: &Option<String>, c: &str| {
        let targets: Vec<String> = match src {
            Some(s) => vec![s.clone()],
            None => srcs.clone(),
        };
        for t in targets {
            classes.entry(t).or_default().insert(c.to_string());
        }
    };
    for r in &spec.rules {
        let mut all = vec![];
        walk(&r.when, &mut all);
        for c in all {
            match c {
                Condition::Presence { class, source, .. } | Condition::Absence { class, source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    add_class(source, class);
                    set_fps(source, 1.0);
                }
                Condition::Zone { class, zone, .. } => {
                    let src = spec.zones.get(zone).and_then(|z| z.source.clone());
                    need(&mut skills, srcs, &src, "object_detect");
                    need(&mut skills, srcs, &src, "track");
                    add_class(&src, class);
                    set_fps(&src, 2.0);
                }
                Condition::LineCross { class, line, .. } => {
                    let src = spec.lines.get(line).and_then(|l| l.source.clone());
                    need(&mut skills, srcs, &src, "object_detect");
                    need(&mut skills, srcs, &src, "track");
                    add_class(&src, class);
                    set_fps(&src, 5.0);
                }
                Condition::MissingWith { subject, required, source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    need(&mut skills, srcs, source, "track");
                    add_class(source, subject);
                    add_class(source, required);
                    set_fps(source, 2.0);
                }
                Condition::Proximity { a, b, source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    add_class(source, a);
                    add_class(source, b);
                    set_fps(source, 5.0);
                }
                Condition::Speed { class, source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    need(&mut skills, srcs, source, "track");
                    add_class(source, class);
                    set_fps(source, 5.0);
                }
                Condition::PoseState { source, .. } | Condition::PoseSequence { source, .. } => {
                    need(&mut skills, srcs, source, "pose");
                    need(&mut skills, srcs, source, "track");
                    set_fps(source, 5.0);
                }
                Condition::AudioEvent { source, class, .. } => {
                    need(&mut skills, srcs, source, "audio_onset");
                    if class.is_some() {
                        need(&mut skills, srcs, source, "audio_classify");
                    }
                }
                Condition::SensorThreshold { sensor, .. } => {
                    need(&mut skills, srcs, &Some(sensor.clone()), "sensor");
                }
                Condition::Plate { source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    need(&mut skills, srcs, source, "track");
                    need(&mut skills, srcs, source, "plate_ocr");
                    for c in ["car", "truck", "bus", "motorcycle"] {
                        add_class(source, c);
                    }
                    set_fps(source, 2.0);
                }
                Condition::Scene { prompt, source, .. } => {
                    need(&mut skills, srcs, source, "scene_embed");
                    let targets: Vec<String> = match source {
                        Some(s) => vec![s.clone()],
                        None => srcs.clone(),
                    };
                    for t in targets {
                        prompts.entry(t).or_default().insert(prompt.clone());
                    }
                    set_fps(source, 0.5);
                }
                Condition::CountRate { class, source, .. } => {
                    need(&mut skills, srcs, source, "object_detect");
                    need(&mut skills, srcs, source, "track");
                    add_class(source, class);
                    set_fps(source, 2.0);
                }
                _ => {}
            }
        }
    }
    for s in &spec.skills {
        let base = s.split([':', '@']).next().unwrap_or("").to_string();
        for src in srcs {
            skills.entry(src.clone()).or_default().insert(base.clone());
        }
    }
    for (src, cs) in &classes {
        if cs.iter().any(|c| !COCO.contains(&c.as_str())) {
            skills.entry(src.clone()).or_default().insert("open_vocab".into());
        }
    }
    let uses_cloud = spec.budget.verify_per_day > 0 && spec.rules.iter().any(|r| r.verify.is_some());
    let mut plan = Plan {
        plan_version: PLAN_VERSION,
        hash: String::new(),
        spec: spec.clone(),
        skills,
        classes,
        min_fps,
        uses_cloud,
        prompts,
    };
    plan.hash = plan_hash(&plan);
    Ok(plan)
}

/// sha256 of the canonical plan without its hash field.
pub fn plan_hash(plan: &Plan) -> String {
    let mut p = plan.clone();
    p.hash.clear();
    let bytes = serde_json::to_vec(&p).expect("plan serialises");
    let mut h = Sha256::new();
    h.update(&bytes);
    h.finalize().iter().map(|b| format!("{b:02x}")).collect()
}

/// Check a plan received over the wire before running it.
pub fn verify_plan(plan: &Plan) -> Result<(), Vec<Issue>> {
    if plan.plan_version != PLAN_VERSION {
        return Err(vec![Issue { path: "plan_version".into(), message: "unsupported plan version".into() }]);
    }
    if plan_hash(plan) != plan.hash {
        return Err(vec![Issue { path: "hash".into(), message: "plan hash does not match its content".into() }]);
    }
    let issues = validate(&plan.spec);
    if issues.is_empty() {
        Ok(())
    } else {
        Err(issues)
    }
}
