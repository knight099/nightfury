//! Camera config and event types (`models.py`).

use serde::{Deserialize, Serialize};
use serde_json::Value;

/// Produced on the box from pose/counting, never by YOLO's gate or a vision model.
pub const EDGE_ONLY_EVENT_TYPES: [&str; 3] = ["person_down", "crowd_spike", "occupancy_count"];

pub fn edge_only(t: &str) -> bool {
    EDGE_ONLY_EVENT_TYPES.contains(&t)
}

fn default_events() -> Vec<String> {
    vec!["person".into(), "vehicle".into(), "intrusion".into()]
}
fn medium() -> String {
    "medium".into()
}
fn utc() -> String {
    "UTC".into()
}
fn one() -> f64 {
    1.0
}
fn five() -> f64 {
    5.0
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq)]
pub struct CameraConfig {
    pub camera_id: String,
    pub org_id: String,
    #[serde(default)]
    pub name: String,
    pub ingest_mode: String,
    #[serde(default, deserialize_with = "null_string")]
    pub site_id: String,
    #[serde(default, deserialize_with = "null_string")]
    pub site_name: String,
    #[serde(default)]
    pub rtsp_url: Option<String>,
    #[serde(default)]
    pub stream_key: Option<String>,
    #[serde(default = "default_events")]
    pub enabled_events: Vec<String>,
    #[serde(default)]
    pub detection_zones: Vec<Value>,
    #[serde(default)]
    pub step_sequence: Vec<Value>,
    #[serde(default)]
    pub counting_lines: Vec<Value>,
    #[serde(default = "medium")]
    pub sensitivity: String,
    #[serde(default = "utc")]
    pub timezone: String,
    #[serde(default = "one")]
    pub idle_fps: f64,
    #[serde(default = "five")]
    pub active_fps: f64,
    #[serde(default)]
    pub reid: bool,
}

fn null_string<'de, D: serde::Deserializer<'de>>(d: D) -> Result<String, D::Error> {
    Ok(Option::<String>::deserialize(d)?.unwrap_or_default())
}

impl CameraConfig {
    pub fn from_assignment(v: &Value) -> Result<CameraConfig, String> {
        serde_json::from_value(v.clone()).map_err(|e| e.to_string())
    }

    pub fn enabled(&self, t: &str) -> bool {
        self.enabled_events.iter().any(|e| e == t)
    }

    /// What must restart the stream when it changes.
    pub fn stream_signature(&self) -> String {
        format!("{}|{:?}|{:?}|{}|{}", self.ingest_mode, self.rtsp_url, self.stream_key, self.idle_fps, self.active_fps)
    }
}

/// A zone in frame pixels.
#[derive(Clone, Debug)]
pub struct Zone {
    pub name: Option<String>,
    pub points: Vec<(f64, f64)>,
    pub max_people: Option<f64>,
}

fn point_list(v: &Value) -> Vec<(f64, f64)> {
    v.as_array()
        .map(|a| {
            a.iter()
                .filter_map(|p| {
                    let p = p.as_array()?;
                    Some((p.first()?.as_f64()?, p.get(1)?.as_f64()?))
                })
                .collect()
        })
        .unwrap_or_default()
}

/// Zones in pixels for a frame of this size (`models.scale_zones`): a zone
/// whose every coordinate is within 0-1 is taken as fractional and scaled.
pub fn scale_zones(zones: &[Value], width: usize, height: usize) -> Vec<Zone> {
    zones
        .iter()
        .map(|z| {
            let raw = z.get("points").cloned().unwrap_or(Value::Null);
            let mut pts = point_list(&raw);
            let fractional = !pts.is_empty() && pts.iter().all(|p| (0.0..=1.0).contains(&p.0) && (0.0..=1.0).contains(&p.1));
            if fractional {
                pts = pts.into_iter().map(|(x, y)| (x * width as f64, y * height as f64)).collect();
            }
            Zone {
                name: z.get("name").and_then(|n| n.as_str()).map(str::to_string),
                points: pts,
                max_people: z.get("max_people").and_then(|m| if m.is_boolean() { None } else { m.as_f64() }),
            }
        })
        .collect()
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct BoundingBox {
    pub x1: i64,
    pub y1: i64,
    pub x2: i64,
    pub y2: i64,
    pub label: String,
}

impl BoundingBox {
    pub fn new(x1: i64, y1: i64, x2: i64, y2: i64, label: &str) -> BoundingBox {
        BoundingBox { x1, y1, x2, y2, label: label.to_string() }
    }
    pub fn centre(&self) -> (f64, f64) {
        ((self.x1 + self.x2) as f64 / 2.0, (self.y1 + self.y2) as f64 / 2.0)
    }
    pub fn xyxy(&self) -> [f64; 4] {
        [self.x1 as f64, self.y1 as f64, self.x2 as f64, self.y2 as f64]
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct DetectedEvent {
    pub event_type: String,
    pub confidence: f64,
    pub severity: String,
    pub description: String,
    pub bounding_boxes: Vec<BoundingBox>,
    pub zone: Option<String>,
    pub ai_model: Option<String>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn assignment_defaults() {
        let c = CameraConfig::from_assignment(&json!({"camera_id": "c", "org_id": "o", "ingest_mode": "rtsp_pull", "site_id": null})).unwrap();
        assert_eq!(c.enabled_events, vec!["person", "vehicle", "intrusion"]);
        assert_eq!(c.timezone, "UTC");
        assert_eq!(c.site_id, "");
        assert!(!c.reid);
    }

    #[test]
    fn fractional_zones_scale() {
        let z = scale_zones(&[json!({"name": "a", "points": [[0.5, 0.5], [1, 0], [0, 1]]}), json!({"name": "b", "points": [[10, 10], [20, 10], [20, 20]]})], 100, 50);
        assert_eq!(z[0].points[0], (50.0, 25.0));
        assert_eq!(z[1].points[0], (10.0, 10.0));
    }
}
