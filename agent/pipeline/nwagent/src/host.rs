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

use std::collections::{BTreeMap, HashMap};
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

    /// Sources any running agent reads, with the classes it needs there.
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
                match route(&sources) {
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
            .map(|r| json!({"id": r.id, "plan_hash": r.plan_hash, "status": r.status, "emitted": r.emitted, "muted": r.engine.muted}))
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
    let detections = dets
        .iter()
        .map(|(class, conf, b)| {
            let mut d = Detection { class: class.clone(), confidence: *conf, bbox: *b, track_id: None, pose: None };
            if class == "person" {
                let best = tracks.iter().map(|(id, tb, label)| (iou(b, tb), *id, label)).filter(|(i, _, _)| *i >= 0.3).max_by(|a, b| a.0.total_cmp(&b.0));
                if let Some((_, id, label)) = best {
                    d.track_id = u64::try_from(id).ok();
                    d.pose = Some(label.clone());
                }
            }
            d
        })
        .collect();
    Observation { source: source.to_string(), ts_ms, payload: Payload::Frame { width: w as f64, height: h as f64, detections } }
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
    format!("{}: rule \"{}\" ({})", e.agent, e.rule_id, e.event_type.replace('_', " "))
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
    fn pose_tracks_attach_to_person_boxes() {
        let o = frame_observation("c", 0, 10, 10, &[("person".into(), 0.8, [0.0, 0.0, 5.0, 10.0]), ("car".into(), 0.8, [0.0, 0.0, 5.0, 10.0])], &[(3, [0.0, 0.0, 5.0, 9.0], "bending".into())]);
        let Payload::Frame { detections, .. } = o.payload else { panic!() };
        assert_eq!(detections[0].track_id, Some(3));
        assert_eq!(detections[0].pose.as_deref(), Some("bending"));
        assert_eq!(detections[1].track_id, None);
    }
}
