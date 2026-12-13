//! Camera setup proposals (`scene_analyzer.py`).

use serde_json::Value;

use crate::vision::{Router, SetupUsage};

pub const SCENE_TYPES: [&str; 8] = ["parking", "corridor", "retail_frontage", "entrance", "loading_bay", "atrium", "perimeter", "other"];
pub const EVENT_TYPES: [&str; 6] = ["person", "vehicle", "animal", "intrusion", "loitering", "crowd_spike"];

fn py_str_list(items: &[&str]) -> String {
    format!("[{}]", items.iter().map(|s| format!("'{s}'")).collect::<Vec<_>>().join(", "))
}

pub fn prompt(camera_name: &str, width: usize, height: usize) -> String {
    format!(
        r#"You are configuring a CCTV camera for a security platform.

You are shown several frames sampled over a few minutes from ONE fixed camera
called "{camera_name}". Frames are {width}x{height} pixels.

Decide how this camera should be configured. Reply with ONLY a JSON object:

{{
  "scene_type": one of {scenes},
  "scene_description": "one sentence describing what this camera watches",
  "confidence": 0.0-1.0,
  "enabled_events": subset of {events},
  "sensitivity": "low" | "medium" | "high",
  "zones": [{{"name": "...", "polygon": [[x,y],[x,y],[x,y]]}}],
  "counting_lines": [{{"name": "...", "x1": 0, "y1": 0, "x2": 0, "y2": 0}}],
  "suggest_pose": true | false,
  "suggested_alert": null or {{"event_types": [...], "min_severity": "low|medium|high|critical"}},
  "rationale": "why you chose the above, in plain English for a security manager"
}}

Rules:
- Only enable an event type you actually saw evidence for. Enabling vehicle
  detection on an indoor corridor produces false alerts and erodes trust.
- Zone polygons and counting-line coordinates must lie within the frame.
- Only propose a counting line where there is a clear single crossing point
  such as a doorway or gate. If there is no natural crossing, return [].
- suggest_pose only if this scene involves a repeatable procedure worth
  tracking posture for. It is expensive; default to false.
- If you cannot tell what this camera is looking at, set scene_type "other"
  and confidence below 0.5 rather than guessing.
- The rationale is read by a person approving this for many cameras at once.
  Say what you saw and what you deliberately left off.
"#,
        scenes = py_str_list(&SCENE_TYPES),
        events = py_str_list(&EVENT_TYPES),
    )
}

/// The model's reply as a JSON object, tolerating a ```json fence.
pub fn extract_json(text: &str) -> Result<Value, String> {
    let mut cleaned = text.trim();
    if cleaned.starts_with("```") {
        cleaned = cleaned.split("```").nth(1).unwrap_or("");
        if let Some(rest) = cleaned.strip_prefix("json") {
            cleaned = rest;
        }
    }
    let (Some(s), Some(e)) = (cleaned.find('{'), cleaned.rfind('}')) else {
        return Err("model did not return JSON".into());
    };
    if e < s {
        return Err("model did not return JSON".into());
    }
    serde_json::from_str(&cleaned[s..=e]).map_err(|err| format!("model returned unparseable JSON: {err}"))
}

pub async fn analyze_scene(router: &Router, frames: &[Vec<u8>], name: &str, w: usize, h: usize, usage: &mut SetupUsage) -> Result<Value, String> {
    if frames.is_empty() {
        return Err("could not observe this camera long enough".into());
    }
    let p = prompt(name, w, h);
    let text = router.text_with_images(&p, frames, usage).await.map_err(|e| format!("scene analysis unavailable: {e}"))?;
    match extract_json(&text) {
        Ok(v) => Ok(v),
        Err(_) => {
            log::warn!("[{name}] unparseable setup reply; re-prompting once");
            let retry = format!("{p}\n\nYour previous reply was not valid JSON. Reply with ONLY the JSON object.");
            let text = router.text_with_images(&retry, frames, usage).await.map_err(|e| format!("scene analysis unavailable: {e}"))?;
            extract_json(&text)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts() {
        assert_eq!(extract_json("```json\n{\"a\": 1}\n```").unwrap()["a"], 1);
        assert_eq!(extract_json("sure: {\"a\": {\"b\": 2}} ok").unwrap()["a"]["b"], 2);
        assert!(extract_json("nope").is_err());
        assert!(extract_json("{bad}").unwrap_err().starts_with("model returned unparseable JSON"));
    }

    #[test]
    fn prompt_lists() {
        let p = prompt("Gate", 1280, 720);
        assert!(p.contains("one of ['parking', 'corridor'"));
        assert!(p.contains("\"Gate\". Frames are 1280x720 pixels."));
        assert!(p.contains("[{\"name\": \"...\", \"polygon\""));
    }
}
