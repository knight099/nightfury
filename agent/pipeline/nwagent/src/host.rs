//! The node side: the plans the backend placed on a box, each run by an
//! Engine over that box's observations. nwpipe uses it natively, the Python
//! pipeline through `nwagent.Host`.
//!
//! Assignments carry `agents: [{id, status, revision, plan}]`. A plan is
//! re-checked here (version and hash) before it runs; a bad one is reported
//! as `error`, never run. Cameras feed one frame observation per analysed
//! sample; the supervisor ticks every engine once a second so absence and
//! schedule rules fire with no frames. Emissions go to the outbox through the
//! first camera of the emission that runs on this box.

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Mutex;

use crate::compile::{verify_plan, Plan};
use crate::runtime::{Detection, Emission, Engine, Observation, Payload};
use serde_json::{json, Value};

pub struct Running {
    pub id: String,
    pub plan_hash: String,
    pub status: String,
    engine: Engine,
    emitted: u64,
}

#[derive(Default)]
struct State {
    running: BTreeMap<String, Running>,
    errors: BTreeMap<String, (String, String)>, // id -> (plan hash, error)
    /// Emissions from ticks, waiting for their camera's next loop turn.
    pending: HashMap<String, Vec<(String, Emission)>>,
}

#[derive(Default)]
pub struct AgentHost {
    state: Mutex<State>,
}

/// The union of what running agents need from one source.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Demand {
    pub skills: BTreeSet<String>,
    pub classes: BTreeSet<String>,
    pub prompts: BTreeSet<String>,
    pub min_fps: f64,
    pub verify: bool,
    /// Longest evidence window (pre + post seconds) a rule with `record` asks for.
    pub record_s: f64,
}

impl Demand {
    pub fn has(&self, skill: &str) -> bool {
        self.skills.contains(skill)
    }

    /// Classes outside COCO (the open-vocabulary detector's job).
    pub fn open_classes(&self) -> Vec<String> {
        self.classes.iter().filter(|c| !crate::compile::COCO.contains(&c.as_str())).cloned().collect()
    }

    /// Sampling rates: the camera's own, raised to what the agents need.
    pub fn rates(&self, idle_fps: f64, active_fps: f64) -> (f64, f64) {
        let idle = idle_fps.max(self.min_fps.min(30.0));
        (idle, active_fps.max(idle))
    }
}

/// What the camera worker packages for one emission.
pub struct AgentEvent {
    pub agent_id: String,
    pub emission: Emission,
}

impl AgentEvent {
    pub fn metadata(&self) -> Value {
        json!({
            "agent_spec_id": self.agent_id,
            "agent_name": self.emission.agent,
            "rule_id": self.emission.rule_id,
            "plan_hash": self.emission.plan_hash,
            "sources": self.emission.sources,
            "track_ids": self.emission.track_ids,
            "verify": self.emission.verify,
            "route": self.emission.route,
            "texts": self.emission.texts,
        })
    }
}

impl AgentHost {
    pub fn new() -> AgentHost {
        AgentHost::default()
    }

    /// Bring the running set in line with the backend's list. Unchanged plans
    /// keep their engine (and its state); new or changed ones start fresh.
    /// Returns (started, stopped) ids.
    pub fn sync(&self, agents: &[Value]) -> (Vec<String>, Vec<String>) {
        let mut started = Vec::new();
        let mut st = self.state.lock().unwrap();
        let mut keep = BTreeMap::new();
        let mut errors = BTreeMap::new();
        for a in agents.iter().take(200) {
            let Some(id) = a.get("id").and_then(Value::as_str).map(str::to_string) else { continue };
            let status = a.get("status").and_then(Value::as_str).unwrap_or("shadow").to_string();
            let plan_v = a.get("plan").cloned().unwrap_or(Value::Null);
            let hash = plan_v.get("hash").and_then(Value::as_str).unwrap_or("").to_string();
            if let Some(mut r) = st.running.remove(&id) {
                if r.plan_hash == hash {
                    r.status = status;
                    keep.insert(id, r);
                    continue;
                }
            }
            let plan: Plan = match serde_json::from_value(plan_v) {
                Ok(p) => p,
                Err(e) => {
                    errors.insert(id, (hash, format!("plan does not parse: {e}")));
                    continue;
                }
            };
            if let Err(issues) = verify_plan(&plan) {
                let msg = issues.iter().map(|i| format!("{}: {}", i.path, i.message)).collect::<Vec<_>>().join("; ");
                errors.insert(id, (hash, msg));
                continue;
            }
            started.push(id.clone());
            keep.insert(id.clone(), Running { id, plan_hash: hash, status, engine: Engine::new(plan), emitted: 0 });
        }
        let stopped: Vec<String> = st.running.keys().filter(|id| !keep.contains_key(*id)).cloned().collect();
        st.running = keep;
        st.errors = errors;
        let live: Vec<String> = st.running.keys().cloned().collect();
        for q in st.pending.values_mut() {
            q.retain(|(id, _)| live.contains(id));
        }
        (started, stopped)
    }

    /// What every running agent together needs from one source: the
    /// demand scheduler runs only these skills and samples at least this fast.
    pub fn demand(&self, source: &str) -> Demand {
        let st = self.state.lock().unwrap();
        let mut d = Demand::default();
        for r in st.running.values() {
            let p = r.engine.plan();
            if let Some(s) = p.skills.get(source) {
                d.skills.extend(s.iter().cloned());
            }
            if let Some(c) = p.classes.get(source) {
                d.classes.extend(c.iter().cloned());
            }
            if let Some(f) = p.min_fps.get(source) {
                d.min_fps = d.min_fps.max(*f);
            }
            if let Some(ps) = p.prompts.get(source) {
                d.prompts.extend(ps.iter().cloned());
            }
            d.verify |= p.uses_cloud;
            if p.spec.sources.iter().any(|s| s == source) {
                for r in &p.spec.rules {
                    if let Some(rec) = &r.record {
                        d.record_s = d.record_s.max(rec.pre_s + rec.post_s);
                    }
                }
            }
        }
        d
    }

    /// Every source some running agent reads.
    pub fn sources(&self) -> BTreeSet<String> {
        let st = self.state.lock().unwrap();
        st.running.values().flat_map(|r| r.engine.plan().skills.keys().cloned().collect::<Vec<_>>()).collect()
    }

    /// Whether any running agent reads this source.
    pub fn wants(&self, source: &str) -> bool {
        let st = self.state.lock().unwrap();
        st.running.values().any(|r| r.engine.plan().skills.contains_key(source))
    }

    pub fn is_empty(&self) -> bool {
        self.state.lock().unwrap().running.is_empty()
    }

    /// Feed one observation to every agent that reads its source.
    pub fn observe(&self, obs: &Observation) -> Vec<AgentEvent> {
        let mut st = self.state.lock().unwrap();
        let mut out = Vec::new();
        for r in st.running.values_mut() {
            if !r.engine.plan().skills.contains_key(&obs.source) {
                continue;
            }
            for e in r.engine.observe(obs.clone()) {
                r.emitted += 1;
                out.push(AgentEvent { agent_id: r.id.clone(), emission: e });
            }
        }
        out
    }

    /// Time-driven rules. `route` maps an emission to the camera that will
    /// package it (the first of its sources running here).
    /// Returns the emissions no camera here could take, as (agent id, rule id).
    pub fn tick(&self, now_ms: i64, route: impl Fn(&[String]) -> Option<String>) -> Vec<(String, String)> {
        let mut unrouted = Vec::new();
        let mut st = self.state.lock().unwrap();
        let mut queued = Vec::new();
        for r in st.running.values_mut() {
            for e in r.engine.tick(now_ms) {
                r.emitted += 1;
                let sources = if e.sources.is_empty() { r.engine.plan().spec.sources.clone() } else { e.sources.clone() };
                match route(&sources).or_else(|| route(&r.engine.plan().spec.sources)) {
                    Some(cam) => queued.push((cam, r.id.clone(), e)),
                    None => unrouted.push((r.id.clone(), e.rule_id.clone())),
                }
            }
        }
        for (cam, id, e) in queued {
            let q = st.pending.entry(cam).or_default();
            q.push((id, e));
            if q.len() > 50 {
                q.remove(0);
            }
        }
        unrouted
    }

    /// Queue events from a non-camera source (microphone, sensor) for the
    /// camera that will package them: the first of the emission's sources,
    /// then of the agent's sources, that `route` accepts. Returns the
    /// (agent id, rule id) of events no camera here could take.
    pub fn queue_events(&self, events: Vec<AgentEvent>, route: impl Fn(&[String]) -> Option<String>) -> Vec<(String, String)> {
        let mut st = self.state.lock().unwrap();
        let mut unrouted = Vec::new();
        for ev in events {
            let agent_sources = st.running.get(&ev.agent_id).map(|r| r.engine.plan().spec.sources.clone()).unwrap_or_default();
            match route(&ev.emission.sources).or_else(|| route(&agent_sources)) {
                Some(cam) => {
                    let q = st.pending.entry(cam).or_default();
                    q.push((ev.agent_id, ev.emission));
                    if q.len() > 50 {
                        q.remove(0);
                    }
                }
                None => unrouted.push((ev.agent_id, ev.emission.rule_id)),
            }
        }
        unrouted
    }

    pub fn take_pending(&self, camera_id: &str) -> Vec<AgentEvent> {
        let mut st = self.state.lock().unwrap();
        st.pending
            .remove(camera_id)
            .unwrap_or_default()
            .into_iter()
            .map(|(agent_id, emission)| AgentEvent { agent_id, emission })
            .collect()
    }

    /// Per-agent state for the heartbeat (`agents`).
    pub fn report(&self) -> Vec<Value> {
        let st = self.state.lock().unwrap();
        let mut out: Vec<Value> = st
            .running
            .values()
            .map(|r| {
                let skills: BTreeSet<&String> = r.engine.plan().skills.values().flatten().collect();
                json!({"id": r.id, "plan_hash": r.plan_hash, "status": r.status, "emitted": r.emitted, "muted": r.engine.muted, "skills": skills})
            })
            .collect();
        for (id, (hash, err)) in &st.errors {
            out.push(json!({"id": id, "plan_hash": hash, "error": err}));
        }
        out
    }
}

/// A frame observation from YOLO detections, with pose tracks matched onto
/// the person boxes they overlap (track id and pose label).
pub fn frame_observation(
    source: &str, ts_ms: i64, w: usize, h: usize, dets: &[(String, f64, [f64; 4])], tracks: &[(i64, [f64; 4], String)],
) -> Observation {
    frame_observation_full(source, ts_ms, w, h, dets, tracks, &[], &[], BTreeMap::new())
}

/// Plus object tracks (any class), texts read on detections (by index) and
/// scene scores. A detection takes the track id of the object track whose
/// box overlaps it most; person boxes also take a pose track's label.
#[allow(clippy::too_many_arguments)]
pub fn frame_observation_full(
    source: &str, ts_ms: i64, w: usize, h: usize, dets: &[(String, f64, [f64; 4])], tracks: &[(i64, [f64; 4], String)],
    objects: &[(i64, [f64; 4])], texts: &[Option<String>], scene: BTreeMap<String, f64>,
) -> Observation {
    let detections = dets
        .iter()
        .enumerate()
        .map(|(i, (class, conf, b))| {
            let mut d = Detection { class: class.clone(), confidence: *conf, bbox: *b, track_id: None, pose: None, text: texts.get(i).cloned().flatten() };
            let obj = objects.iter().map(|(id, ob)| (iou(b, ob), *id)).filter(|(v, _)| *v >= 0.5).max_by(|a, b| a.0.total_cmp(&b.0));
            if let Some((_, id)) = obj {
                d.track_id = u64::try_from(id).ok();
            }
            if class == "person" {
                let best = tracks.iter().map(|(id, tb, label)| (iou(b, tb), *id, label)).filter(|(i, _, _)| *i >= 0.3).max_by(|a, b| a.0.total_cmp(&b.0));
                if let Some((_, id, label)) = best {
                    // Object tracks (every class, one tracker) win; the pose
                    // tracker's id is used only when there are none.
                    if d.track_id.is_none() {
                        d.track_id = u64::try_from(id).ok();
                    }
                    d.pose = Some(label.clone());
                }
            }
            d
        })
        .collect();
    Observation { source: source.to_string(), ts_ms, payload: Payload::Frame { width: w as f64, height: h as f64, detections, scene } }
}

fn iou(a: &[f64; 4], b: &[f64; 4]) -> f64 {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = a[2].min(b[2]);
    let y2 = a[3].min(b[3]);
    let inter = (x2 - x1).max(0.0) * (y2 - y1).max(0.0);
    let ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter;
    if ua <= 0.0 { 0.0 } else { inter / ua }
}

/// Description templated from the emission, never model-written.
pub fn describe(e: &Emission) -> String {
    let base = format!("{}: rule \"{}\" ({})", e.agent, e.rule_id, e.event_type.replace('_', " "));
    if e.texts.is_empty() {
        base
    } else {
        format!("{base}, {}", e.texts.join(", "))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn plan(cam: &str) -> Value {
        let spec = format!(
            r#"{{"agent":"near","sources":["{cam}"],"skills":["object_detect"],
                "rules":[{{"id":"p","when":{{"presence":{{"class":"person","source":"{cam}"}}}},"emit":"person_seen","cooldown_s":0}}]}}"#
        );
        serde_json::to_value(crate::compile_text(&spec).unwrap()).unwrap()
    }

    #[test]
    fn runs_reports_and_rejects_tampered_plans() {
        let host = AgentHost::new();
        let mut bad = plan("cam-b");
        bad["min_fps"] = json!({"cam-b": 99.0});
        host.sync(&[json!({"id": "a1", "status": "shadow", "plan": plan("cam-a")}), json!({"id": "a2", "plan": bad})]);
        assert!(host.wants("cam-a") && !host.wants("cam-b"));
        let obs = frame_observation("cam-a", 1000, 100, 100, &[("person".into(), 0.9, [10.0, 10.0, 40.0, 90.0])], &[(7, [11.0, 11.0, 40.0, 90.0], "standing".into())]);
        let ev = host.observe(&obs);
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].metadata()["agent_spec_id"], "a1");
        let rep = host.report();
        assert_eq!(rep.len(), 2);
        assert_eq!(rep[0]["emitted"], 1);
        assert!(rep[1]["error"].as_str().unwrap().contains("hash"));
        // Unchanged plan keeps its engine; dropped plan stops.
        host.sync(&[json!({"id": "a1", "status": "live", "plan": plan("cam-a")})]);
        assert_eq!(host.report()[0]["emitted"], 1);
        host.sync(&[]);
        assert!(host.is_empty());
    }

    #[test]
    fn demand_merges_running_plans() {
        let host = AgentHost::new();
        let spec = r#"{"agent":"gate","sources":["cam-a"],"rules":[
            {"id":"w","when":{"plate":{"list":["KA 01-AB 1234"]}},"emit":"watchlist"},
            {"id":"f","when":{"presence":{"class":"forklift"}},"emit":"forklift"},
            {"id":"s","when":{"scene":{"prompt":"smoke or fire","min_score":0.3}},"emit":"smoke"}]}"#;
        let plan = serde_json::to_value(crate::compile_text(spec).unwrap()).unwrap();
        host.sync(&[json!({"id": "g", "plan": plan})]);
        let d = host.demand("cam-a");
        for s in ["object_detect", "track", "plate_ocr", "open_vocab", "scene_embed"] {
            assert!(d.has(s), "{s}");
        }
        assert_eq!(d.open_classes(), vec!["forklift".to_string()]);
        assert!(d.prompts.contains("smoke or fire"));
        assert_eq!(d.rates(1.0, 5.0), (2.0, 5.0));
        assert_eq!(host.demand("cam-b"), Demand::default());

        // A watchlisted plate fires once, with the plate in the text.
        let obs = frame_observation_full(
            "cam-a", 1000, 100, 100, &[("car".into(), 0.8, [0.0, 0.0, 50.0, 50.0])], &[], &[(9, [0.0, 0.0, 50.0, 50.0])],
            &[Some("ka01ab1234".into())], BTreeMap::from([("smoke or fire".to_string(), 0.1)]),
        );
        let ev = host.observe(&obs);
        assert_eq!(ev.len(), 1);
        assert_eq!(ev[0].emission.texts, vec!["KA01AB1234".to_string()]);
        assert_eq!(ev[0].emission.track_ids, vec![9]);
        assert!(describe(&ev[0].emission).ends_with("KA01AB1234"));
        let mut again = obs.clone();
        again.ts_ms = 2000;
        assert!(host.observe(&again).is_empty());
        // Scene over threshold.
        let obs2 = frame_observation_full("cam-a", 3000, 100, 100, &[], &[], &[], &[], BTreeMap::from([("smoke or fire".to_string(), 0.4)]));
        let ev2 = host.observe(&obs2);
        assert_eq!(ev2.len(), 1);
        assert_eq!(ev2[0].emission.event_type, "smoke");
    }

    #[test]
    fn pose_tracks_attach_to_person_boxes() {
        let o = frame_observation("c", 0, 10, 10, &[("person".into(), 0.8, [0.0, 0.0, 5.0, 10.0]), ("car".into(), 0.8, [0.0, 0.0, 5.0, 10.0])], &[(3, [0.0, 0.0, 5.0, 9.0], "bending".into())]);
        let Payload::Frame { detections, .. } = o.payload else { panic!() };
        assert_eq!(detections[0].track_id, Some(3));
        assert_eq!(detections[0].pose.as_deref(), Some("bending"));
        assert_eq!(detections[1].track_id, None);
    }

    #[test]
    fn fuses_microphone_sensor_and_camera_into_one_camera_event() {
        let host = AgentHost::new();
        let spec = r#"{"agent":"break-in","sources":["cam-a","mic-1","door"],"rules":[
            {"id":"b","when":{"fuse":{"within_ms":3000,"all":[
                {"audio_event":{"source":"mic-1","class":"Glass","min_score":0.5}},
                {"sensor_threshold":{"sensor":"door","key":"open","op":">=","value":1}},
                {"presence":{"class":"person","source":"cam-a"}}]}},
             "emit":"break_in","cooldown_s":60}]}"#;
        let plan = serde_json::to_value(crate::compile_text(spec).unwrap()).unwrap();
        host.sync(&[json!({"id": "bi", "plan": plan})]);
        assert_eq!(host.sources(), BTreeSet::from(["cam-a".to_string(), "door".to_string(), "mic-1".to_string()]));
        assert!(host.demand("mic-1").has("audio_classify"));
        assert!(host.demand("door").has("sensor"));
        let audio = Observation { source: "mic-1".into(), ts_ms: 10_000, payload: Payload::Audio { onset: true, rms_db: Some(-12.0), classes: vec![("Glass".into(), 0.8)] } };
        assert!(host.observe(&audio).is_empty());
        let door = Observation { source: "door".into(), ts_ms: 10_500, payload: Payload::Sensor { values: BTreeMap::from([("open".to_string(), 1.0)]) } };
        assert!(host.observe(&door).is_empty());
        let frame = frame_observation("cam-a", 11_000, 100, 100, &[("person".into(), 0.9, [10.0, 10.0, 40.0, 90.0])], &[]);
        let ev = host.observe(&frame);
        assert_eq!(ev.len(), 1, "fused within 3 s");
        // Events from a microphone/sensor observation go to a camera of the agent.
        let un = host.queue_events(ev, |s| s.iter().find(|c| *c == "cam-a").cloned());
        assert!(un.is_empty());
        let got = host.take_pending("cam-a");
        assert_eq!(got.len(), 1);
        assert_eq!(got[0].emission.event_type, "break_in");
    }
}
