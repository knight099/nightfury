//! `import nwagent` for the backend: validate / compile specs and replay
//! observations through the runtime (dry runs and shadow previews).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::compile::{compile, verify_plan, Plan};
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

#[pymodule]
fn nwagent(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate, m)?)?;
    m.add_function(wrap_pyfunction!(compile_spec, m)?)?;
    m.add_function(wrap_pyfunction!(normalise, m)?)?;
    m.add_function(wrap_pyfunction!(check_plan, m)?)?;
    m.add_function(wrap_pyfunction!(replay, m)?)?;
    m.add("SPEC_VERSION", crate::spec::SPEC_VERSION)?;
    Ok(())
}
