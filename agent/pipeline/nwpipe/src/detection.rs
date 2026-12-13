//! YOLO detect + pose on nwframe's shared engine, and the drop / emit /
//! escalate decision (`yolo_detector.py`, `pose_detector.py`).

use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};

use nwframe::detect::{self, Engine, POSE_LABELS, POSE_ROW};
use nwframe::track::{Anchor, PolygonZone};

use crate::config::Config;
use crate::models::{edge_only, BoundingBox, CameraConfig, DetectedEvent, Zone};

pub const YOLO_SCORE_THRESHOLD: f32 = 0.25;

pub const COCO_CLASSES: [&str; 80] = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat",
    "traffic light", "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat",
    "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra", "giraffe", "backpack",
    "umbrella", "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball",
    "kite", "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator",
    "book", "clock", "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
];

pub fn coco_to_event(class: &str) -> Option<&'static str> {
    Some(match class {
        "person" => "person",
        "car" | "truck" | "bus" | "motorcycle" => "vehicle",
        "dog" | "cat" | "bird" | "horse" => "animal",
        _ => return None,
    })
}

const FASTPATH: [&str; 4] = ["person", "vehicle", "animal", "intrusion"];

#[derive(Clone, Debug, PartialEq)]
pub struct Detection {
    pub coco_class: String,
    pub confidence: f64,
    pub bbox: BoundingBox,
}

#[derive(Clone, Debug)]
pub struct Pose {
    pub bbox: BoundingBox,
    pub label: &'static str,
    pub lying: bool,
}

/// One model shared by every camera (requests batch inside the engine).
pub struct Model {
    engine: Engine,
    pose: bool,
    kp_conf: f32,
}

impl Model {
    pub fn open_detect(cfg: &Config) -> Result<Model, String> {
        let path = cfg.model_file(&cfg.yolo_model_path);
        let s = cfg.yolo_input_size;
        let engine = Engine::open(&path, Some((s, s)), cfg.yolo_max_batch, &cfg.inference_provider)?;
        if engine.out_shape.last() != Some(&6) {
            return Err(format!("detect model output {:?} is not (N, K, 6)", engine.out_shape));
        }
        log::info!("YOLO model loaded from {path} ({}, batch {})", engine.provider, engine.max_batch);
        Ok(Model { engine, pose: false, kp_conf: cfg.pose_keypoint_confidence })
    }

    pub fn open_pose(cfg: &Config) -> Result<Model, String> {
        let path = cfg.model_file(&cfg.pose_model_path);
        let s = cfg.pose_input_size;
        let engine = Engine::open(&path, Some((s, s)), cfg.yolo_max_batch, &cfg.inference_provider)?;
        if engine.out_shape.len() != 3 || engine.out_shape[1] != POSE_ROW as i64 {
            return Err(format!("pose model output {:?} is not (N, 56, anchors)", engine.out_shape));
        }
        log::info!("pose model loaded from {path} ({})", engine.provider);
        Ok(Model { engine, pose: true, kp_conf: cfg.pose_keypoint_confidence })
    }

    fn run(&self, frame: &[u8], w: usize, h: usize) -> Result<(Vec<f32>, detect::Letterbox), String> {
        let size = self.engine.size;
        let mut input = vec![0f32; 3 * size * size];
        let lb = detect::preprocess(frame, w, h, size, &mut input);
        Ok((self.engine.infer(input)?, lb))
    }

    /// Blocking: call from a blocking thread.
    pub fn detect(&self, frame: &[u8], w: usize, h: usize) -> Result<Vec<Detection>, String> {
        let (out, lb) = self.run(frame, w, h)?;
        Ok(detect::decode_detections(&out, &lb, w, h, YOLO_SCORE_THRESHOLD)
            .into_iter()
            .map(|r| {
                let c = r[5] as i64;
                let name = if (0..80).contains(&c) { COCO_CLASSES[c as usize] } else { "unknown" };
                Detection {
                    coco_class: name.to_string(),
                    confidence: r[4] as f64,
                    bbox: BoundingBox::new(r[0] as i64, r[1] as i64, r[2] as i64, r[3] as i64, name),
                }
            })
            .collect())
    }

    pub fn poses(&self, frame: &[u8], w: usize, h: usize) -> Result<Vec<Pose>, String> {
        debug_assert!(self.pose);
        let (out, lb) = self.run(frame, w, h)?;
        let n_anchor = self.engine.out_shape[2] as usize;
        Ok(detect::decode_poses(&out, n_anchor, &lb, w, h, YOLO_SCORE_THRESHOLD, 0.45)
            .into_iter()
            .map(|r| {
                let k = &r[5..];
                let (x1, y1, x2, y2) = (r[0] as i64, r[1] as i64, r[2] as i64, r[3] as i64);
                Pose {
                    bbox: BoundingBox::new(x1, y1, x2, y2, "person"),
                    label: POSE_LABELS[detect::classify_pose(k, self.kp_conf)],
                    lying: detect::is_lying(x1, y1, x2, y2, k, self.kp_conf),
                }
            })
            .collect())
    }
}

/// Polygon zones, built once per distinct shape (box-centre membership).
#[derive(Default)]
pub struct ZoneCache {
    zones: Mutex<HashMap<String, Arc<PolygonZone>>>,
}

impl ZoneCache {
    fn get(&self, z: &Zone) -> Option<Arc<PolygonZone>> {
        if z.points.len() < 3 {
            return None;
        }
        let key = format!("{:?}", z.points);
        let mut m = self.zones.lock().unwrap();
        if let Some(p) = m.get(&key) {
            return Some(p.clone());
        }
        let p = Arc::new(PolygonZone::new(&z.points, vec![Anchor::Center]).ok()?);
        m.insert(key, p.clone());
        Some(p)
    }

    pub fn containing(&self, b: &BoundingBox, zones: &[Zone]) -> Option<String> {
        for z in zones {
            if let Some(pz) = self.get(z) {
                if pz.trigger(&[b.xyxy()])[0] {
                    return Some(z.name.clone().unwrap_or_else(|| "unnamed".into()));
                }
            }
        }
        None
    }
}

/// Zone whose polygon holds the box centre (ray casting), for step sequences.
pub fn zone_for_bbox(b: &BoundingBox, zones: &[Zone]) -> Option<String> {
    let (cx, cy) = b.centre();
    zones
        .iter()
        .find(|z| z.points.len() >= 3 && nwframe::track::point_in_polygon(cx, cy, &z.points))
        .and_then(|z| z.name.clone())
}

#[derive(Debug, PartialEq)]
pub enum Decision {
    Drop,
    Escalate,
    Emit(Vec<DetectedEvent>),
}

type Candidate<'a> = (&'static str, &'a Detection, Option<String>);

pub fn map_detections<'a>(dets: &'a [Detection], c: &CameraConfig, zones: &[Zone], cache: &ZoneCache) -> Vec<Candidate<'a>> {
    let intrusion = c.enabled("intrusion");
    let mut out = Vec::new();
    for d in dets {
        let Some(t) = coco_to_event(&d.coco_class) else { continue };
        if t == "person" {
            if let Some(z) = cache.containing(&d.bbox, zones) {
                if intrusion {
                    out.push(("intrusion", d, Some(z)));
                    continue;
                }
            }
        }
        out.push((t, d, None));
    }
    out
}

pub fn decide(dets: &[Detection], c: &CameraConfig, zones: &[Zone], cache: &ZoneCache, fastpath: f64, floor: f64) -> Decision {
    let enabled: Vec<&str> = c.enabled_events.iter().map(String::as_str).filter(|e| !edge_only(e)).collect();
    if !enabled.iter().all(|e| FASTPATH.contains(e)) {
        return Decision::Escalate;
    }
    let cands: Vec<Candidate> = map_detections(dets, c, zones, cache).into_iter().filter(|x| enabled.contains(&x.0)).collect();
    if cands.is_empty() {
        return Decision::Drop;
    }
    let best = cands.iter().map(|x| x.1.confidence).fold(f64::MIN, f64::max);
    if best < floor {
        return Decision::Drop;
    }
    if best < fastpath {
        return Decision::Escalate;
    }
    let q: Vec<Candidate> = cands.into_iter().filter(|x| x.1.confidence >= fastpath).collect();
    Decision::Emit(build_events(&q))
}

fn boxes(group: &[&Candidate]) -> Vec<BoundingBox> {
    group.iter().map(|x| BoundingBox { label: x.1.coco_class.clone(), ..x.1.bbox.clone() }).collect()
}

fn build_events(q: &[Candidate]) -> Vec<DetectedEvent> {
    let mut events = Vec::new();
    for t in ["person", "vehicle", "animal"] {
        let g: Vec<&Candidate> = q.iter().filter(|x| x.0 == t).collect();
        if g.is_empty() {
            continue;
        }
        events.push(DetectedEvent {
            event_type: t.into(),
            confidence: g.iter().map(|x| x.1.confidence).fold(f64::MIN, f64::max),
            severity: "low".into(),
            description: format!("{} {t} detected", g.len()),
            bounding_boxes: boxes(&g),
            zone: None,
            ai_model: Some("yolo26n".into()),
        });
    }
    // Zones in first-seen order, as Python's dict.
    let mut order: Vec<String> = Vec::new();
    let mut by_zone: BTreeMap<String, Vec<&Candidate>> = BTreeMap::new();
    for x in q.iter().filter(|x| x.0 == "intrusion") {
        let z = x.2.clone().unwrap_or_default();
        if !by_zone.contains_key(&z) {
            order.push(z.clone());
        }
        by_zone.entry(z).or_default().push(x);
    }
    for z in order {
        let g = &by_zone[&z];
        let description = if g.len() == 1 { format!("Person detected in {z} zone") } else { format!("{} people detected in {z} zone", g.len()) };
        events.push(DetectedEvent {
            event_type: "intrusion".into(),
            confidence: g.iter().map(|x| x.1.confidence).fold(f64::MIN, f64::max),
            severity: "medium".into(),
            description,
            bounding_boxes: boxes(g),
            zone: Some(z),
            ai_model: Some("yolo26n".into()),
        });
    }
    events
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::models::scale_zones;
    use serde_json::json;

    fn cam(events: &[&str]) -> CameraConfig {
        CameraConfig::from_assignment(&json!({
            "camera_id": "c", "org_id": "o", "ingest_mode": "rtsp_pull", "enabled_events": events,
            "detection_zones": [{"name": "yard", "points": [[0, 0], [100, 0], [100, 100], [0, 100]]}],
        }))
        .unwrap()
    }

    fn det(class: &str, conf: f64, x: i64) -> Detection {
        Detection { coco_class: class.into(), confidence: conf, bbox: BoundingBox::new(x, 10, x + 20, 50, class) }
    }

    #[test]
    fn decisions() {
        let cache = ZoneCache::default();
        let c = cam(&["person", "vehicle", "intrusion"]);
        let z = scale_zones(&c.detection_zones, 1280, 720);
        assert_eq!(decide(&[], &c, &z, &cache, 0.75, 0.35), Decision::Drop);
        assert_eq!(decide(&[det("chair", 0.9, 200)], &c, &z, &cache, 0.75, 0.35), Decision::Drop);
        assert_eq!(decide(&[det("person", 0.2, 200)], &c, &z, &cache, 0.75, 0.35), Decision::Drop);
        assert_eq!(decide(&[det("person", 0.5, 200)], &c, &z, &cache, 0.75, 0.35), Decision::Escalate);
        let Decision::Emit(ev) = decide(&[det("person", 0.9, 200), det("car", 0.8, 300), det("person", 0.95, 10), det("person", 0.8, 20)], &c, &z, &cache, 0.75, 0.35) else { panic!() };
        assert_eq!(ev.len(), 3);
        assert_eq!(ev[0].description, "1 person detected");
        assert_eq!(ev[1].event_type, "vehicle");
        assert_eq!(ev[2].event_type, "intrusion");
        assert_eq!(ev[2].description, "2 people detected in yard zone");
        assert_eq!(ev[2].confidence, 0.95);
        // Any non-fast-path type escalates.
        assert_eq!(decide(&[], &cam(&["person", "loitering"]), &z, &cache, 0.75, 0.35), Decision::Escalate);
        // Edge-only types don't block the fast path.
        assert_eq!(decide(&[], &cam(&["person", "person_down"]), &z, &cache, 0.75, 0.35), Decision::Drop);
    }

    #[test]
    fn person_in_zone_without_intrusion_is_a_person() {
        let cache = ZoneCache::default();
        let c = cam(&["person"]);
        let z = scale_zones(&c.detection_zones, 1280, 720);
        let Decision::Emit(ev) = decide(&[det("person", 0.9, 10)], &c, &z, &cache, 0.75, 0.35) else { panic!() };
        assert_eq!(ev[0].event_type, "person");
    }
}
