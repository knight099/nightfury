//! The on-demand skills this box can run (nwframe::skills), loaded at start
//! when their model files are configured. The demand scheduler runs one only
//! when a task agent placed here needs it.

use std::sync::Arc;

use nwframe::skills::{OpenVocab, PlateReader, SceneEmbedder};
use serde_json::{json, Value};

use crate::config::Config;

#[derive(Default)]
pub struct Skills {
    pub plates: Option<Arc<PlateReader>>,
    pub open_vocab: Option<Arc<OpenVocab>>,
    pub scene: Option<Arc<SceneEmbedder>>,
    pub audio: Option<Arc<nwframe::audio::Classifier>>,
}

/// `OPEN_VOCAB_CLASSES` / `AUDIO_CLASSES`: a JSON list, or a file holding
/// one, one name a line, or a CSV with a `display_name` column (YAMNet's
/// class map).
pub fn class_list(v: &str) -> Vec<String> {
    let text = if v.trim_start().starts_with('[') { v.to_string() } else { std::fs::read_to_string(v).unwrap_or_default() };
    if let Ok(l) = serde_json::from_str::<Vec<String>>(&text) {
        return l;
    }
    let mut lines = text.lines().filter(|l| !l.trim().is_empty());
    let Some(first) = lines.next() else { return Vec::new() };
    let head = csv_row(first);
    match head.iter().position(|h| h == "display_name") {
        Some(i) => lines.filter_map(|l| csv_row(l).get(i).cloned()).collect(),
        None => std::iter::once(first).chain(lines).map(|l| l.trim().to_string()).collect(),
    }
}

fn csv_row(line: &str) -> Vec<String> {
    let (mut out, mut cur, mut quoted) = (Vec::new(), String::new(), false);
    let mut chars = line.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '"' if quoted && chars.peek() == Some(&'"') => {
                cur.push('"');
                chars.next();
            }
            '"' => quoted = !quoted,
            ',' if !quoted => out.push(std::mem::take(&mut cur)),
            c => cur.push(c),
        }
    }
    out.push(cur);
    out
}

impl Skills {
    pub fn load(cfg: &Config, runtime_ok: bool) -> Skills {
        let mut s = Skills::default();
        if !runtime_ok {
            return s;
        }
        let prov = cfg.inference_provider.as_str();
        if !cfg.plate_ocr_model_path.is_empty() {
            let det = Some(cfg.plate_detect_model_path.as_str()).filter(|p| !p.is_empty());
            let pad = cfg.plate_ocr_pad.chars().next().unwrap_or('_');
            match PlateReader::open(det, &cfg.plate_ocr_model_path, &cfg.plate_ocr_alphabet, pad, prov) {
                Ok(p) => s.plates = Some(Arc::new(p)),
                Err(e) => log::warn!("plate_ocr unavailable: {e}"),
            }
        }
        if !cfg.open_vocab_model_path.is_empty() {
            match OpenVocab::open(&cfg.open_vocab_model_path, class_list(&cfg.open_vocab_classes), prov) {
                Ok(o) => s.open_vocab = Some(Arc::new(o)),
                Err(e) => log::warn!("open_vocab unavailable: {e}"),
            }
        }
        if !cfg.scene_model_path.is_empty() {
            let prompts = std::fs::read_to_string(&cfg.scene_prompts_path).unwrap_or_else(|_| "{}".into());
            match SceneEmbedder::open(&cfg.scene_model_path, &prompts, prov) {
                Ok(e) => s.scene = Some(Arc::new(e)),
                Err(e) => log::warn!("scene_embed unavailable: {e}"),
            }
        }
        if !cfg.audio_model_path.is_empty() {
            match nwframe::audio::Classifier::open(&cfg.audio_model_path, class_list(&cfg.audio_classes), prov) {
                Ok(c) => s.audio = Some(Arc::new(c)),
                Err(e) => log::warn!("audio_classify unavailable: {e}"),
            }
        }
        s
    }

    /// Skills an agent's plan may name that this box can run. The base ones
    /// come with the YOLO / pose models.
    pub fn available(&self, base: &[&str]) -> Vec<String> {
        let mut v: Vec<String> = base.iter().map(|s| s.to_string()).collect();
        if self.plates.is_some() {
            v.push("plate_ocr".into());
        }
        if self.open_vocab.is_some() {
            v.push("open_vocab".into());
        }
        if self.scene.is_some() {
            v.push("scene_embed".into());
        }
        v.push("audio_onset".into());
        v.push("sensor".into());
        if self.audio.is_some() {
            v.push("audio_classify".into());
        }
        v
    }

    pub fn status(&self) -> Value {
        json!({
            "plate_ocr": self.plates.is_some(),
            "open_vocab": self.open_vocab.as_ref().map(|o| o.classes.len()),
            "scene_embed": self.scene.as_ref().map(|s| s.prompts.len()),
            "audio_classify": self.audio.is_some(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classes_from_json_or_file() {
        assert_eq!(class_list(r#"["forklift", "hard hat"]"#), vec!["forklift", "hard hat"]);
        let d = tempfile::tempdir().unwrap();
        let p = d.path().join("c.json");
        std::fs::write(&p, r#"["pallet"]"#).unwrap();
        assert_eq!(class_list(p.to_str().unwrap()), vec!["pallet"]);
        assert!(class_list("nope").is_empty());
        let csv = d.path().join("yamnet.csv");
        std::fs::write(&csv, "index,mid,display_name\n0,/m/09x0r,Speech\n1,/m/0ytgt,\"Child speech, kid speaking\"\n").unwrap();
        assert_eq!(class_list(csv.to_str().unwrap()), vec!["Speech", "Child speech, kid speaking"]);
        assert_eq!(Skills::default().available(&["object_detect"]), vec!["object_detect", "audio_onset", "sensor"]);
    }
}
