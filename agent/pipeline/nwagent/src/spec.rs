//! The agent spec: what a user (or the controller chat) writes.
//!
//! YAML or JSON. Structured conditions rather than a free-text expression
//! language, so a spec written by a model is checked field by field and a
//! typo is an error with a path, not a silently different rule.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

pub const SPEC_VERSION: u32 = 1;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct AgentSpec {
    /// Short identifier: lowercase letters, digits, dashes.
    pub agent: String,
    #[serde(default = "one")]
    pub version: u32,
    #[serde(default)]
    pub description: Option<String>,
    /// Source ids (camera / microphone / sensor ids from the backend).
    pub sources: Vec<String>,
    /// Optional; derived from the rules when omitted.
    #[serde(default)]
    pub skills: Vec<String>,
    /// Named polygons, points normalised 0..1, per source or for all.
    #[serde(default)]
    pub zones: BTreeMap<String, Zone>,
    /// Named counting lines, points normalised 0..1.
    #[serde(default)]
    pub lines: BTreeMap<String, Line>,
    /// Pixels per metre per source (for proximity / speed in metres).
    #[serde(default)]
    pub calibration: BTreeMap<String, Calibration>,
    pub rules: Vec<Rule>,
    #[serde(default)]
    pub budget: Budget,
    /// IANA time zone for `schedule` conditions.
    #[serde(default)]
    pub timezone: Option<String>,
}

fn one() -> u32 {
    1
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Zone {
    #[serde(default)]
    pub source: Option<String>,
    pub points: Vec<[f64; 2]>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Line {
    #[serde(default)]
    pub source: Option<String>,
    pub a: [f64; 2],
    pub b: [f64; 2],
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Calibration {
    pub px_per_m: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Budget {
    /// Cloud verification calls a day (0 = never call cloud AI).
    #[serde(default)]
    pub verify_per_day: u32,
    /// Emissions per hour before the agent mutes itself (runaway guard).
    #[serde(default = "default_max_per_hour")]
    pub max_events_per_hour: u32,
}

fn default_max_per_hour() -> u32 {
    120
}

impl Default for Budget {
    fn default() -> Self {
        Budget { verify_per_day: 0, max_events_per_hour: default_max_per_hour() }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Rule {
    pub id: String,
    pub when: Condition,
    /// Event type to emit; defaults to the rule id.
    #[serde(default)]
    pub emit: Option<String>,
    #[serde(default = "default_severity")]
    pub severity: String,
    #[serde(default)]
    pub record: Option<Record>,
    #[serde(default)]
    pub verify: Option<Verify>,
    #[serde(default = "default_cooldown")]
    pub cooldown_s: f64,
    /// Where the event goes once emitted (alert routing stays in the backend).
    #[serde(default)]
    pub route: Option<String>,
}

fn default_severity() -> String {
    "medium".into()
}
fn default_cooldown() -> f64 {
    30.0
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Record {
    #[serde(default = "five")]
    pub pre_s: f64,
    #[serde(default = "ten")]
    pub post_s: f64,
}
fn five() -> f64 {
    5.0
}
fn ten() -> f64 {
    10.0
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct Verify {
    pub question: String,
    /// Only ask when the local confidence is below this (grey band).
    #[serde(default)]
    pub below_confidence: Option<f64>,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ZoneEvent {
    Enter,
    Exit,
    Dwell,
    Occupancy,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Direction {
    In,
    Out,
    Any,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub enum Op {
    #[serde(rename = ">")]
    Gt,
    #[serde(rename = ">=")]
    Ge,
    #[serde(rename = "<")]
    Lt,
    #[serde(rename = "<=")]
    Le,
    #[serde(rename = "==")]
    Eq,
    #[serde(rename = "!=")]
    Ne,
}

impl Op {
    pub fn test(self, a: f64, b: f64) -> bool {
        match self {
            Op::Gt => a > b,
            Op::Ge => a >= b,
            Op::Lt => a < b,
            Op::Le => a <= b,
            Op::Eq => (a - b).abs() < 1e-9,
            Op::Ne => (a - b).abs() >= 1e-9,
        }
    }
}

/// One condition. Exactly one key per object, e.g. `{presence: {class: person}}`.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Condition {
    /// A class is in view (optionally inside a zone) for `for_s`.
    Presence {
        class: String,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        zone: Option<String>,
        #[serde(default = "one_usize")]
        min_count: usize,
        #[serde(default)]
        for_s: f64,
    },
    /// A class is NOT in view for `for_s`.
    Absence {
        class: String,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        zone: Option<String>,
        for_s: f64,
    },
    /// Zone enter / exit / dwell / occupancy.
    Zone {
        zone: String,
        class: String,
        event: ZoneEvent,
        #[serde(default)]
        seconds: f64,
        #[serde(default)]
        min_count: Option<usize>,
    },
    /// Directional line crossings; fires per crossing, or when `count`
    /// crossings happen within `window_s`.
    LineCross {
        line: String,
        class: String,
        #[serde(default = "any_dir")]
        direction: Direction,
        #[serde(default = "one_usize")]
        count: usize,
        #[serde(default = "default_window")]
        window_s: f64,
    },
    /// A tracked subject without a required item overlapping it (PPE).
    MissingWith {
        subject: String,
        required: String,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        zone: Option<String>,
        #[serde(default)]
        for_s: f64,
    },
    /// Two classes closer than a distance (pixels, or metres with calibration).
    Proximity {
        a: String,
        b: String,
        #[serde(default)]
        max_m: Option<f64>,
        #[serde(default)]
        max_px: Option<f64>,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        for_s: f64,
    },
    /// A tracked class moving faster than a speed.
    Speed {
        class: String,
        #[serde(default)]
        min_m_s: Option<f64>,
        #[serde(default)]
        min_px_s: Option<f64>,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        for_s: f64,
    },
    /// A pose label held for `for_s`.
    PoseState {
        state: String,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        for_s: f64,
    },
    /// Pose labels in order within `within_s` on one track.
    PoseSequence {
        steps: Vec<String>,
        within_s: f64,
        #[serde(default)]
        source: Option<String>,
    },
    /// An audio onset or class.
    AudioEvent {
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        class: Option<String>,
        #[serde(default)]
        min_score: Option<f64>,
        #[serde(default)]
        min_db: Option<f64>,
        #[serde(default)]
        onset: bool,
    },
    /// A sensor value against a threshold for `for_s`.
    SensorThreshold {
        sensor: String,
        #[serde(default = "value_key")]
        key: String,
        op: Op,
        value: f64,
        #[serde(default)]
        for_s: f64,
    },
    /// New tracks of a class per window (units an hour, trucks in...).
    CountRate {
        class: String,
        window_s: f64,
        #[serde(default)]
        min: Option<usize>,
        #[serde(default)]
        max: Option<usize>,
        #[serde(default)]
        source: Option<String>,
    },
    /// A licence plate read on a vehicle (plate_ocr): on the list
    /// (watchlist), off the list (not allowed), or any plate. Fires once per
    /// plate per `repeat_s`.
    Plate {
        #[serde(default)]
        list: Vec<String>,
        #[serde(default = "plate_mode")]
        mode: PlateMode,
        #[serde(default)]
        source: Option<String>,
        #[serde(default = "plate_repeat")]
        repeat_s: f64,
    },
    /// The scene matches a text prompt (scene_embed: image/text embedding
    /// similarity), held for `for_s`.
    Scene {
        prompt: String,
        #[serde(default = "scene_min")]
        min_score: f64,
        #[serde(default)]
        source: Option<String>,
        #[serde(default)]
        for_s: f64,
    },
    /// Local time window.
    Schedule {
        between: String,
        #[serde(default)]
        days: Vec<String>,
    },
    /// An event emitted by another rule (or another agent on this node).
    Event {
        name: String,
    },
    /// All of these true within `within_ms` of each other (across sources).
    Fuse {
        all: Vec<Condition>,
        within_ms: f64,
    },
    /// Decision vs evidence: fires on conflict.
    Compare {
        decision: String,
        evidence: String,
        within_s: f64,
        /// `missing`: decision without evidence; `present`: evidence
        /// contradicting a decision of "no".
        #[serde(default = "missing")]
        conflict_when: String,
    },
    All(Vec<Condition>),
    Any(Vec<Condition>),
    Not(Box<Condition>),
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum PlateMode {
    OnList,
    OffList,
    Any,
}

fn plate_mode() -> PlateMode {
    PlateMode::OnList
}

fn plate_repeat() -> f64 {
    300.0
}

fn scene_min() -> f64 {
    0.25
}

/// Plates compare as upper-case letters and digits only.
pub fn normalise_plate(s: &str) -> String {
    s.chars().filter(|c| c.is_ascii_alphanumeric()).map(|c| c.to_ascii_uppercase()).collect()
}

fn one_usize() -> usize {
    1
}
fn any_dir() -> Direction {
    Direction::Any
}
fn default_window() -> f64 {
    60.0
}
fn value_key() -> String {
    "value".into()
}
fn missing() -> String {
    "missing".into()
}

impl AgentSpec {
    /// YAML goes through a JSON value first: serde_yaml maps externally
    /// tagged enums to YAML tags (`!presence`), while specs (and the model
    /// writing them) use plain one-key maps (`presence: {...}`).
    pub fn from_yaml(text: &str) -> Result<Self, String> {
        let value: serde_json::Value = serde_yaml::from_str(text).map_err(|e| format!("spec: {e}"))?;
        serde_json::from_value(value).map_err(|e| format!("spec: {e}"))
    }

    pub fn from_json(text: &str) -> Result<Self, String> {
        serde_json::from_str(text).map_err(|e| format!("spec: {e}"))
    }

    /// YAML is a superset of JSON, so one parser takes both.
    pub fn parse(text: &str) -> Result<Self, String> {
        if text.len() > 256 * 1024 {
            return Err("spec: larger than 256 KiB".into());
        }
        Self::from_yaml(text)
    }
}
