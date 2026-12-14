//! Nightwatch edge node in Rust: the Go agent's job in one native binary.
//! Same environment, state files, backend calls and control messages, so a
//! box can switch between `nightwatch-agent` (Go) and `nightwatch-node`
//! either way without re-pairing.

mod api;
mod config;
mod control;
mod discovery;
mod live;
mod outputs;
mod pairing;
mod pipeline;
mod power;
mod store;
mod viewer;

use std::sync::Arc;
use std::time::Duration;

fn main() {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();
    let rt = tokio::runtime::Builder::new_multi_thread().enable_all().build().expect("runtime");
    std::process::exit(rt.block_on(run()));
}

async fn run() -> i32 {
    let cfg = config::Config::load();
    log::info!("nightwatch-node {} starting", api::AGENT_VERSION);
    let (stop_tx, stop_rx) = tokio::sync::watch::channel(false);
    tokio::spawn(async move {
        let _ = wait_signal().await;
        let _ = stop_tx.send(true);
    });
    let store = Arc::new(store::Store::new(&cfg.state_dir));
    let mut srx = stop_rx.clone();
    let tok = match pairing::ensure_paired(&cfg, store.clone(), &mut srx).await {
        Ok(t) => t,
        Err(e) => {
            log::error!("{e}");
            return 1;
        }
    };
    if let Err(e) = pairing::validate_identity(&tok, &cfg) {
        log::error!("agent identity mismatch: {e}");
        return 1;
    }
    let api = api::Api::new(&cfg.backend, &tok.device_token);

    let tasks = vec![
        tokio::spawn(discovery::run_reporter(api.clone(), cfg.discovery_interval)),
        tokio::spawn(discovery::run_resolver(api.clone(), Duration::from_secs(10))),
    ];

    let live = live::Live::new(config::parse_cameras(&cfg.agent_cameras), live::retina_puller());
    let poll = tokio::spawn(live::poll_assignments(live.clone(), api.clone(), cfg.assignments_interval));

    let state_dir = std::fs::canonicalize(&cfg.state_dir).map(|p| p.to_string_lossy().to_string()).unwrap_or_else(|_| cfg.state_dir.clone());
    let nw = pipeline::nwpipe_path(&cfg.pipeline_dir, &cfg.nwpipe);
    let py = pipeline::venv_python(&cfg.pipeline_dir);
    let pipe = match pipeline::choose(&cfg.pipeline, &cfg.pipeline_dir, &nw, &py) {
        Some((c, note)) => {
            if !note.is_empty() {
                log::warn!("{note}");
            }
            log::info!("detection pipeline: {} ({})", c.kind, c.command.display());
            let env = vec![
                ("NIGHTWATCH_DEVICE_TOKEN".to_string(), tok.device_token.clone()),
                ("NIGHTWATCH_BACKEND_URL".to_string(), cfg.backend.clone()),
                ("NIGHTWATCH_STATE_DIR".to_string(), state_dir),
            ];
            Some(tokio::spawn(pipeline::supervise(c, cfg.pipeline_dir.clone(), env, stop_rx.clone())))
        }
        None => {
            log::info!("pipeline not installed in {}; live view only", cfg.pipeline_dir);
            None
        }
    };

    let viewer = Arc::new(viewer::Viewer::new(&cfg.stream_token_secret, live.clone(), cfg.ice_servers.clone()));
    let control = control::Control::new(api.clone(), viewer, outputs::Outputs::load(&cfg.outputs));
    // The control socket outlives shutdown by a moment so the "off" notice goes out.
    let (ctl_stop, ctl_rx) = tokio::sync::watch::channel(false);
    let ctl = tokio::spawn(control.clone().run(ctl_rx));
    let c2 = control.clone();
    let power = tokio::spawn(power::run(cfg.prevent_sleep, Arc::new(move |n| c2.send_notice(n)), stop_rx.clone()));

    let mut srx = stop_rx.clone();
    let _ = srx.changed().await;
    log::info!("shutting down");
    let _ = power.await;
    control.flush_notices(Duration::from_secs(2)).await;
    let _ = ctl_stop.send(true);
    let _ = ctl.await;
    if let Some(p) = pipe {
        let _ = p.await;
    }
    poll.abort();
    live.stop_all();
    for t in tasks {
        t.abort();
    }
    0
}

async fn wait_signal() -> std::io::Result<()> {
    #[cfg(unix)]
    {
        let mut term = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
        tokio::select! {
            r = tokio::signal::ctrl_c() => r,
            _ = term.recv() => Ok(()),
        }
    }
    #[cfg(not(unix))]
    tokio::signal::ctrl_c().await
}
