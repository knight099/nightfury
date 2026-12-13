//! One camera: FFmpeg → nwframe frame loop → pose / YOLO / vision → events
//! (`camera_worker.py`, `event_packager.py`).

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use nwframe::frameloop::{self, ClipFormat, FrameLoop, LoopConfig, Sample};
use serde_json::{json, Value};
use tokio::io::AsyncWriteExt;
use tokio::sync::watch;

use crate::api::{Api, EVENT_SCHEMA_VERSION};
use crate::config::Config;
use crate::detection::{decide, zone_for_bbox, Decision, Model, ZoneCache};
use crate::ingest::Ingest;
use crate::models::{scale_zones, CameraConfig, DetectedEvent, Zone};
use crate::outbox::{Delivery, Outbox, Sender};
use crate::reid::Describer;
use crate::tracking::{advance, sequence_event, Footfall, Occupancy, PersonDown, PersonTracker};
use crate::vision::Router;

/// What every camera shares.
pub struct Ctx {
    pub cfg: Arc<Config>,
    pub api: Arc<Api>,
    pub router: Arc<Router>,
    pub yolo: Option<Arc<Model>>,
    pub pose: Option<Arc<Model>>,
    pub zones: Arc<ZoneCache>,
    pub describer: Arc<Describer>,
    pub outbox: Arc<Outbox>,
    pub sender: Arc<Sender>,
    pub agents: Arc<crate::agents::AgentHost>,
    pub skills: Arc<crate::skills::Skills>,
    pub broker: Arc<crate::broker::Broker>,
    pub clock: Arc<crate::clock::Clock>,
}

/// What `package` adds beyond the detection: agent metadata, and a clip cut
/// from the segment recorder instead of the frame ring.
#[derive(Default)]
pub struct Extras {
    pub metadata: Option<Value>,
    pub clip: Option<Vec<u8>>,
}

#[derive(Default)]
struct Stats {
    frames_before: u64,
    events_detected: u64,
    gemini_calls: u64,
    gemini_skipped: u64,
    yolo_calls: u64,
    yolo_gated_frames: u64,
    yolo_fastpath_events: u64,
    pose_calls: u64,
    sequence_events: u64,
    agent_events: u64,
    agent_verify_rejected: u64,
    errors: Vec<String>,
    analysis_seconds: f64,
    window_start: f64,
    using_substream: bool,
    decoder: String,
    streaming: bool,
}

/// Per-camera state that outlives one FFmpeg process.
struct Analysis {
    tracker: PersonTracker,
    down: PersonDown,
    footfall: Footfall,
    occupancy: Option<Occupancy>,
    /// Every-class tracker, run only when a task agent needs tracks.
    objects: crate::tracking::Tracker,
    gemini_last: f64,
    gemini_day: String,
    gemini_today: u32,
}

pub struct Camera {
    ctx: Arc<Ctx>,
    pub config: Mutex<CameraConfig>,
    stats: Mutex<Stats>,
    analysis: Mutex<Analysis>,
    frame_loop: Mutex<Option<FrameLoop>>,
    recorder: Mutex<Option<Arc<crate::recorder::Recorder>>>,
    /// (last check, rates applied) for the demand scheduler.
    demand_seen: Mutex<(f64, Option<(f64, f64)>)>,
    load_factor: Mutex<f64>,
    running: AtomicBool,
    stop_tx: watch::Sender<bool>,
    tasks: Mutex<Vec<tokio::task::JoinHandle<()>>>,
}

fn now() -> f64 {
    frameloop::now()
}


impl Camera {
    pub fn new(ctx: Arc<Ctx>, cam: CameraConfig) -> Arc<Camera> {
        let cfg = &ctx.cfg;
        let analysis = Analysis {
            tracker: PersonTracker::new(cfg.track_iou_threshold, cfg.track_ttl_seconds),
            down: PersonDown::new(cfg.person_down_seconds, cfg.person_down_min_samples),
            footfall: Footfall::from_config(&cam.counting_lines),
            occupancy: Occupancy::for_camera(&cam),
            objects: crate::tracking::Tracker::new(0.8, 30, 5),
            gemini_last: 0.0,
            gemini_day: String::new(),
            gemini_today: 0,
        };
        let (stop_tx, _) = watch::channel(false);
        Arc::new(Camera {
            ctx,
            config: Mutex::new(cam),
            stats: Mutex::new(Stats { window_start: now(), ..Default::default() }),
            analysis: Mutex::new(analysis),
            frame_loop: Mutex::new(None),
            recorder: Mutex::new(None),
            demand_seen: Mutex::new((0.0, None)),
            load_factor: Mutex::new(1.0),
            running: AtomicBool::new(false),
            stop_tx,
            tasks: Mutex::new(Vec::new()),
        })
    }

    pub fn name(&self) -> String {
        self.config.lock().unwrap().name.clone()
    }

    pub fn start(self: &Arc<Self>) {
        self.running.store(true, Ordering::SeqCst);
        let me = self.clone();
        let run = tokio::spawn(async move { me.run().await });
        let me = self.clone();
        let latest = tokio::spawn(async move { me.latest_frame_loop().await });
        self.tasks.lock().unwrap().extend([run, latest]);
        log::info!("[{}] Worker started (Rust pipeline)", self.name());
    }

    pub async fn stop(&self) {
        self.running.store(false, Ordering::SeqCst);
        let _ = self.stop_tx.send(true);
        if let Some(fl) = self.frame_loop.lock().unwrap().as_ref() {
            fl.close();
        }
        let tasks: Vec<_> = self.tasks.lock().unwrap().drain(..).collect();
        for t in tasks {
            t.abort();
            let _ = t.await;
        }
        log::info!("[{}] Worker stopped", self.name());
    }

    pub fn is_alive(&self) -> bool {
        self.running.load(Ordering::SeqCst) && self.tasks.lock().unwrap().first().is_some_and(|t| !t.is_finished())
    }

    pub fn set_load_factor(&self, f: f64) {
        *self.load_factor.lock().unwrap() = f;
        if let Some(fl) = self.frame_loop.lock().unwrap().as_ref() {
            fl.set_load_factor(f);
        }
    }

    pub fn stream_signature(&self) -> String {
        self.config.lock().unwrap().stream_signature()
    }

    /// Non-stream fields in place; the supervisor restarts on stream changes.
    pub fn update_config(&self, new: CameraConfig) {
        let mut cur = self.config.lock().unwrap();
        let mut a = self.analysis.lock().unwrap();
        if new.step_sequence != cur.step_sequence || new.detection_zones != cur.detection_zones {
            a.tracker.reset_sequences();
        }
        let set = |v: &Vec<String>| v.iter().cloned().collect::<std::collections::BTreeSet<_>>();
        if new.detection_zones != cur.detection_zones || set(&new.enabled_events) != set(&cur.enabled_events) {
            a.occupancy = Occupancy::for_camera(&new);
        }
        if new.counting_lines != cur.counting_lines {
            a.footfall = Footfall::from_config(&new.counting_lines);
        }
        log::info!("[{}] config updated (sensitivity={}, events={:?}, zones={})", new.name, new.sensitivity, new.enabled_events, new.detection_zones.len());
        *cur = new;
    }

    /// The newest decoded frame as (seq, BGR bytes).
    pub fn latest(&self) -> Option<(u64, Arc<Vec<u8>>)> {
        self.frame_loop.lock().unwrap().as_ref().and_then(|f| f.latest())
    }

    fn frames_processed(&self) -> u64 {
        let cur = self.frame_loop.lock().unwrap().as_ref().map(|f| f.stats().frames).unwrap_or(0);
        self.stats.lock().unwrap().frames_before + cur
    }

    pub fn consume_utilisation(&self) -> f64 {
        let mut s = self.stats.lock().unwrap();
        let t = now();
        let elapsed = t - s.window_start;
        let a = s.analysis_seconds;
        s.analysis_seconds = 0.0;
        s.window_start = t;
        if elapsed <= 0.0 { 0.0 } else { a / elapsed }
    }

    fn error(&self, e: impl ToString) {
        let mut s = self.stats.lock().unwrap();
        s.errors.push(e.to_string().chars().take(100).collect());
        let n = s.errors.len();
        if n > 20 {
            s.errors.drain(..n - 20);
        }
    }

    pub fn heartbeat_payload(&self) -> Value {
        let cam = self.config.lock().unwrap().clone();
        let fl = self.frame_loop.lock().unwrap().clone();
        let (buffer, sampler) = match &fl {
            Some(f) => (f.buffer_duration(), if f.stats().active { "active" } else { "idle" }),
            None => (0.0, "idle"),
        };
        let frames = self.frames_processed();
        let (footfall, occupancy) = {
            let mut a = self.analysis.lock().unwrap();
            let ff = if a.footfall.has_lines() { a.footfall.drain() } else { json!({}) };
            let oc = a.occupancy.as_mut().map(|o| o.drain()).unwrap_or(json!({}));
            (ff, oc)
        };
        let s = self.stats.lock().unwrap();
        let online = self.running.load(Ordering::SeqCst) && s.streaming;
        let errors: Vec<&String> = s.errors.iter().rev().take(5).collect::<Vec<_>>().into_iter().rev().collect();
        json!({
            "camera_id": cam.camera_id,
            "status": if online { "online" } else { "error" },
            "frames_processed": frames,
            "events_detected": s.events_detected,
            "gemini_calls": s.gemini_calls,
            "gemini_skipped": s.gemini_skipped,
            "using_substream": s.using_substream,
            "decoder": s.decoder,
            "yolo_calls": s.yolo_calls,
            "yolo_gated_frames": s.yolo_gated_frames,
            "yolo_fastpath_events": s.yolo_fastpath_events,
            "pose_calls": s.pose_calls,
            "sequence_events": s.sequence_events,
            "agent_events": s.agent_events,
            "agent_verify_rejected": s.agent_verify_rejected,
            "recording": self.recorder.lock().unwrap().as_ref().is_some_and(|r| r.running()),
            "buffer_duration": buffer,
            "sampler_state": sampler,
            "frame_loop": "rust",
            "pipeline": "nwpipe",
            "errors": errors,
            "footfall": footfall,
            "occupancy": occupancy,
            "ai_usage": self.ctx.router.usage.drain(&cam.camera_id),
        })
    }

    async fn sleep_or_stop(&self, secs: f64) -> bool {
        let mut rx = self.stop_tx.subscribe();
        if *rx.borrow() {
            return false;
        }
        tokio::select! {
            _ = tokio::time::sleep(Duration::from_secs_f64(secs)) => self.running.load(Ordering::SeqCst),
            _ = rx.changed() => false,
        }
    }

    async fn run(self: Arc<Self>) {
        let cfg = self.ctx.cfg.clone();
        let cam = self.config.lock().unwrap().clone();
        let mut ingest = Ingest::new(&cam, &cfg);
        let clip_format = ClipFormat::parse(&cfg.clip_format).unwrap_or(ClipFormat::Yuv420p);
        while self.running.load(Ordering::SeqCst) {
            let out = match ingest.start() {
                Ok(o) => o,
                Err(e) => {
                    log::error!("[{}] FFmpeg failed to start: {e}", cam.name);
                    self.error(format!("ffmpeg: {e}"));
                    match ingest.next_attempt(0) {
                        Some(w) if self.sleep_or_stop(w.max(1.0)).await => continue,
                        _ => break,
                    }
                }
            };
            {
                let mut s = self.stats.lock().unwrap();
                s.using_substream = ingest.substream.is_some();
                s.decoder = ingest.decoder();
                s.streaming = true;
            }
            let c = self.config.lock().unwrap().clone();
            let lc = LoopConfig {
                ring_frames: (cfg.max_decode_fps as usize) * 6,
                jpeg_quality: cfg.clip_jpeg_quality,
                motion_threshold: cfg.motion_threshold,
                pixel_threshold: cfg.motion_pixel_threshold,
                idle_fps: c.idle_fps,
                active_fps: c.active_fps,
                no_motion_timeout: cfg.no_motion_timeout,
                clip_format,
                ..LoopConfig::new(cfg.frame_width, cfg.frame_height)
            };
            let fl = match FrameLoop::start(out, lc) {
                Ok(f) => f,
                Err(e) => {
                    log::error!("[{}] frame loop failed: {e}", cam.name);
                    break;
                }
            };
            fl.set_load_factor(*self.load_factor.lock().unwrap());
            *self.frame_loop.lock().unwrap() = Some(fl.clone());

            while self.running.load(Ordering::SeqCst) {
                let f2 = fl.clone();
                let got = tokio::task::spawn_blocking(move || f2.next_sample(1.0)).await.ok().flatten();
                match got {
                    Some(sample) => {
                        self.drain_agent_ticks(&fl).await;
                        if let Err(e) = self.process(&fl, sample).await {
                            log::error!("[{}] Pipeline error: {e}", cam.name);
                            self.error(e);
                            tokio::time::sleep(Duration::from_secs(1)).await;
                        }
                    }
                    None if fl.eof() => break,
                    None => {
                        self.drain_agent_ticks(&fl).await;
                        if !ingest.is_running() && fl.eof() {
                            break;
                        }
                    }
                }
            }
            fl.close();
            ingest.stop();
            let frames = fl.stats().frames;
            {
                let mut s = self.stats.lock().unwrap();
                s.frames_before += frames;
                s.streaming = false;
            }
            *self.frame_loop.lock().unwrap() = None;
            if !self.running.load(Ordering::SeqCst) {
                break;
            }
            match ingest.next_attempt(frames) {
                Some(w) if w == 0.0 || self.sleep_or_stop(w).await => {}
                _ => {
                    self.error("stream_lost");
                    break;
                }
            }
        }
        self.running.store(false, Ordering::SeqCst);
    }

    fn gemini_budget_ok(&self, t: f64) -> bool {
        let cfg = &self.ctx.cfg;
        let mut a = self.analysis.lock().unwrap();
        let day = chrono::DateTime::from_timestamp(t as i64, 0).map(|d| d.format("%Y-%m-%d").to_string()).unwrap_or_default();
        if day != a.gemini_day {
            a.gemini_day = day;
            a.gemini_today = 0;
        }
        if a.gemini_today >= cfg.gemini_daily_cap_per_camera || t - a.gemini_last < cfg.gemini_min_interval_seconds {
            return false;
        }
        a.gemini_last = t;
        a.gemini_today += 1;
        true
    }

    async fn process(self: &Arc<Self>, fl: &FrameLoop, sample: Sample) -> Result<(), String> {
        let started = now();
        let cfg = self.ctx.cfg.clone();
        let (w, h) = (cfg.frame_width, cfg.frame_height);
        let cam = self.config.lock().unwrap().clone();
        let zones: Vec<Zone> = scale_zones(&cam.detection_zones, w, h);
        let frame = Arc::new(sample.frame);
        let result = self.analyse(fl, &cam, &zones, frame, w, h).await;
        self.stats.lock().unwrap().analysis_seconds += now() - started;
        result
    }

    async fn analyse(self: &Arc<Self>, fl: &FrameLoop, cam: &CameraConfig, zones: &[Zone], frame: Arc<Vec<u8>>, w: usize, h: usize) -> Result<(), String> {
        let cfg = self.ctx.cfg.clone();
        let watch_down = cam.enabled("person_down");
        let demand = self.ctx.agents.demand(&cam.camera_id);
        let agents_here = !demand.skills.is_empty();
        let mut agent_tracks: Vec<(i64, [f64; 4], String)> = Vec::new();
        if let Some(pose) = self.ctx.pose.clone().filter(|_| cfg.pose_enabled && (!cam.step_sequence.is_empty() || watch_down || demand.has("pose"))) {
            self.stats.lock().unwrap().pose_calls += 1;
            let f = frame.clone();
            let poses = tokio::task::spawn_blocking(move || pose.poses(&f, w, h)).await.map_err(|e| e.to_string())?;
            if let Ok(poses) = poses {
                let t = now();
                let mut events = Vec::new();
                {
                    let mut a = self.analysis.lock().unwrap();
                    let tracks = a.tracker.update(&poses, t);
                    if agents_here {
                        agent_tracks = tracks.iter().map(|tr| (tr.id, tr.pose.bbox.xyxy(), tr.pose.label.to_string())).collect();
                    }
                    if watch_down {
                        events.extend(a.down.update(&tracks, t));
                    }
                    if !cam.step_sequence.is_empty() {
                        for tr in &tracks {
                            let zone = zone_for_bbox(&tr.pose.bbox, zones);
                            let st = a.tracker.sequence(tr.id);
                            let idx = st.current.min(cam.step_sequence.len().saturating_sub(1));
                            if let Some(e) = advance(st, &cam.step_sequence, zone.as_deref(), tr.pose.label, t) {
                                self.stats.lock().unwrap().sequence_events += 1;
                                events.push(sequence_event(e, &tr.pose.bbox, cam.step_sequence[idx].get("max_seconds")));
                            }
                        }
                    }
                }
                for e in events {
                    self.emit(fl, cam, e, &frame, w, h).await;
                }
            }
        }

        if let Some(yolo) = self.ctx.yolo.clone().filter(|_| cfg.yolo_enabled) {
            self.stats.lock().unwrap().yolo_calls += 1;
            let f = frame.clone();
            match tokio::task::spawn_blocking(move || yolo.detect(&f, w, h)).await.map_err(|e| e.to_string())? {
                Err(e) => log::warn!("[{}] YOLO inference error on this frame ({e}); escalating instead of dropping", cam.name),
                Ok(dets) => {
                    if agents_here {
                        let d: Vec<(String, f64, [f64; 4])> = dets.iter().map(|d| (d.coco_class.clone(), d.confidence, d.bbox.xyxy())).collect();
                        self.observe_agents(fl, cam, &demand, d, &agent_tracks, &frame, w, h).await?;
                    }
                    let people: Vec<_> = dets.iter().filter(|d| d.coco_class == "person").map(|d| d.bbox.clone()).collect();
                    let crowd = {
                        let mut a = self.analysis.lock().unwrap();
                        a.footfall.update(&people);
                        a.occupancy.as_mut().map(|o| o.update(&people, now(), zones)).unwrap_or_default()
                    };
                    for e in crowd {
                        self.emit(fl, cam, e, &frame, w, h).await;
                    }
                    match decide(&dets, cam, zones, &self.ctx.zones, cfg.yolo_fastpath_confidence, cfg.yolo_escalate_floor) {
                        Decision::Drop => {
                            self.stats.lock().unwrap().yolo_gated_frames += 1;
                            return Ok(());
                        }
                        Decision::Emit(events) => {
                            self.stats.lock().unwrap().yolo_fastpath_events += events.len() as u64;
                            for e in events {
                                self.emit(fl, cam, e, &frame, w, h).await;
                            }
                            return Ok(());
                        }
                        Decision::Escalate => {}
                    }
                }
            }
        }

        if !self.gemini_budget_ok(now()) {
            self.stats.lock().unwrap().gemini_skipped += 1;
            return Ok(());
        }
        let f = frame.clone();
        let jpeg = tokio::task::spawn_blocking(move || nwframe::encode::jpeg(&f, w, h, 80)).await.map_err(|e| e.to_string())?;
        self.stats.lock().unwrap().gemini_calls += 1;
        for e in self.ctx.router.analyze(&jpeg, cam, w, h).await {
            self.emit(fl, cam, e, &frame, w, h).await;
        }
        Ok(())
    }

    /// The demand-driven part of a sample: only the skills the agents on this
    /// camera need (open-vocabulary classes, object tracks, plates, scene
    /// scores), then one observation into every agent that reads it.
    #[allow(clippy::too_many_arguments)]
    async fn observe_agents(
        self: &Arc<Self>, fl: &FrameLoop, cam: &CameraConfig, demand: &crate::agents::Demand, mut d: Vec<(String, f64, [f64; 4])>,
        pose_tracks: &[(i64, [f64; 4], String)], frame: &Arc<Vec<u8>>, w: usize, h: usize,
    ) -> Result<(), String> {
        let skills = self.ctx.skills.clone();
        if let Some(ov) = skills.open_vocab.clone().filter(|_| demand.has("open_vocab")) {
            let wanted: Vec<String> = demand.open_classes().into_iter().filter(|c| ov.knows(c)).collect();
            if !wanted.is_empty() {
                let f = frame.clone();
                match tokio::task::spawn_blocking(move || ov.detect(&f, w, h, &wanted)).await.map_err(|e| e.to_string())? {
                    Ok(found) => d.extend(found.into_iter().map(|(c, p, b)| (c, p as f64, [b[0] as f64, b[1] as f64, b[2] as f64, b[3] as f64]))),
                    Err(e) => log::warn!("[{}] open-vocabulary detector failed: {e}", cam.name),
                }
            }
        }
        let objects: Vec<(i64, [f64; 4])> = if demand.has("track") {
            let boxes: Vec<[f64; 4]> = d.iter().map(|x| x.2).collect();
            self.analysis.lock().unwrap().objects.update(&boxes).into_iter().map(|(b, id)| (id, b)).collect()
        } else {
            Vec::new()
        };
        let mut texts: Vec<Option<String>> = Vec::new();
        if let Some(pr) = skills.plates.clone().filter(|_| demand.has("plate_ocr")) {
            let idx: Vec<usize> = d.iter().enumerate().filter(|(_, x)| ["car", "truck", "bus", "motorcycle"].contains(&x.0.as_str())).map(|(i, _)| i).collect();
            if !idx.is_empty() {
                let boxes: Vec<[f64; 4]> = idx.iter().map(|&i| d[i].2).collect();
                let f = frame.clone();
                let reads = tokio::task::spawn_blocking(move || pr.read(&f, w, h, &boxes)).await.map_err(|e| e.to_string())?;
                texts = vec![None; d.len()];
                for (i, r) in idx.into_iter().zip(reads) {
                    texts[i] = r.map(|(t, _)| t);
                }
            }
        }
        let mut scene = std::collections::BTreeMap::new();
        if let Some(se) = skills.scene.clone().filter(|_| demand.has("scene_embed") && !demand.prompts.is_empty()) {
            let wanted: Vec<String> = demand.prompts.iter().cloned().collect();
            let f = frame.clone();
            match tokio::task::spawn_blocking(move || se.score(&f, w, h, &wanted)).await.map_err(|e| e.to_string())? {
                Ok(sc) => scene = sc,
                Err(e) => log::warn!("[{}] scene embedder failed: {e}", cam.name),
            }
        }
        let obs = crate::agents::frame_observation_full(&cam.camera_id, self.ctx.clock.now_ms_i64(), w, h, &d, pose_tracks, &objects, &texts, scene);
        let fired = self.ctx.agents.observe(&obs);
        let dets = match &obs.payload {
            nwagent::Payload::Frame { detections, .. } => detections.clone(),
            _ => Vec::new(),
        };
        for e in fired {
            self.emit_agent(fl, cam, e, frame, w, h, &dets).await;
        }
        Ok(())
    }

    /// A task agent's emission: boxes of the tracks it names, templated text,
    /// agent metadata; the escalation broker's verdict when the rule asks for
    /// one ("no" drops the event); a longer clip from the segment recorder
    /// when the rule's window is longer than the frame ring.
    #[allow(clippy::too_many_arguments)]
    async fn emit_agent(
        self: &Arc<Self>, fl: &FrameLoop, cam: &CameraConfig, ev: crate::agents::AgentEvent, frame: &Arc<Vec<u8>>, w: usize, h: usize,
        dets: &[nwagent::Detection],
    ) {
        let e = ev.emission.clone();
        let boxes: Vec<crate::models::BoundingBox> = dets
            .iter()
            .filter(|d| d.track_id.is_some_and(|t| e.track_ids.contains(&t)))
            .map(|d| crate::models::BoundingBox::new(d.bbox[0] as i64, d.bbox[1] as i64, d.bbox[2] as i64, d.bbox[3] as i64, &d.class))
            .collect();
        let mut metadata = ev.metadata();
        if let Some(q) = e.verify.clone() {
            let v = self.verify(cam, &ev, &q, frame, w, h, &boxes).await;
            metadata["verification"] = v.to_json();
            if v.rejects() {
                self.stats.lock().unwrap().agent_verify_rejected += 1;
                log::info!("[{}] task agent {} rule {}: cloud check said no ({}); dropped", cam.name, e.agent, e.rule_id, v.reason);
                return;
            }
        }
        self.stats.lock().unwrap().agent_events += 1;
        let event = DetectedEvent {
            event_type: e.event_type.clone(),
            confidence: e.confidence,
            severity: e.severity.clone(),
            description: crate::agents::describe(&e),
            bounding_boxes: boxes,
            zone: None,
            ai_model: Some(format!("agent:{}", e.agent)),
        };
        let recorder = self.recorder.lock().unwrap().clone().filter(|r| r.running());
        let window_ms = e.pre_ms + e.post_ms;
        match recorder {
            Some(rec) if window_ms > 6_000 => {
                // Wait until the window has been written (plus one segment so
                // the file holding its end is closed), then cut it.
                let me = self.clone();
                let (fl, cam, frame) = (fl.clone(), cam.clone(), frame.clone());
                tokio::spawn(async move {
                    let ts = e.ts_ms as f64 / 1000.0;
                    let ready = ts + e.post_ms as f64 / 1000.0 + rec.segment_seconds() as f64 + 1.0;
                    let wait = (ready - now()).clamp(0.0, 600.0);
                    tokio::time::sleep(Duration::from_secs_f64(wait)).await;
                    let clip = rec.cut(ts - e.pre_ms as f64 / 1000.0, ts + e.post_ms as f64 / 1000.0).await;
                    me.emit_with(&fl, &cam, event, &frame, w, h, Extras { metadata: Some(metadata), clip }).await;
                });
            }
            _ => self.emit_with(fl, cam, event, frame, w, h, Extras { metadata: Some(metadata), clip: None }).await,
        }
    }

    /// The escalation broker: cache, buckets, crops grid, provider cascade, metering.
    #[allow(clippy::too_many_arguments)]
    async fn verify(
        self: &Arc<Self>, cam: &CameraConfig, ev: &crate::agents::AgentEvent, question: &str, frame: &Arc<Vec<u8>>, w: usize, h: usize,
        boxes: &[crate::models::BoundingBox],
    ) -> crate::broker::Verdict {
        use crate::broker::{cache_key, grid, padded, parse_verdict, prompt, Gate, Verdict};
        let e = &ev.emission;
        let key = cache_key(&ev.agent_id, &e.rule_id, &cam.camera_id, &e.track_ids);
        match self.ctx.broker.gate(&key, &ev.agent_id, now()) {
            Gate::Cached(v) => return v,
            Gate::Throttled => return Verdict::unverified("throttled on this box"),
            Gate::Ask => {}
        }
        let regions: Vec<[usize; 4]> = boxes.iter().filter_map(|b| padded(b.xyxy(), w, h)).collect();
        let f = frame.clone();
        let images = tokio::task::spawn_blocking(move || {
            let mut out = Vec::new();
            if let Some((g, gw, gh)) = grid(&f, w, &regions, 256) {
                out.push(nwframe::encode::jpeg(&g, gw, gh, 85));
            }
            out.push(nwframe::encode::jpeg(&f, w, h, 75));
            out
        })
        .await
        .unwrap_or_default();
        if images.is_empty() {
            return Verdict::unverified("no image");
        }
        let text = prompt(question, &e.agent, &e.rule_id, images.len() - 1);
        let mut usage = crate::vision::SetupUsage::default();
        let v = match self.ctx.router.text_with_images(&text, &images, &mut usage).await {
            Ok(t) => {
                let (answer, reason) = parse_verdict(&t);
                Verdict { answer, reason, provider: usage.provider.clone(), model: usage.model.clone(), cached: false }
            }
            Err(_) => Verdict::unverified("no vision provider answered"),
        };
        if let Some(m) = &usage.model {
            let provider = usage.provider.clone().unwrap_or_else(|| "gemini".into());
            self.ctx.router.usage.record(&cam.camera_id, &provider, m, usage.input_tokens, usage.output_tokens);
        }
        self.ctx.broker.remember(&key, &v, now());
        v
    }

    /// Demand scheduler + recorder, at most every 5 s: sampling rates raised
    /// to what the agents here need; the segment recorder on while one of
    /// them asks for a longer window (or always, or never: SEGMENT_RECORDER).
    fn apply_demand(self: &Arc<Self>, fl: &FrameLoop) {
        let t = now();
        let cam = self.config.lock().unwrap().clone();
        {
            let mut seen = self.demand_seen.lock().unwrap();
            if t - seen.0 < 5.0 {
                return;
            }
            seen.0 = t;
            let demand = self.ctx.agents.demand(&cam.camera_id);
            let rates = demand.rates(cam.idle_fps, cam.active_fps);
            if seen.1 != Some(rates) {
                fl.set_rates(rates.0, rates.1);
                if seen.1.is_some() || rates != (cam.idle_fps, cam.active_fps) {
                    log::info!("[{}] sampling {:.1}/{:.1} fps (idle/active) for task agents", cam.name, rates.0, rates.1);
                }
                seen.1 = Some(rates);
            }
            let cfg = &self.ctx.cfg;
            let want = match cfg.segment_recorder.as_str() {
                "on" => true,
                "off" => false,
                _ => demand.record_s > 6.0,
            } && cam.rtsp_url.is_some();
            let mut rec = self.recorder.lock().unwrap();
            match (want, rec.is_some()) {
                (true, false) => {
                    *rec = Some(Arc::new(crate::recorder::Recorder::new(
                        &cfg.nightwatch_state_dir, &cam.camera_id, &cfg.ffmpeg_path, cfg.segment_seconds, cfg.segment_keep_minutes.max(demand.record_s / 60.0 * 2.0), cfg.segment_max_mb,
                    )));
                    log::info!("[{}] segment recorder on (kept on this box only)", cam.name);
                }
                (false, true) => {
                    if let Some(r) = rec.take() {
                        r.clear();
                    }
                    log::info!("[{}] segment recorder off; recording deleted", cam.name);
                }
                _ => {}
            }
            if let (Some(r), Some(url)) = (rec.as_ref(), cam.rtsp_url.as_deref()) {
                r.ensure(url);
                r.prune(t);
            }
        }
    }

    /// Emissions queued by the supervisor's tick for this camera.
    async fn drain_agent_ticks(self: &Arc<Self>, fl: &FrameLoop) {
        self.apply_demand(fl);
        let cam = self.config.lock().unwrap().clone();
        let pending = self.ctx.agents.take_pending(&cam.camera_id);
        if pending.is_empty() {
            return;
        }
        let Some((_, frame)) = fl.latest() else { return };
        let (w, h) = (self.ctx.cfg.frame_width, self.ctx.cfg.frame_height);
        for e in pending {
            self.emit_agent(fl, &cam, e, &frame, w, h, &[]).await;
        }
    }

    /// Persist the event to the outbox, then try to deliver it.
    async fn emit(self: &Arc<Self>, fl: &FrameLoop, cam: &CameraConfig, event: DetectedEvent, frame: &Arc<Vec<u8>>, w: usize, h: usize) {
        self.emit_with(fl, cam, event, frame, w, h, Extras::default()).await
    }

    #[allow(clippy::too_many_arguments)]
    async fn emit_with(self: &Arc<Self>, fl: &FrameLoop, cam: &CameraConfig, event: DetectedEvent, frame: &Arc<Vec<u8>>, w: usize, h: usize, extra: Extras) {
        self.stats.lock().unwrap().events_detected += 1;
        match package(&self.ctx, fl, cam, &event, frame.clone(), w, h, extra).await {
            Ok(id) => {
                let sender = self.ctx.sender.clone();
                let name = cam.name.clone();
                tokio::spawn(async move {
                    match sender.deliver(&id).await {
                        Delivery::Sent => log::info!("[{name}] Event posted: {} ({:.0}%) — {}", event.event_type, event.confidence * 100.0, event.description),
                        Delivery::Retry => log::info!("[{name}] Event {id} queued in outbox for retry"),
                        _ => {}
                    }
                });
            }
            Err(e) => log::error!("[{}] could not persist event locally: {e}", cam.name),
        }
    }

    async fn latest_frame_loop(self: Arc<Self>) {
        let cfg = self.ctx.cfg.clone();
        let mut last: Option<u64> = None;
        while self.sleep_or_stop(cfg.latest_frame_interval_seconds).await {
            let Some((seq, frame)) = self.latest() else { continue };
            if Some(seq) == last {
                continue;
            }
            let (w, h, q) = (cfg.frame_width, cfg.frame_height, cfg.latest_frame_quality);
            let Ok(webp) = tokio::task::spawn_blocking(move || nwframe::encode::webp(&frame, w, h, q)).await else { continue };
            let id = self.config.lock().unwrap().camera_id.clone();
            match self.ctx.api.upload(&format!("latest/{id}.webp"), webp, "image/webp").await {
                Ok(_) => last = Some(seq),
                Err(e) => log::warn!("[{}] latest-frame upload failed: {e}", self.name()),
            }
        }
    }
}

/// Clip FFmpeg input arguments for the ring's storage format.
pub fn clip_input_args(format: ClipFormat, w: usize, h: usize, fps: u32) -> Vec<String> {
    let mut a: Vec<String> = match format {
        ClipFormat::Jpeg => ["-f", "image2pipe", "-c:v", "mjpeg"].map(String::from).to_vec(),
        ClipFormat::Yuv420p => vec!["-f".into(), "rawvideo".into(), "-pix_fmt".into(), "yuv420p".into(), "-s".into(), format!("{w}x{h}")],
    };
    a.extend(["-r".into(), fps.to_string()]);
    a
}

/// H.264 MP4 from the ring's last 5 s (None under 20 frames or on failure).
pub async fn encode_clip(ffmpeg: &str, args: Vec<String>, data: Vec<u8>, count: usize, tmp_dir: &std::path::Path) -> Option<Vec<u8>> {
    if count < 20 {
        return None;
    }
    let out = tmp_dir.join(format!("clip-{}.mp4", uuid::Uuid::new_v4()));
    let mut cmd = tokio::process::Command::new(ffmpeg);
    cmd.arg("-y").args(&args).args(["-i", "pipe:0", "-c:v", "libx264", "-crf", "28", "-preset", "fast", "-movflags", "+faststart", "-an"]);
    cmd.arg(&out).stdin(std::process::Stdio::piped()).stdout(std::process::Stdio::null()).stderr(std::process::Stdio::piped());
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            log::warn!("Clip cutting failed: {e}");
            return None;
        }
    };
    let mut stdin = child.stdin.take()?;
    let writer = tokio::spawn(async move {
        let _ = stdin.write_all(&data).await;
        drop(stdin);
    });
    let res = child.wait_with_output().await;
    let _ = writer.await;
    let bytes = match res {
        Ok(o) if o.status.success() => tokio::fs::read(&out).await.ok(),
        Ok(o) => {
            log::warn!("FFmpeg clip encoding failed: {}", String::from_utf8_lossy(&o.stderr).chars().take(200).collect::<String>());
            None
        }
        Err(e) => {
            log::warn!("Clip cutting failed: {e}");
            None
        }
    };
    let _ = tokio::fs::remove_file(&out).await;
    bytes
}

pub fn label(b: &crate::models::BoundingBox, confidence: f64) -> String {
    format!("{} {:.0}%", b.label, confidence * 100.0)
}

/// Snapshot, clip and payload into the outbox; returns the event id.
#[allow(clippy::too_many_arguments)]
pub async fn package(ctx: &Ctx, fl: &FrameLoop, cam: &CameraConfig, event: &DetectedEvent, frame: Arc<Vec<u8>>, w: usize, h: usize, extra: Extras) -> Result<String, String> {
    let event_id = uuid::Uuid::new_v4().to_string();
    let ts = chrono::Utc::now();
    let base = format!("{}/{}/{}/{}", cam.org_id, ts.format("%Y/%m/%d"), cam.camera_id, event_id);

    let boxes: Vec<(i64, i64, i64, i64, String)> = event.bounding_boxes.iter().map(|b| (b.x1, b.y1, b.x2, b.y2, label(b, event.confidence))).collect();
    let f = frame.clone();
    let snapshot = tokio::task::spawn_blocking(move || {
        let mut img = f.as_ref().clone();
        nwframe::encode::annotate(&mut img, w, h, &boxes);
        nwframe::encode::webp(&img, w, h, 85.0)
    })
    .await
    .map_err(|e| e.to_string())?;

    let clip = match extra.clip {
        Some(c) => Some(c),
        None => {
            let window = fl.window(5.0);
            let count = window.len();
            let args = clip_input_args(fl.clip_format, w, h, ctx.cfg.max_decode_fps);
            encode_clip(&ctx.cfg.ffmpeg_path, args, window.concat(), count, &std::env::temp_dir()).await
        }
    };

    let mut payload = json!({
        "camera_id": cam.camera_id,
        "client_event_id": event_id,
        "schema_version": EVENT_SCHEMA_VERSION,
        "timestamp": ts.to_rfc3339_opts(chrono::SecondsFormat::Micros, false),
        "event_type": event.event_type,
        "confidence": event.confidence,
        "severity": event.severity,
        "description": event.description,
        "bounding_boxes": event.bounding_boxes,
        "snapshot_url": null,
        "clip_url": null,
        "ai_model": event.ai_model.clone().unwrap_or_else(|| ctx.cfg.gemini_model.clone()),
    });
    if let Some(x) = extra.metadata {
        payload["metadata_extra"] = x;
    }
    if cam.reid {
        let (d, f, b) = (ctx.describer.clone(), frame.clone(), event.bounding_boxes.clone());
        let appearance = tokio::task::spawn_blocking(move || d.describe(&f, w, h, &b)).await.unwrap_or_default();
        if !appearance.is_empty() {
            payload["appearance"] = Value::Array(appearance);
        }
    }
    let outbox = ctx.outbox.clone();
    let (id, cid) = (event_id.clone(), cam.camera_id.clone());
    tokio::task::spawn_blocking(move || outbox.put(&id, &cid, &base, &payload, Some(&snapshot), clip.as_deref()))
        .await
        .map_err(|e| e.to_string())??;
    Ok(event_id)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn labels_and_clip_args() {
        assert_eq!(label(&crate::models::BoundingBox::new(0, 0, 1, 1, "person"), 0.874), "person 87%");
        assert_eq!(clip_input_args(ClipFormat::Yuv420p, 1280, 720, 10), vec!["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "1280x720", "-r", "10"]);
        assert_eq!(clip_input_args(ClipFormat::Jpeg, 1, 1, 10)[..4], ["-f", "image2pipe", "-c:v", "mjpeg"]);
    }
}
