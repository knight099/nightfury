use std::collections::BTreeMap;

use nwagent::runtime::{Detection, Engine, Observation, Payload};
use nwagent::{compile_text, AgentSpec};

fn det(class: &str, track: u64, bbox: [f64; 4]) -> Detection {
    Detection { class: class.into(), confidence: 0.9, bbox, track_id: Some(track), pose: None, text: None }
}

fn frame(src: &str, ts: i64, dets: Vec<Detection>) -> Observation {
    Observation { source: src.into(), ts_ms: ts, payload: Payload::Frame { width: 1000.0, height: 1000.0, detections: dets, scene: Default::default() } }
}

fn engine(yaml: &str) -> Engine {
    Engine::new(compile_text(yaml).unwrap_or_else(|e| panic!("{e:?}")))
}

const FORKLIFT: &str = r#"
agent: forklift-safety
sources: [dock1, dock2]
calibration: {dock1: {px_per_m: 100}, dock2: {px_per_m: 100}}
zones:
  walkway: {points: [[0,0],[0.5,0],[0.5,1],[0,1]]}
rules:
  - id: near
    when: {proximity: {a: person, b: forklift, max_m: 2.0, for_s: 0.5}}
    severity: high
    record: {pre_s: 5, post_s: 10}
  - id: forklift-on-walkway
    when: {zone: {zone: walkway, class: forklift, event: dwell, seconds: 3}}
"#;

#[test]
fn validates_with_paths() {
    let bad = r#"
agent: Bad Name
sources: [a, a]
rules:
  - id: r
    when: {proximity: {a: person, b: forklift, max_m: 2}}
    severity: urgent
  - id: r
    when: {line_cross: {line: nope, class: person}}
"#;
    let spec = AgentSpec::parse(bad).unwrap();
    let issues = nwagent::validate(&spec);
    let paths: Vec<&str> = issues.iter().map(|i| i.path.as_str()).collect();
    for want in ["agent", "sources[1]", "rules[0].severity", "rules[1].id", "rules[1].when.line", "rules[0].when"] {
        assert!(paths.contains(&want), "missing {want} in {paths:?}");
    }
    assert!(AgentSpec::parse("agent: x\nsources: [a]\nrules: []\nbogus: 1").is_err());
}

#[test]
fn plan_derives_skills_and_hash() {
    let plan = compile_text(FORKLIFT).unwrap();
    assert!(plan.skills["dock1"].contains("object_detect"));
    assert!(plan.skills["dock1"].contains("track"));
    assert!(plan.classes["dock2"].contains("forklift"));
    assert_eq!(plan.min_fps["dock1"], 5.0);
    nwagent::verify_plan(&plan).unwrap();
    let mut tampered = plan.clone();
    tampered.spec.rules[0].severity = "low".into();
    assert!(nwagent::verify_plan(&tampered).is_err());
    assert_eq!(compile_text(FORKLIFT).unwrap().hash, plan.hash);
}

#[test]
fn proximity_needs_hold_and_cooldown() {
    let mut e = engine(FORKLIFT);
    let close = || vec![det("person", 1, [100.0, 100.0, 150.0, 300.0]), det("forklift", 2, [200.0, 100.0, 350.0, 300.0])];
    assert!(e.observe(frame("dock1", 0, close())).is_empty());
    let out = e.observe(frame("dock1", 600, close()));
    assert_eq!(out.len(), 1);
    assert_eq!(out[0].event_type, "near");
    assert_eq!(out[0].sources, vec!["dock1"]);
    assert_eq!(out[0].track_ids, vec![1, 2]);
    assert_eq!((out[0].pre_ms, out[0].post_ms), (5000, 10000));
    // still true: no re-fire (edge-triggered)
    assert!(e.observe(frame("dock1", 900, close())).is_empty());
    // apart, then close again within cooldown: suppressed
    e.observe(frame("dock1", 1000, vec![det("person", 1, [0.0, 0.0, 10.0, 10.0]), det("forklift", 2, [900.0, 900.0, 990.0, 990.0])]));
    e.observe(frame("dock1", 1100, close()));
    assert!(e.observe(frame("dock1", 1700, close())).is_empty());
}

#[test]
fn far_apart_never_fires() {
    let mut e = engine(FORKLIFT);
    for t in 0..20 {
        let out = e.observe(frame("dock1", t * 100, vec![det("person", 1, [0.0, 0.0, 50.0, 100.0]), det("forklift", 2, [700.0, 0.0, 900.0, 100.0])]));
        assert!(out.is_empty());
    }
}

#[test]
fn zone_dwell() {
    let mut e = engine(FORKLIFT);
    let inside = vec![det("forklift", 7, [100.0, 400.0, 200.0, 500.0])];
    assert!(e.observe(frame("dock2", 0, inside.clone())).is_empty());
    assert!(e.observe(frame("dock2", 2000, inside.clone())).is_empty());
    let out = e.observe(frame("dock2", 3100, inside));
    assert_eq!(out.iter().filter(|x| x.rule_id == "forklift-on-walkway").count(), 1);
}

#[test]
fn ppe_missing_with() {
    let yaml = r#"
agent: ppe
sources: [line]
rules:
  - id: no-helmet
    when: {missing_with: {subject: person, required: helmet, for_s: 2}}
"#;
    let plan = compile_text(yaml).unwrap();
    assert!(plan.skills["line"].contains("open_vocab"));
    let mut e = Engine::new(plan);
    let p = det("person", 3, [100.0, 100.0, 200.0, 400.0]);
    let helmet = det("helmet", 99, [130.0, 90.0, 170.0, 130.0]);
    for t in [0, 1000, 2500] {
        assert!(e.observe(frame("line", t, vec![p.clone(), helmet.clone()])).is_empty());
    }
    assert!(e.observe(frame("line", 3000, vec![p.clone()])).is_empty());
    let out = e.observe(frame("line", 5100, vec![p]));
    assert_eq!(out.len(), 1);
    assert_eq!(out[0].track_ids, vec![3]);
}

#[test]
fn line_cross_direction_and_count() {
    let yaml = r#"
agent: trucks
sources: [gate]
lines: {gate: {a: [0, 0.5], b: [1, 0.5]}}
rules:
  - id: truck-in
    cooldown_s: 0
    when: {line_cross: {line: gate, class: truck, direction: in}}
  - id: busy
    cooldown_s: 0
    when: {line_cross: {line: gate, class: truck, count: 2, window_s: 60}}
"#;
    let mut e = engine(yaml);
    let at = |t: u64, y: f64| det("truck", t, [400.0, y - 100.0, 600.0, y]);
    e.observe(frame("gate", 0, vec![at(1, 300.0)]));
    let out = e.observe(frame("gate", 500, vec![at(1, 700.0)]));
    let ids: Vec<&str> = out.iter().map(|x| x.rule_id.as_str()).collect();
    assert_eq!(ids, vec!["truck-in"]);
    e.observe(frame("gate", 1000, vec![at(2, 700.0)]));
    let out = e.observe(frame("gate", 1500, vec![at(2, 300.0)]));
    let ids: Vec<&str> = out.iter().map(|x| x.rule_id.as_str()).collect();
    assert_eq!(ids, vec!["busy"], "outbound crossing counts for any-direction only");
}

#[test]
fn fuse_audio_and_video_within_window() {
    let yaml = r#"
agent: edge-detector
sources: [cam, mic]
rules:
  - id: possible-edge
    cooldown_s: 0
    when:
      fuse:
        within_ms: 15
        all:
          - {audio_event: {source: mic, onset: true, min_db: -30}}
          - {proximity: {source: cam, a: ball, b: bat, max_px: 20}}
"#;
    let mut e = engine(yaml);
    let near = vec![det("ball", 1, [100.0, 100.0, 110.0, 110.0]), det("bat", 2, [95.0, 60.0, 120.0, 112.0])];
    let audio = |ts| Observation { source: "mic".into(), ts_ms: ts, payload: Payload::Audio { onset: true, rms_db: Some(-12.0), classes: vec![] } };
    assert!(e.observe(frame("cam", 1000, near.clone())).is_empty());
    let out = e.observe(audio(1010));
    assert_eq!(out.len(), 1, "audio 10 ms after the frame fuses");
    let far = vec![det("ball", 1, [500.0, 500.0, 510.0, 510.0]), det("bat", 2, [95.0, 60.0, 120.0, 112.0])];
    e.observe(frame("cam", 2000, far));
    e.observe(frame("cam", 2040, near));
    assert!(e.observe(audio(2100)).is_empty(), "60 ms apart does not fuse");
}

#[test]
fn compare_flags_decision_without_evidence() {
    let yaml = r#"
agent: umpire
sources: [ump, mic]
rules:
  - id: out-signal
    cooldown_s: 0
    when: {pose_state: {state: finger_up, source: ump}}
  - id: edge
    cooldown_s: 0
    when: {audio_event: {source: mic, onset: true}}
  - id: review
    cooldown_s: 0
    when: {compare: {decision: out-signal, evidence: edge, within_s: 2}}
"#;
    let mut e = engine(yaml);
    let ump = |ts, pose: &str| {
        let mut d = det("person", 1, [0.0, 0.0, 10.0, 10.0]);
        d.pose = Some(pose.into());
        frame("ump", ts, vec![d])
    };
    assert_eq!(e.observe(ump(0, "finger_up"))[0].rule_id, "out-signal");
    e.observe(ump(500, "standing"));
    assert!(e.tick(1500).is_empty());
    let out = e.tick(2600);
    assert_eq!(out.iter().map(|x| x.rule_id.as_str()).collect::<Vec<_>>(), vec!["review"]);
    // with evidence: no review
    e.observe(ump(10_000, "finger_up"));
    e.observe(Observation { source: "mic".into(), ts_ms: 10_300, payload: Payload::Audio { onset: true, rms_db: None, classes: vec![] } });
    e.observe(ump(10_500, "standing"));
    assert!(e.tick(13_000).iter().all(|x| x.rule_id != "review"));
}

#[test]
fn sensor_threshold_and_absence() {
    let yaml = r#"
agent: plant
sources: [press, floor]
rules:
  - id: vibration
    when: {sensor_threshold: {sensor: press, key: rms_g, op: ">", value: 2.5, for_s: 1}}
  - id: unattended
    when: {absence: {class: person, source: floor, for_s: 60}}
"#;
    let mut e = engine(yaml);
    let s = |ts, v| Observation { source: "press".into(), ts_ms: ts, payload: Payload::Sensor { values: BTreeMap::from([("rms_g".to_string(), v)]) } };
    assert!(e.observe(s(0, 3.0)).is_empty());
    assert_eq!(e.observe(s(1200, 3.1))[0].rule_id, "vibration");
    e.observe(frame("floor", 1300, vec![]));
    assert!(e.observe(frame("floor", 30_000, vec![])).is_empty());
    let out = e.observe(frame("floor", 61_400, vec![]));
    assert!(out.iter().any(|x| x.rule_id == "unattended"));
}

#[test]
fn stale_source_does_not_hold_presence() {
    let yaml = "agent: a\nsources: [c]\nrules:\n  - id: p\n    when: {presence: {class: person, for_s: 20}}\n";
    let mut e = engine(yaml);
    e.observe(frame("c", 0, vec![det("person", 1, [0.0, 0.0, 1.0, 1.0])]));
    assert!(e.tick(25_000).is_empty(), "a camera that went silent is not a person standing there");
}

#[test]
fn hourly_cap_and_verify_budget() {
    let yaml = r#"
agent: noisy
sources: [c]
budget: {max_events_per_hour: 3, verify_per_day: 2}
rules:
  - id: p
    cooldown_s: 0
    verify: {question: "Is there really a person?", below_confidence: 0.95}
    when: {presence: {class: person}}
"#;
    let mut e = engine(yaml);
    let mut fired = vec![];
    for i in 0..10 {
        let t = i * 1000;
        fired.extend(e.observe(frame("c", t, vec![det("person", 1, [0.0, 0.0, 1.0, 1.0])])));
        e.observe(frame("c", t + 500, vec![]));
    }
    assert_eq!(fired.len(), 3);
    assert_eq!(e.muted, 7);
    assert_eq!(fired.iter().filter(|x| x.verify.is_some()).count(), 2);
}

#[test]
fn schedule_overnight() {
    let yaml = r#"
agent: night
sources: [c]
timezone: Asia/Kolkata
rules:
  - id: after-hours
    when:
      all:
        - {schedule: {between: "22:00-06:00"}}
        - {presence: {class: person}}
"#;
    let mut e = engine(yaml);
    // 2026-01-01 12:00 IST = 06:30 UTC
    let noon = 1_767_249_000_000;
    assert!(e.observe(frame("c", noon, vec![det("person", 1, [0.0, 0.0, 1.0, 1.0])])).is_empty());
    e.observe(frame("c", noon + 1, vec![]));
    let night = noon + 11 * 3_600_000; // 23:00 IST
    assert_eq!(e.observe(frame("c", night, vec![det("person", 1, [0.0, 0.0, 1.0, 1.0])])).len(), 1);
}

#[test]
fn pose_sequence_and_count_rate() {
    let yaml = r#"
agent: proc
sources: [c]
rules:
  - id: lift-done
    cooldown_s: 0
    when: {pose_sequence: {steps: [bending, reaching, standing], within_s: 10}}
  - id: rush
    cooldown_s: 0
    when: {count_rate: {class: car, window_s: 60, min: 3}}
"#;
    let mut e = engine(yaml);
    let pose = |ts, p: &str| {
        let mut d = det("person", 4, [0.0, 0.0, 10.0, 10.0]);
        d.pose = Some(p.into());
        frame("c", ts, vec![d])
    };
    e.observe(pose(0, "bending"));
    e.observe(pose(1000, "reaching"));
    assert_eq!(e.observe(pose(2000, "standing"))[0].rule_id, "lift-done");
    let mut out = vec![];
    for (i, ts) in [3000, 4000, 5000].iter().enumerate() {
        out.extend(e.observe(frame("c", *ts, vec![det("car", 100 + i as u64, [0.0, 0.0, 5.0, 5.0])])));
    }
    assert!(out.iter().any(|x| x.rule_id == "rush"));
}

#[test]
fn events_chain_between_rules() {
    let yaml = r#"
agent: chain
sources: [c]
rules:
  - id: intruder
    cooldown_s: 0
    when: {presence: {class: person}}
  - id: intruder-at-night
    cooldown_s: 0
    when: {event: {name: intruder}}
"#;
    let mut e = engine(yaml);
    let out = e.observe(frame("c", 0, vec![det("person", 1, [0.0, 0.0, 1.0, 1.0])]));
    assert_eq!(out.iter().map(|x| x.rule_id.as_str()).collect::<Vec<_>>(), vec!["intruder", "intruder-at-night"]);
    let bad = "agent: c\nsources: [c]\nrules:\n  - id: a\n    when: {event: {name: a}}\n";
    assert!(compile_text(bad).is_err());
}
