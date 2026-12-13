//! Runs every camera on the box: assignments, capacity, heartbeat, setup
//! jobs, outbox drain (`supervisor.py`).

use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::{Mutex, Semaphore};

use crate::camera::{Camera, Ctx};
use crate::capacity::{Capacity, SystemLoad};
use crate::models::CameraConfig;
use crate::setup::analyze_scene;
use crate::vision::SetupUsage;

pub const DEGRADED_LOAD_FACTOR: f64 = 0.5;
pub const MAX_CONCURRENT_SETUP_JOBS: usize = 2;
pub const SETUP_POLL_INTERVAL: f64 = 30.0;

#[derive(Debug, PartialEq, Default)]
pub struct Diff {
    pub start: Vec<String>,
    pub stop: Vec<String>,
    pub restart: Vec<String>,
    pub update: Vec<String>,
}

pub fn compute_diff(current: &HashMap<String, String>, desired: &BTreeMap<String, CameraConfig>) -> Diff {
    let cur: BTreeSet<&String> = current.keys().collect();
    let want: BTreeSet<&String> = desired.keys().collect();
    let mut d = Diff {
        start: want.difference(&cur).map(|s| s.to_string()).collect(),
        stop: cur.difference(&want).map(|s| s.to_string()).collect(),
        ..Default::default()
    };
    for id in cur.intersection(&want) {
        if current[*id] != desired[*id].stream_signature() {
            d.restart.push(id.to_string());
        } else {
            d.update.push(id.to_string());
        }
    }
    d
}

pub struct Supervisor {
    ctx: Arc<Ctx>,
    workers: Mutex<HashMap<String, Arc<Camera>>>,
    capacity: std::sync::Mutex<Capacity>,
    system: std::sync::Mutex<SystemLoad>,
    rejected: std::sync::Mutex<BTreeSet<String>>,
    audio: crate::audio::Streams,
    audio_sources: BTreeMap<String, String>,
    sensors: crate::sensors::Sensors,
    /// Cameras running here, for routing audio/sensor events to a packager.
    here: Arc<std::sync::Mutex<BTreeSet<String>>>,
}

impl Supervisor {
    pub fn new(ctx: Arc<Ctx>) -> Arc<Supervisor> {
        let cap = Capacity::new(ctx.cfg.max_cameras);
        Arc::new(Supervisor {
            workers: Mutex::new(HashMap::new()),
            capacity: std::sync::Mutex::new(cap),
            system: std::sync::Mutex::new(SystemLoad::default()),
            rejected: std::sync::Mutex::new(BTreeSet::new()),
            audio: Default::default(),
            audio_sources: crate::audio::parse_sources(&ctx.cfg.audio_sources),
            sensors: crate::sensors::Sensors::new(crate::sensors::parse(&ctx.cfg.sensors)),
            here: Default::default(),
            ctx,
        })
    }

    pub async fn run(self: Arc<Self>, mut shutdown: tokio::sync::watch::Receiver<bool>) {
        let cfg = self.ctx.cfg.clone();
        log::info!("Supervisor starting (worker_id={}, capacity={}, ceiling={})", cfg.worker_id, self.capacity.lock().unwrap().capacity, cfg.max_cameras);
        for c in self.cold_start().await {
            self.start_worker(c).await;
        }
        let tasks = [
            tokio::spawn(self.clone().reconcile_loop()),
            tokio::spawn(self.clone().setup_loop()),
            tokio::spawn(self.clone().outbox_loop()),
            tokio::spawn(self.clone().agent_tick_loop()),
            tokio::spawn(self.clone().clock_loop()),
            tokio::spawn(self.clone().inputs_loop()),
        ];
        let mut tick = tokio::time::interval(Duration::from_secs_f64(cfg.health_report_interval));
        tick.tick().await;
        loop {
            tokio::select! {
                _ = tick.tick() => self.health_check().await,
                _ = shutdown.changed() => break,
            }
        }
        log::info!("Supervisor shutting down...");
        for t in tasks {
            t.abort();
        }
        let ids: Vec<String> = self.workers.lock().await.keys().cloned().collect();
        for id in ids {
            self.stop_worker(&id).await;
        }
    }

    /// Per-agent state, with a warning naming any skill its plan needs that
    /// this box has no model for (the agent still runs on what it has).
    fn agent_reports(&self) -> Vec<Value> {
        let mut base = vec!["track", "object_detect"];
        if self.ctx.pose.is_some() {
            base.push("pose");
        }
        base.push("reid");
        let have = self.ctx.skills.available(&base);
        let mut out = self.ctx.agents.report();
        for r in out.iter_mut() {
            let missing: Vec<String> = r
                .get("skills")
                .and_then(Value::as_array)
                .map(|a| a.iter().filter_map(Value::as_str).filter(|s| !have.iter().any(|h| h == s)).map(str::to_string).collect())
                .unwrap_or_default();
            if !missing.is_empty() {
                r["warning"] = json!(format!("this box has no model for: {}", missing.join(", ")));
            }
        }
        out
    }

    /// PTP when configured (every 10 s), else a backend exchange a minute
    /// (three quick ones at start).
    async fn clock_loop(self: Arc<Self>) {
        let mut n = 0u64;
        loop {
            if !self.ctx.clock.refresh_ptp() && (n < 3 || n % 6 == 0) {
                if let Some(s) = self.ctx.api.time_sample().await {
                    self.ctx.clock.add_sample(s);
                }
            }
            n += 1;
            tokio::time::sleep(Duration::from_secs(if n < 3 { 1 } else { 10 })).await;
        }
    }

    /// Every 5 s: start the audio sources and sensors placed agents read
    /// (a camera's own audio from its stream, else `AUDIO_SOURCES`), stop
    /// the rest. Their observations go to the agents with the shared clock's
    /// time, so fuse/compare rules line up sound, sensors and frames.
    async fn inputs_loop(self: Arc<Self>) {
        let ctx = self.ctx.clone();
        let here = self.here.clone();
        let feed = {
            let ctx = ctx.clone();
            let here = here.clone();
            move |source: &str, payload: nwagent::runtime::Payload| {
                let obs = nwagent::runtime::Observation { source: source.to_string(), ts_ms: ctx.clock.now_ms_i64(), payload };
                let events = ctx.agents.observe(&obs);
                if events.is_empty() {
                    return;
                }
                let cams = here.lock().unwrap().clone();
                for (id, rule) in ctx.agents.queue_events(events, |s| s.iter().find(|c| cams.contains(*c)).cloned()) {
                    log::warn!("Task agent {id}: rule {rule} fired on {source} but none of its cameras runs here");
                }
            }
        };
        let feed = Arc::new(feed);
        let f2 = feed.clone();
        let on_audio: Arc<dyn Fn(&str, f64, bool, Vec<(String, f64)>) + Send + Sync> =
            Arc::new(move |src, db, onset, classes| f2(src, nwagent::runtime::Payload::Audio { onset, rms_db: Some(db), classes }));
        let f3 = feed.clone();
        let on_sensor: crate::sensors::OnReading = Arc::new(move |src, values| f3(src, nwagent::runtime::Payload::Sensor { values }));
        let mut every = tokio::time::interval(Duration::from_secs(5));
        loop {
            every.tick().await;
            let urls: BTreeMap<String, Option<String>> = {
                let w = self.workers.lock().await;
                w.iter().map(|(k, c)| (k.clone(), c.config.lock().unwrap().rtsp_url.clone())).collect()
            };
            *here.lock().unwrap() = urls.keys().cloned().collect();
            let sources = ctx.agents.sources();
            let mut audio = BTreeMap::new();
            for s in &sources {
                let d = ctx.agents.demand(s);
                if !(d.has("audio_onset") || d.has("audio_classify")) {
                    continue;
                }
                let spec = urls.get(s).cloned().flatten().or_else(|| self.audio_sources.get(s).cloned());
                match spec {
                    Some(spec) => {
                        audio.insert(s.clone(), (spec, d.has("audio_classify")));
                    }
                    None => log::debug!("audio source {s}: not on this box"),
                }
            }
            self.audio.sync(audio, &ctx.cfg.ffmpeg_path, ctx.skills.audio.clone(), ctx.cfg.audio_min_score, on_audio.clone());
            self.sensors.sync(&sources, on_sensor.clone());
        }
    }

    fn sync_agents(&self) {
        let (started, stopped) = self.ctx.agents.sync(&self.ctx.api.agent_plans());
        for id in started {
            log::info!("Task agent {id} started");
        }
        for id in stopped {
            log::info!("Task agent {id} stopped");
        }
    }

    /// Once a second: time-driven agent rules (absence, schedules, rates),
    /// queued to the first of their cameras that runs here.
    async fn agent_tick_loop(self: Arc<Self>) {
        let mut every = tokio::time::interval(Duration::from_secs(1));
        loop {
            every.tick().await;
            if self.ctx.agents.is_empty() {
                continue;
            }
            let here: BTreeSet<String> = self.workers.lock().await.keys().cloned().collect();
            let now_ms = self.ctx.clock.now_ms_i64();
            for (id, rule) in self.ctx.agents.tick(now_ms, |sources| sources.iter().find(|s| here.contains(*s)).cloned()) {
                log::warn!("Task agent {id}: rule {rule} fired but none of its cameras runs here");
            }
        }
    }

    async fn cold_start(&self) -> Vec<CameraConfig> {
        match self.ctx.api.get_assignments().await {
            None => {
                log::info!("Backend unreachable at cold start; falling back to cameras.json");
                load_cameras_json(&self.ctx.cfg.cameras_config, self.ctx.cfg.idle_fps, self.ctx.cfg.active_fps)
            }
            Some(a) if a.is_empty() => {
                log::info!("Backend returned no assignments at cold start");
                Vec::new()
            }
            Some(a) => {
                self.sync_agents();
                a.iter().filter_map(|v| CameraConfig::from_assignment(v).map_err(|e| log::warn!("malformed assignment skipped: {e}")).ok()).collect()
            }
        }
    }

    async fn reconcile_loop(self: Arc<Self>) {
        loop {
            tokio::time::sleep(Duration::from_secs_f64(self.ctx.cfg.assignment_poll_interval)).await;
            self.reconcile_once().await;
        }
    }

    pub async fn reconcile_once(&self) {
        let Some(assignments) = self.ctx.api.get_assignments().await else {
            log::debug!("Reconcile: skipped (backend unreachable)");
            return;
        };
        self.sync_agents();
        let mut desired = BTreeMap::new();
        for a in &assignments {
            match CameraConfig::from_assignment(a) {
                Ok(c) => {
                    desired.insert(c.camera_id.clone(), c);
                }
                Err(e) => log::warn!("Reconcile: malformed assignment skipped: {e}"),
            }
        }
        let current: HashMap<String, String> = self.workers.lock().await.iter().map(|(k, w)| (k.clone(), w.stream_signature())).collect();
        let d = compute_diff(&current, &desired);
        if d == Diff::default() {
            return;
        }
        for id in d.stop.iter().chain(&d.restart) {
            self.stop_worker(id).await;
        }
        let changed: Vec<&String> = {
            let ws = self.workers.lock().await;
            d.update
                .iter()
                .filter(|id| {
                    let w = &ws[*id];
                    let same = *w.config.lock().unwrap() == desired[*id];
                    if !same {
                        w.update_config(desired[*id].clone());
                    }
                    !same
                })
                .collect()
        };
        self.rejected.lock().unwrap().retain(|id| desired.contains_key(id));
        for id in d.start.iter().chain(&d.restart) {
            self.start_worker(desired[id].clone()).await;
        }
        if !(d.start.is_empty() && d.stop.is_empty() && d.restart.is_empty() && changed.is_empty()) {
            log::info!(
                "Reconcile: started={} stopped={} restarted={} updated={} (active={})",
                d.start.len(),
                d.stop.len(),
                d.restart.len(),
                changed.len(),
                self.workers.lock().await.len()
            );
        }
    }

    async fn start_worker(&self, c: CameraConfig) {
        let mut ws = self.workers.lock().await;
        if ws.contains_key(&c.camera_id) {
            log::warn!("Worker already running for {}", c.camera_id);
            return;
        }
        let ceiling = self.capacity.lock().unwrap().capacity.max(self.ctx.cfg.max_cameras);
        if ws.len() >= ceiling {
            self.rejected.lock().unwrap().insert(c.camera_id.clone());
            log::warn!("Rejecting {} ({}): {} running, ceiling {ceiling}. Reported to backend for re-placement.", c.name, c.camera_id, ws.len());
            return;
        }
        let id = c.camera_id.clone();
        let w = Camera::new(self.ctx.clone(), c);
        w.start();
        ws.insert(id.clone(), w);
        self.rejected.lock().unwrap().remove(&id);
    }

    async fn stop_worker(&self, id: &str) {
        let w = self.workers.lock().await.remove(id);
        if let Some(w) = w {
            w.stop().await;
        }
    }

    async fn health_check(&self) {
        let mut dead = Vec::new();
        let mut cams = Vec::new();
        let mut utils = Vec::new();
        let workers: Vec<(String, Arc<Camera>)> = self.workers.lock().await.iter().map(|(k, v)| (k.clone(), v.clone())).collect();
        for (id, w) in &workers {
            utils.push(w.consume_utilisation());
            if !w.is_alive() {
                log::warn!("Worker dead: {id}");
                dead.push(id.clone());
            } else {
                cams.push(w.heartbeat_payload());
            }
        }
        let mean = if utils.is_empty() { 0.0 } else { utils.iter().sum::<f64>() / utils.len() as f64 };
        let (cap, source) = {
            let mut c = self.capacity.lock().unwrap();
            c.observe(cams.len(), mean);
            (c.capacity, c.source)
        };
        let factor = if workers.len() > cap { DEGRADED_LOAD_FACTOR } else { 1.0 };
        for (_, w) in &workers {
            w.set_load_factor(factor);
        }
        let rejected: Vec<String> = self.rejected.lock().unwrap().iter().cloned().collect();
        for id in &rejected {
            cams.push(json!({"camera_id": id, "status": "unassigned"}));
        }
        let (state, reason) = self.capacity.lock().unwrap().load_state(workers.len(), rejected.len());
        let outbox = self.ctx.outbox.clone();
        let backlog = tokio::task::spawn_blocking(move || outbox.stats()).await.ok();
        let system = self.system.lock().unwrap().read();
        let agents = self.agent_reports();
        let extra = json!({
            "edge_skills": self.ctx.skills.status(),
            "verify": self.ctx.broker.stats_json(),
            "clock": self.ctx.clock.status(),
            "inputs": {"audio": self.audio.ids(), "sensors": self.sensors.ids()},
        });
        self.ctx.api.send_heartbeat(cams, cap, source, state, reason, rejected.clone(), backlog, system, agents, extra).await;

        for id in &dead {
            let w = self.workers.lock().await.remove(id);
            if let Some(w) = w {
                let c = w.config.lock().unwrap().clone();
                log::info!("Restarting worker for {}", c.name);
                w.stop().await;
                self.start_worker(c).await;
            }
        }
        let n = self.workers.lock().await.len();
        let active = self.workers.lock().await.values().filter(|w| w.is_alive()).count();
        log::info!(
            "Health: {active}/{n} cameras active | capacity={cap} ({source}) util={mean:.2} state={state} rejected={} | vision: {}",
            rejected.len(),
            self.ctx.router.stats()
        );
    }

    async fn outbox_loop(self: Arc<Self>) {
        let ob = self.ctx.outbox.clone();
        let legacy = self.ctx.cfg.legacy_offline_queue_path.clone();
        let _ = tokio::task::spawn_blocking(move || ob.import_legacy(std::path::Path::new(&legacy))).await;
        loop {
            self.ctx.sender.drain(50).await;
            tokio::time::sleep(Duration::from_secs_f64(self.ctx.cfg.outbox_drain_interval_seconds)).await;
        }
    }

    async fn setup_loop(self: Arc<Self>) {
        let sem = Arc::new(Semaphore::new(MAX_CONCURRENT_SETUP_JOBS));
        loop {
            tokio::time::sleep(Duration::from_secs_f64(SETUP_POLL_INTERVAL)).await;
            // Jobs are popped destructively by the backend; a lost one is not
            // redelivered (the proposal stays pending until retried).
            let jobs = self.ctx.api.get_setup_jobs().await;
            let mut handles = Vec::new();
            for job in jobs {
                let (me, sem) = (self.clone(), sem.clone());
                handles.push(tokio::spawn(async move {
                    let _p = sem.acquire().await;
                    me.run_setup_job(job).await;
                }));
            }
            for h in handles {
                let _ = h.await;
            }
        }
    }

    async fn run_setup_job(&self, job: Value) {
        let Some(camera_id) = job.get("camera_id").and_then(|v| v.as_str()).map(str::to_string) else { return };
        let name = job.get("camera_name").and_then(|v| v.as_str()).unwrap_or(&camera_id).to_string();
        let frame_count = job.get("frame_count").and_then(|v| v.as_u64()).unwrap_or(10).max(1) as usize;
        let observe = job.get("observe_seconds").and_then(|v| v.as_f64()).unwrap_or(180.0);
        let Some(w) = self.workers.lock().await.get(&camera_id).cloned() else {
            self.ctx.api.post_setup_result(&camera_id, &json!({"error": "this camera is not running on this appliance"})).await;
            return;
        };
        let interval = (observe / frame_count as f64).max(1.0);
        let (fw, fh) = (self.ctx.cfg.frame_width, self.ctx.cfg.frame_height);
        let mut frames = Vec::new();
        for _ in 0..frame_count {
            if let Some((_, f)) = w.latest() {
                if let Ok(j) = tokio::task::spawn_blocking(move || nwframe::encode::jpeg(&f, fw, fh, 80)).await {
                    frames.push(j);
                }
            }
            tokio::time::sleep(Duration::from_secs_f64(interval)).await;
        }
        let mut usage = SetupUsage::default();
        let body = match analyze_scene(&self.ctx.router, &frames, &name, fw, fh, &mut usage).await {
            Ok(p) => json!({"proposal": p, "frame_width": fw, "frame_height": fh, "usage": usage.to_json()}),
            Err(e) => json!({"error": e, "usage": usage.to_json()}),
        };
        self.ctx.api.post_setup_result(&camera_id, &body).await;
        if body.get("proposal").is_some() {
            log::info!("[{name}] setup proposal submitted");
        }
    }
}

/// cameras.json cold-start fallback (`CAMERAS_CONFIG`).
pub fn load_cameras_json(path: &str, idle_fps: f64, active_fps: f64) -> Vec<CameraConfig> {
    let Ok(text) = std::fs::read_to_string(path) else {
        log::warn!("Camera config not found: {path}");
        return Vec::new();
    };
    let data: Value = match serde_json::from_str(&text) {
        Ok(d) => d,
        Err(e) => {
            log::warn!("Camera config {path} unreadable: {e}");
            return Vec::new();
        }
    };
    let mut out = Vec::new();
    for c in data.get("cameras").and_then(|v| v.as_array()).into_iter().flatten() {
        let mut c = c.clone();
        if c.get("timezone").is_none() {
            c["timezone"] = json!("Asia/Kolkata");
        }
        if c.get("idle_fps").is_none() {
            c["idle_fps"] = json!(idle_fps);
        }
        if c.get("active_fps").is_none() {
            c["active_fps"] = json!(active_fps);
        }
        match CameraConfig::from_assignment(&c) {
            Ok(cc) => out.push(cc),
            Err(e) => log::warn!("cameras.json entry skipped: {e}"),
        }
    }
    log::info!("Loaded {} camera configs from {path}", out.len());
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cam(id: &str, url: &str) -> CameraConfig {
        CameraConfig::from_assignment(&json!({"camera_id": id, "org_id": "o", "ingest_mode": "rtsp_pull", "rtsp_url": url})).unwrap()
    }

    #[test]
    fn diff() {
        let cur: HashMap<String, String> = [("a", cam("a", "u1")), ("b", cam("b", "u1")), ("c", cam("c", "u1"))].into_iter().map(|(k, c)| (k.to_string(), c.stream_signature())).collect();
        let want: BTreeMap<String, CameraConfig> = [cam("b", "u1"), cam("c", "u2"), cam("d", "u1")].into_iter().map(|c| (c.camera_id.clone(), c)).collect();
        let d = compute_diff(&cur, &want);
        assert_eq!(d.start, vec!["d"]);
        assert_eq!(d.stop, vec!["a"]);
        assert_eq!(d.restart, vec!["c"]);
        assert_eq!(d.update, vec!["b"]);
    }

    #[test]
    fn cameras_json() {
        let d = tempfile::tempdir().unwrap();
        let p = d.path().join("cameras.json");
        std::fs::write(&p, r#"{"cameras": [{"camera_id": "c", "org_id": "o", "name": "n", "ingest_mode": "rtsp_pull", "counting_lines": [{"name": "l", "x1": 0, "y1": 0, "x2": 1, "y2": 1}]}]}"#).unwrap();
        let c = load_cameras_json(p.to_str().unwrap(), 2.0, 6.0);
        assert_eq!(c[0].timezone, "Asia/Kolkata");
        assert_eq!(c[0].idle_fps, 2.0);
        assert_eq!(c[0].counting_lines.len(), 1);
    }
}
