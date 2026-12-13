//! `import nwagent` for the backend: validate / compile specs and replay
//! observations through the runtime (dry runs and shadow previews).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::compile::{verify_plan, Plan};
use crate::runtime::{Engine, Observation};
use crate::spec::AgentSpec;

fn issues_json(issues: &[crate::Issue]) -> String {
    serde_json::to_string(issues).unwrap_or_else(|_| "[]".into())
}

/// Parse and validate. Returns a JSON list of issues ("[]" when valid).
#[pyfunction]
fn validate(text: &str) -> String {
    match AgentSpec::parse(text) {
        Err(m) => issues_json(&[crate::Issue { path: "".into(), message: m }]),
        Ok(spec) => issues_json(&crate::validate(&spec)),
    }
}

/// Compile to a plan (JSON). Raises ValueError with the issues as JSON.
#[pyfunction]
fn compile_spec(text: &str) -> PyResult<String> {
    match crate::compile_text(text) {
        Ok(plan) => Ok(serde_json::to_string(&plan).expect("plan serialises")),
        Err(issues) => Err(PyValueError::new_err(issues_json(&issues))),
    }
}

/// Canonical JSON of a spec (what the backend stores).
#[pyfunction]
fn normalise(text: &str) -> PyResult<String> {
    let spec = AgentSpec::parse(text).map_err(PyValueError::new_err)?;
    Ok(serde_json::to_string(&spec).expect("spec serialises"))
}

/// Check a plan's hash and content.
#[pyfunction]
fn check_plan(plan_json: &str) -> PyResult<()> {
    let plan: Plan = serde_json::from_str(plan_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    verify_plan(&plan).map_err(|i| PyValueError::new_err(issues_json(&i)))
}

/// Run observations (JSON list) through a fresh engine; returns emissions
/// (JSON list). Used for replay on recorded inputs before publishing.
#[pyfunction]
fn replay(plan_json: &str, observations_json: &str) -> PyResult<String> {
    let plan: Plan = serde_json::from_str(plan_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    verify_plan(&plan).map_err(|i| PyValueError::new_err(issues_json(&i)))?;
    let obs: Vec<Observation> =
        serde_json::from_str(observations_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
    if obs.len() > 200_000 {
        return Err(PyValueError::new_err("at most 200000 observations"));
    }
    let mut engine = Engine::new(plan);
    let mut out = vec![];
    for o in obs {
        out.extend(engine.observe(o));
    }
    Ok(serde_json::to_string(&out).expect("emissions serialise"))
}

fn events_json(events: Vec<crate::AgentEvent>) -> String {
    let v: Vec<serde_json::Value> = events
        .iter()
        .map(|e| {
            serde_json::json!({
                "agent_id": e.agent_id,
                "emission": e.emission,
                "metadata": e.metadata(),
                "description": crate::describe(&e.emission),
            })
        })
        .collect();
    serde_json::to_string(&v).expect("events serialise")
}

/// The node-side host for the Python pipeline: the same code nwpipe runs.
/// JSON in, JSON out.
#[pyclass(module = "nwagent")]
struct Host {
    inner: crate::AgentHost,
}

#[pymethods]
impl Host {
    #[new]
    fn new() -> Self {
        Host { inner: crate::AgentHost::new() }
    }

    /// Plans from the assignments answer (JSON list). Returns (started, stopped).
    fn sync(&self, agents_json: &str) -> PyResult<(Vec<String>, Vec<String>)> {
        let v: Vec<serde_json::Value> = serde_json::from_str(agents_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(self.inner.sync(&v))
    }

    fn wants(&self, source: &str) -> bool {
        self.inner.wants(source)
    }

    fn is_empty(&self) -> bool {
        self.inner.is_empty()
    }

    /// dets: [(class, confidence, (x1, y1, x2, y2))]; tracks: [(id, (x1, y1, x2, y2), pose label)].
    /// Returns the events as JSON.
    #[allow(clippy::type_complexity)]
    fn observe_frame(
        &self, py: Python<'_>, source: &str, ts_ms: i64, width: usize, height: usize,
        dets: Vec<(String, f64, (f64, f64, f64, f64))>, tracks: Vec<(i64, (f64, f64, f64, f64), String)>,
    ) -> String {
        let d: Vec<(String, f64, [f64; 4])> = dets.into_iter().map(|(c, p, b)| (c, p, [b.0, b.1, b.2, b.3])).collect();
        let t: Vec<(i64, [f64; 4], String)> = tracks.into_iter().map(|(i, b, l)| (i, [b.0, b.1, b.2, b.3], l)).collect();
        py.detach(|| {
            let obs = crate::frame_observation(source, ts_ms, width, height, &d, &t);
            events_json(self.inner.observe(&obs))
        })
    }

    /// Frame observation with object tracks ``[(id, box)]``, texts read per
    /// detection (same order, None where nothing) and scene scores.
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    #[pyo3(signature = (source, ts_ms, width, height, dets, tracks, objects, texts, scene))]
    fn observe_frame_full(
        &self, py: Python<'_>, source: &str, ts_ms: i64, width: usize, height: usize,
        dets: Vec<(String, f64, (f64, f64, f64, f64))>, tracks: Vec<(i64, (f64, f64, f64, f64), String)>,
        objects: Vec<(i64, (f64, f64, f64, f64))>, texts: Vec<Option<String>>, scene: std::collections::BTreeMap<String, f64>,
    ) -> String {
        let d: Vec<(String, f64, [f64; 4])> = dets.into_iter().map(|(c, p, b)| (c, p, [b.0, b.1, b.2, b.3])).collect();
        let t: Vec<(i64, [f64; 4], String)> = tracks.into_iter().map(|(i, b, l)| (i, [b.0, b.1, b.2, b.3], l)).collect();
        let o: Vec<(i64, [f64; 4])> = objects.into_iter().map(|(i, b)| (i, [b.0, b.1, b.2, b.3])).collect();
        py.detach(|| {
            let obs = crate::host::frame_observation_full(source, ts_ms, width, height, &d, &t, &o, &texts, scene);
            let dets_json = match &obs.payload {
                crate::Payload::Frame { detections, .. } => serde_json::to_value(detections).unwrap_or_default(),
                _ => serde_json::Value::Null,
            };
            let events: serde_json::Value = serde_json::from_str(&events_json(self.inner.observe(&obs))).unwrap_or_default();
            serde_json::json!({"events": events, "detections": dets_json}).to_string()
        })
    }

    /// What the running agents need from one source (JSON).
    fn demand(&self, source: &str) -> String {
        let d = self.inner.demand(source);
        serde_json::json!({
            "skills": d.skills, "classes": d.classes, "prompts": d.prompts, "min_fps": d.min_fps,
            "verify": d.verify, "record_s": d.record_s, "open_classes": d.open_classes(),
        })
        .to_string()
    }

    /// Any observation as JSON (audio, sensor). Returns the events as JSON.
    fn observe(&self, observation_json: &str) -> PyResult<String> {
        let obs: Observation = serde_json::from_str(observation_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
        Ok(events_json(self.inner.observe(&obs)))
    }

    /// Time-driven rules; emissions queue for the first listed camera they
    /// name. Returns [(agent id, rule id)] no camera here could take.
    fn tick(&self, now_ms: i64, cameras: Vec<String>) -> Vec<(String, String)> {
        self.inner.tick(now_ms, |sources| sources.iter().find(|s| cameras.contains(s)).cloned())
    }

    /// Every source a running agent reads.
    fn sources(&self) -> Vec<String> {
        self.inner.sources().into_iter().collect()
    }

    /// A microphone / sensor observation: its events are queued for the
    /// first of `cameras` they route to. Returns (agent id, rule id) of
    /// events no camera here could take.
    fn observe_input(&self, observation_json: &str, cameras: Vec<String>) -> PyResult<Vec<(String, String)>> {
        let obs: crate::Observation = serde_json::from_str(observation_json).map_err(|e| PyValueError::new_err(e.to_string()))?;
        let ev = self.inner.observe(&obs);
        Ok(self.inner.queue_events(ev, |s| s.iter().find(|c| cameras.contains(c)).cloned()))
    }

    fn take_pending(&self, camera_id: &str) -> String {
        events_json(self.inner.take_pending(camera_id))
    }

    fn report(&self) -> String {
        serde_json::to_string(&self.inner.report()).expect("report serialises")
    }
}

#[pymodule]
fn nwagent(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Host>()?;
    m.add_function(wrap_pyfunction!(validate, m)?)?;
    m.add_function(wrap_pyfunction!(compile_spec, m)?)?;
    m.add_function(wrap_pyfunction!(normalise, m)?)?;
    m.add_function(wrap_pyfunction!(check_plan, m)?)?;
    m.add_function(wrap_pyfunction!(replay, m)?)?;
    m.add("SPEC_VERSION", crate::spec::SPEC_VERSION)?;
    Ok(())
}
