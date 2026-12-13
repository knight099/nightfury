//! Nightwatch agent runtime.
//!
//! An agent is a user task (track forklifts near people, flag a missing
//! helmet, an edge in cricket) written as a declarative spec, validated and
//! compiled into a plan, and run on the node as state machines over the
//! observations the perception skills produce. The backend validates and
//! compiles through the Python module (`--features python`); the node runs
//! the same code natively.

pub mod compile;
pub mod host;
pub mod runtime;
pub mod spec;

#[cfg(feature = "python")]
mod python;

pub use compile::{compile, validate, verify_plan, Issue, Plan};
pub use host::{describe, frame_observation, frame_observation_full, AgentEvent, AgentHost, Demand};
pub use runtime::{Detection, Emission, Engine, Observation, Payload};
pub use spec::AgentSpec;

/// Parse, validate and compile in one call.
pub fn compile_text(text: &str) -> Result<Plan, Vec<Issue>> {
    let spec = AgentSpec::parse(text).map_err(|m| vec![Issue { path: "".into(), message: m }])?;
    compile(&spec)
}
