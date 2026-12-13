//! Appearance vectors per event (`reid.py`): stripes-v2 by default, or an
//! ONNX re-ID network (`REID_MODEL_PATH`) on the shared engine.

use nwframe::detect::{embed_input, Engine};
use serde_json::{json, Value};

use crate::models::BoundingBox;

pub const STRIPES_MODEL: &str = "stripes-v2";
const MIN_W: usize = 12;
const MIN_H: usize = 28;
const MAX_PEOPLE: usize = 8;
const MEAN: [f32; 3] = [0.485, 0.456, 0.406];
const STD: [f32; 3] = [0.229, 0.224, 0.225];

pub struct Describer {
    pub model: String,
    embedder: Option<Engine>,
}

fn round5(v: f32) -> f64 {
    (v as f64 * 1e5).round() / 1e5
}

impl Describer {
    pub fn new(model_path: &str, provider: &str) -> Describer {
        if !model_path.is_empty() {
            match Engine::open(model_path, Some((256, 128)), MAX_PEOPLE, provider) {
                Ok(e) => {
                    let base = std::path::Path::new(model_path).file_name().and_then(|n| n.to_str()).unwrap_or(model_path);
                    let model: String = format!("onnx:{base}").chars().take(64).collect();
                    log::info!("re-ID model {model_path} on the Rust engine ({}, {}-d)", e.provider, e.out_per_item);
                    return Describer { model, embedder: Some(e) };
                }
                Err(err) => log::warn!("re-ID model {model_path} failed to load ({err}); using {STRIPES_MODEL}"),
            }
        }
        Describer { model: STRIPES_MODEL.into(), embedder: None }
    }

    /// Payload entries `{bbox, model, vector}` for person boxes large enough
    /// to describe. Blocking.
    pub fn describe(&self, frame: &[u8], w: usize, h: usize, boxes: &[BoundingBox]) -> Vec<Value> {
        let mut rects = Vec::new();
        for b in boxes {
            if b.label != "person" {
                continue;
            }
            let x1 = b.x1.max(0) as usize;
            let y1 = b.y1.max(0) as usize;
            let x2 = (b.x2.max(0) as usize).min(w);
            let y2 = (b.y2.max(0) as usize).min(h);
            if x2 < x1 + MIN_W || y2 < y1 + MIN_H {
                continue;
            }
            rects.push([x1, y1, x2, y2]);
            if rects.len() >= MAX_PEOPLE {
                break;
            }
        }
        let vecs: Vec<Vec<f32>> = match &self.embedder {
            Some(e) if !rects.is_empty() => {
                let inputs = rects.iter().map(|r| embed_input(frame, w, *r, e.in_w, e.in_h, MEAN, STD)).collect();
                match e.infer_many(inputs) {
                    Ok(v) => v
                        .into_iter()
                        .map(|mut x| {
                            let n = x.iter().map(|a| a * a).sum::<f32>().sqrt();
                            if n > 1e-9 {
                                x.iter_mut().for_each(|a| *a /= n);
                            }
                            x
                        })
                        .collect(),
                    Err(err) => {
                        log::debug!("re-ID describe failed: {err}");
                        return Vec::new();
                    }
                }
            }
            _ => rects
                .iter()
                .map(|&[x1, y1, x2, y2]| {
                    let (cw, ch) = (x2 - x1, y2 - y1);
                    let mut crop = Vec::with_capacity(cw * ch * 3);
                    for y in y1..y2 {
                        crop.extend_from_slice(&frame[(y * w + x1) * 3..(y * w + x2) * 3]);
                    }
                    nwframe::reid::stripes_vector(&crop, cw, ch)
                })
                .collect(),
        };
        rects
            .iter()
            .zip(vecs)
            .map(|(r, v)| json!({"bbox": r, "model": self.model, "vector": v.iter().map(|x| round5(*x)).collect::<Vec<_>>()}))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stripes_for_people_only() {
        let (w, h) = (200, 200);
        let frame: Vec<u8> = (0..w * h * 3).map(|i| (i * 7 % 251) as u8).collect();
        let d = Describer::new("", "cpu");
        let out = d.describe(&frame, w, h, &[BoundingBox::new(10, 10, 60, 150, "person"), BoundingBox::new(10, 10, 60, 150, "car"), BoundingBox::new(0, 0, 5, 5, "person")]);
        assert_eq!(out.len(), 1);
        assert_eq!(out[0]["model"], "stripes-v2");
        let v: Vec<f64> = out[0]["vector"].as_array().unwrap().iter().map(|x| x.as_f64().unwrap()).collect();
        let n: f64 = v.iter().map(|x| x * x).sum::<f64>().sqrt();
        assert!((n - 1.0).abs() < 1e-3);
    }
}
