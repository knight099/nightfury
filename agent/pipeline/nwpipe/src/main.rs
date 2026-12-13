//! `nwpipe`: the edge detection pipeline as one native binary.
//!
//! The same job as the Python sidecar (`agent/pipeline/main.py`), with no
//! Python: FFmpeg → nwframe frame loop (motion, sampling, clip ring) →
//! pose / YOLO on the shared onnxruntime engine → Gemini or OpenAI only when
//! YOLO can't decide → persist-first outbox → backend. Same environment
//! variables, same backend calls, same outbox files. The Go agent runs it
//! instead of `python main.py` when it is installed (`AGENT_PIPELINE`).

mod agents;
mod api;
mod broker;
mod camera;
mod capacity;
mod audio;
mod clock;
mod sensors;
mod config;
mod detection;
mod ingest;
mod models;
mod outbox;
mod recorder;
mod reid;
mod rtsp;
mod setup;
mod skills;
mod supervisor;
mod tracking;
mod vision;

use std::path::{Path, PathBuf};
use std::sync::Arc;

use crate::camera::Ctx;
use crate::config::Config;

fn is_ort_library(n: &str) -> bool {
    n.starts_with("libonnxruntime.so") || (n.starts_with("libonnxruntime.") && n.ends_with(".dylib")) || n == "onnxruntime.dll"
}

fn find_in(dir: &Path) -> Option<PathBuf> {
    let mut found: Vec<PathBuf> = std::fs::read_dir(dir)
        .ok()?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.file_name().and_then(|n| n.to_str()).is_some_and(is_ort_library))
        .collect();
    found.sort();
    found.pop()
}

/// onnxruntime's shared library: ORT_DYLIB_PATH, beside the binary, its
/// lib/ folder, or the pipeline venv's onnxruntime wheel.
fn onnxruntime_library(cfg: &Config) -> Option<PathBuf> {
    if !cfg.ort_dylib_path.is_empty() {
        return Some(PathBuf::from(&cfg.ort_dylib_path));
    }
    let mut dirs = Vec::new();
    if let Some(exe_dir) = std::env::current_exe().ok().and_then(|p| p.parent().map(Path::to_path_buf)) {
        dirs.push(exe_dir.join("lib"));
        dirs.push(exe_dir.clone());
    }
    for venv in [PathBuf::from(".venv"), PathBuf::from("../.venv")] {
        if let Ok(rd) = std::fs::read_dir(venv.join("lib")) {
            for e in rd.flatten() {
                dirs.push(e.path().join("site-packages/onnxruntime/capi"));
            }
        }
        dirs.push(venv.join("Lib/site-packages/onnxruntime/capi"));
    }
    dirs.iter().find_map(|d| find_in(d))
}

#[tokio::main]
async fn main() {
    let _ = dotenvy::dotenv();
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).format_timestamp_secs().init();
    let cfg = Arc::new(Config::from_env());
    log::info!("nwpipe {} starting (backend {})", env!("CARGO_PKG_VERSION"), cfg.backend_url);

    let api = Arc::new(api::Api::new(&cfg));
    let router = Arc::new(vision::Router::new(cfg.clone(), api.clone()));

    let runtime = match onnxruntime_library(&cfg) {
        None => Err("onnxruntime shared library not found (set ORT_DYLIB_PATH)".to_string()),
        Some(lib) => nwframe::detect::init_runtime(&lib.to_string_lossy(), cfg.yolo_intra_threads).map(|_| lib),
    };
    let runtime_ok = runtime.is_ok();
    let (yolo, pose, describer) = match runtime {
        Ok(lib) => {
            log::info!("onnxruntime loaded from {}", lib.display());
            let yolo = if cfg.yolo_enabled {
                detection::Model::open_detect(&cfg).map_err(|e| log::error!("YOLO model failed to load ({e}); every sampled frame escalates to the vision model")).ok().map(Arc::new)
            } else {
                None
            };
            let pose = if cfg.pose_enabled {
                detection::Model::open_pose(&cfg).map_err(|e| log::warn!("pose model failed to load ({e}); pose stage skipped")).ok().map(Arc::new)
            } else {
                None
            };
            (yolo, pose, reid::Describer::new(&cfg.reid_model_path, &cfg.inference_provider))
        }
        Err(e) => {
            log::error!("{e}; no YOLO/pose, every sampled frame escalates to the vision model");
            (None, None, reid::Describer::new("", "cpu"))
        }
    };

    let outbox = match outbox::Outbox::open(&cfg.outbox_dir(), cfg.outbox_max_rows, cfg.outbox_max_bytes) {
        Ok(o) => Arc::new(o),
        Err(e) => {
            log::error!("event outbox unavailable: {e}");
            std::process::exit(1);
        }
    };
    let sender = Arc::new(outbox::Sender::new(outbox.clone(), api.clone()));
    let ctx = Arc::new(Ctx {
        cfg: cfg.clone(),
        api,
        router,
        yolo,
        pose,
        zones: Arc::new(detection::ZoneCache::default()),
        describer: Arc::new(describer),
        outbox,
        sender,
        agents: Arc::new(agents::AgentHost::new()),
        skills: Arc::new(skills::Skills::load(&cfg, runtime_ok)),
        broker: Arc::new(broker::Broker::new(cfg.verify_per_minute, cfg.verify_cache_seconds)),
        clock: Arc::new(clock::Clock::new(&cfg.ptp_device)),
    });

    let (tx, rx) = tokio::sync::watch::channel(false);
    let sup = supervisor::Supervisor::new(ctx);
    let run = tokio::spawn(sup.run(rx));
    wait_for_signal().await;
    log::info!("Shutdown signal received");
    let _ = tx.send(true);
    let _ = run.await;
    log::info!("Worker shut down cleanly");
}

#[cfg(unix)]
async fn wait_for_signal() {
    use tokio::signal::unix::{signal, SignalKind};
    let mut term = signal(SignalKind::terminate()).expect("SIGTERM handler");
    tokio::select! {
        _ = term.recv() => {},
        _ = tokio::signal::ctrl_c() => {},
    }
}

#[cfg(not(unix))]
async fn wait_for_signal() {
    let _ = tokio::signal::ctrl_c().await;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn finds_the_runtime_not_the_bindings() {
        let d = tempfile::tempdir().unwrap();
        for n in ["onnxruntime_pybind11_state.cpython-311-x86_64-linux-gnu.so", "libonnxruntime_providers_shared.so", "libonnxruntime.so.1.32.0"] {
            std::fs::write(d.path().join(n), b"x").unwrap();
        }
        assert_eq!(find_in(d.path()).unwrap().file_name().unwrap(), "libonnxruntime.so.1.32.0");
        assert!(is_ort_library("onnxruntime.dll") && is_ort_library("libonnxruntime.1.20.0.dylib"));
    }
}
