//! Skills the demand scheduler runs only when a task agent needs them, all
//! on the shared onnxruntime engine:
//!
//! - **plate_ocr**: read licence plates on vehicle boxes. An optional plate
//!   detector (`PLATE_DETECT_MODEL_PATH`, YOLO end-to-end, one class) finds
//!   the plate inside the vehicle box; without it the lower-middle of the box
//!   is read. The recogniser (`PLATE_OCR_MODEL_PATH`) is a fixed-slot model:
//!   input `[N, C, H, W]` float 0..1 (C = 1 grey or 3 BGR→RGB), output
//!   `[N, slots, alphabet]` (or flattened) scores; `tools/plate_ocr_wrap.py`
//!   converts fast-plate-ocr's uint8 NHWC export to that.
//! - **open_vocab**: a detector with its own vocabulary
//!   (`OPEN_VOCAB_MODEL_PATH`, YOLO-World / YOLOE exported end-to-end with
//!   `set_classes`, see `tools/open_vocab_export.py`) and the class names in
//!   `OPEN_VOCAB_CLASSES` (JSON list, model order).
//! - **scene_embed**: an image encoder (`SCENE_MODEL_PATH`, CLIP-style, input
//!   224x224) and text-prompt vectors precomputed off the box
//!   (`SCENE_PROMPTS_PATH`, `{prompt: [floats]}`, `tools/scene_prompts.py`).
//!   A frame scores the cosine of its vector with each wanted prompt.

use std::collections::{BTreeMap, HashMap};

use crate::detect::{decode_detections, preprocess, resize_region, Engine};

/// Copy a region of a BGR frame (rows of `stride` pixels) into its own buffer.
pub fn crop(bgr: &[u8], stride: usize, r: [usize; 4]) -> Vec<u8> {
    let (x1, y1, x2, y2) = (r[0], r[1], r[2], r[3]);
    let mut out = Vec::with_capacity((x2 - x1) * (y2 - y1) * 3);
    for y in y1..y2 {
        let a = (y * stride + x1) * 3;
        out.extend_from_slice(&bgr[a..a + (x2 - x1) * 3]);
    }
    out
}

/// A box clipped to the frame as whole pixels; None when it is under 4 px.
pub fn clip_box(b: [f64; 4], w: usize, h: usize) -> Option<[usize; 4]> {
    let x1 = b[0].max(0.0).floor() as usize;
    let y1 = b[1].max(0.0).floor() as usize;
    let x2 = (b[2].min(w as f64).ceil() as usize).min(w);
    let y2 = (b[3].min(h as f64).ceil() as usize).min(h);
    (x2 >= x1 + 4 && y2 >= y1 + 4).then_some([x1, y1, x2, y2])
}

/// Where a plate usually is on a vehicle box: the lower 45%, middle 80%.
pub fn plate_region(v: [usize; 4]) -> [usize; 4] {
    let (w, h) = (v[2] - v[0], v[3] - v[1]);
    [v[0] + w / 10, v[1] + h * 55 / 100, v[2] - w / 10, v[3]]
}

/// Recogniser input: resize to `nw` x `nh`, 0..1, grey (c = 1) or RGB planes.
pub fn ocr_input(bgr: &[u8], stride: usize, r: [usize; 4], nw: usize, nh: usize, c: usize) -> Vec<f32> {
    let px = resize_region(bgr, stride, r[0], r[1], r[2] - r[0], r[3] - r[1], nw, nh);
    let plane = nw * nh;
    if c == 1 {
        return (0..plane)
            .map(|i| {
                let (b, g, r) = (px[i * 3] as f32, px[i * 3 + 1] as f32, px[i * 3 + 2] as f32);
                (0.114 * b + 0.587 * g + 0.299 * r) / 255.0
            })
            .collect();
    }
    let mut out = vec![0f32; 3 * plane];
    for i in 0..plane {
        for ch in 0..3 {
            out[ch * plane + i] = px[i * 3 + 2 - ch] as f32 / 255.0;
        }
    }
    out
}

/// Fixed-slot decode: the best character per slot, pad characters dropped.
/// Confidence is the weakest kept slot's score; below `min_conf`, None.
pub fn decode_plate(out: &[f32], alphabet: &[char], pad: char, min_conf: f32) -> Option<(String, f32)> {
    let n = alphabet.len();
    if n == 0 || out.len() % n != 0 {
        return None;
    }
    let mut text = String::new();
    let mut conf = 1f32;
    for slot in out.chunks_exact(n) {
        let (i, &p) = slot.iter().enumerate().max_by(|a, b| a.1.total_cmp(b.1))?;
        let ch = alphabet[i];
        if ch == pad {
            continue;
        }
        text.push(ch);
        conf = conf.min(p);
    }
    (text.len() >= 2 && conf >= min_conf).then_some((text, conf))
}

pub struct PlateReader {
    pub detector: Option<Engine>,
    pub ocr: Engine,
    pub alphabet: Vec<char>,
    pub pad: char,
    pub min_conf: f32,
}

impl PlateReader {
    pub fn open(detector: Option<&str>, ocr: &str, alphabet: &str, pad: char, provider: &str) -> Result<PlateReader, String> {
        let ocr = Engine::open(ocr, None, 8, provider)?;
        let alphabet: Vec<char> = alphabet.chars().collect();
        if alphabet.is_empty() || ocr.out_per_item % alphabet.len() != 0 {
            return Err(format!("OCR output {} is not slots x alphabet ({})", ocr.out_per_item, alphabet.len()));
        }
        let detector = match detector {
            Some(p) => Some(Engine::open(p, Some((640, 640)), 8, provider)?),
            None => None,
        };
        Ok(PlateReader { detector, ocr, alphabet, pad, min_conf: 0.5 })
    }

    /// Find the plate inside one vehicle box (frame pixels).
    fn locate(&self, bgr: &[u8], w: usize, v: [usize; 4]) -> Option<[usize; 4]> {
        let Some(det) = &self.detector else { return Some(plate_region(v)) };
        let (cw, ch) = (v[2] - v[0], v[3] - v[1]);
        let c = crop(bgr, w, v);
        let mut input = vec![0f32; 3 * det.in_h * det.in_w];
        let lb = preprocess(&c, cw, ch, det.in_h, &mut input);
        let out = det.infer(input).ok()?;
        let best = decode_detections(&out, &lb, cw, ch, 0.3).into_iter().max_by(|a, b| a[4].total_cmp(&b[4]))?;
        clip_box([best[0] as f64, best[1] as f64, best[2] as f64, best[3] as f64], cw, ch)
            .map(|r| [v[0] + r[0], v[1] + r[1], v[0] + r[2], v[1] + r[3]])
    }

    /// One reading per vehicle box (same order), None where nothing legible.
    pub fn read(&self, bgr: &[u8], w: usize, h: usize, vehicles: &[[f64; 4]]) -> Vec<Option<(String, f32)>> {
        let regions: Vec<Option<[usize; 4]>> =
            vehicles.iter().map(|b| clip_box(*b, w, h).and_then(|v| self.locate(bgr, w, v))).collect();
        let inputs: Vec<Vec<f32>> = regions
            .iter()
            .flatten()
            .map(|r| ocr_input(bgr, w, *r, self.ocr.in_w, self.ocr.in_h, self.ocr.in_c))
            .collect();
        let mut outs = if inputs.is_empty() { Vec::new() } else { self.ocr.infer_many(inputs).unwrap_or_default() }.into_iter();
        regions
            .iter()
            .map(|r| r.and_then(|_| outs.next()).and_then(|o| decode_plate(&o, &self.alphabet, self.pad, self.min_conf)))
            .collect()
    }
}

pub struct OpenVocab {
    pub engine: Engine,
    pub classes: Vec<String>,
    pub score: f32,
}

impl OpenVocab {
    pub fn open(model: &str, classes: Vec<String>, provider: &str) -> Result<OpenVocab, String> {
        let engine = Engine::open(model, Some((640, 640)), 8, provider)?;
        if classes.is_empty() {
            return Err("open-vocabulary model needs its class names".into());
        }
        Ok(OpenVocab { engine, classes, score: 0.25 })
    }

    pub fn knows(&self, class: &str) -> bool {
        self.classes.iter().any(|c| c == class)
    }

    /// Detections of the wanted classes: (class, confidence, box).
    pub fn detect(&self, bgr: &[u8], w: usize, h: usize, wanted: &[String]) -> Result<Vec<(String, f32, [f32; 4])>, String> {
        let mut input = vec![0f32; 3 * self.engine.in_h * self.engine.in_w];
        let lb = preprocess(bgr, w, h, self.engine.in_h, &mut input);
        let out = self.engine.infer(input)?;
        Ok(label_rows(&decode_detections(&out, &lb, w, h, self.score), &self.classes, wanted))
    }
}

pub fn label_rows(rows: &[[f32; 6]], classes: &[String], wanted: &[String]) -> Vec<(String, f32, [f32; 4])> {
    rows.iter()
        .filter_map(|r| {
            let name = classes.get(r[5] as usize)?;
            (wanted.is_empty() || wanted.contains(name)).then(|| (name.clone(), r[4], [r[0], r[1], r[2], r[3]]))
        })
        .collect()
}

pub const CLIP_MEAN: [f32; 3] = [0.481_454_66, 0.457_827_5, 0.408_210_73];
pub const CLIP_STD: [f32; 3] = [0.268_629_54, 0.261_302_6, 0.275_777_1];

/// Centre square of the frame (the encoder's view).
pub fn centre_square(w: usize, h: usize) -> [usize; 4] {
    let s = w.min(h);
    let x = (w - s) / 2;
    let y = (h - s) / 2;
    [x, y, x + s, y + s]
}

pub fn normalise(v: &mut [f32]) {
    let n = v.iter().map(|x| x * x).sum::<f32>().sqrt();
    if n > 0.0 {
        v.iter_mut().for_each(|x| *x /= n);
    }
}

pub fn cosine(a: &[f32], b: &[f32]) -> f64 {
    if a.len() != b.len() {
        return 0.0;
    }
    let dot: f32 = a.iter().zip(b).map(|(x, y)| x * y).sum();
    let na = a.iter().map(|x| x * x).sum::<f32>().sqrt();
    let nb = b.iter().map(|x| x * x).sum::<f32>().sqrt();
    if na == 0.0 || nb == 0.0 { 0.0 } else { (dot / (na * nb)) as f64 }
}

pub struct SceneEmbedder {
    pub engine: Engine,
    pub prompts: HashMap<String, Vec<f32>>,
}

impl SceneEmbedder {
    pub fn open(model: &str, prompts_json: &str, provider: &str) -> Result<SceneEmbedder, String> {
        let engine = Engine::open(model, Some((224, 224)), 8, provider)?;
        let prompts: HashMap<String, Vec<f32>> = serde_json_lite(prompts_json)?;
        if let Some((p, v)) = prompts.iter().find(|(_, v)| v.len() != engine.out_per_item) {
            return Err(format!("prompt '{p}' has {} values, the image vector {}", v.len(), engine.out_per_item));
        }
        Ok(SceneEmbedder { engine, prompts })
    }

    /// Scores for the wanted prompts this box has vectors for.
    pub fn score(&self, bgr: &[u8], w: usize, h: usize, wanted: &[String]) -> Result<BTreeMap<String, f64>, String> {
        let b = centre_square(w, h);
        let input = crate::detect::embed_input(bgr, w, b, self.engine.in_w, self.engine.in_h, CLIP_MEAN, CLIP_STD);
        let mut v = self.engine.infer(input)?;
        normalise(&mut v);
        Ok(wanted.iter().filter_map(|p| self.prompts.get(p).map(|t| (p.clone(), cosine(&v, t)))).collect())
    }
}

/// `{"prompt": [f, ...], ...}` without a JSON dependency in this crate.
pub fn serde_json_lite(text: &str) -> Result<HashMap<String, Vec<f32>>, String> {
    let mut out = HashMap::new();
    let s = text.trim();
    let body = s.strip_prefix('{').and_then(|x| x.strip_suffix('}')).ok_or("prompts file must be a JSON object")?;
    let mut rest = body.trim();
    while !rest.is_empty() {
        let r = rest.strip_prefix('"').ok_or("expected a quoted prompt")?;
        let mut key = String::new();
        let mut chars = r.char_indices();
        let mut end = None;
        while let Some((i, c)) = chars.next() {
            match c {
                '\\' => {
                    if let Some((_, n)) = chars.next() {
                        key.push(n);
                    }
                }
                '"' => {
                    end = Some(i);
                    break;
                }
                _ => key.push(c),
            }
        }
        let r = &r[end.ok_or("unterminated prompt")? + 1..];
        let r = r.trim_start().strip_prefix(':').ok_or("expected ':'")?.trim_start();
        let r = r.strip_prefix('[').ok_or("expected a list of numbers")?;
        let close = r.find(']').ok_or("unterminated list")?;
        let nums: Result<Vec<f32>, _> = r[..close].split(',').map(|x| x.trim()).filter(|x| !x.is_empty()).map(str::parse::<f32>).collect();
        out.insert(key, nums.map_err(|e| e.to_string())?);
        rest = r[close + 1..].trim_start();
        rest = rest.strip_prefix(',').unwrap_or(rest).trim_start();
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plate_decode_drops_pad_and_weak_reads() {
        let alpha: Vec<char> = "AB1_".chars().collect();
        // slots: A(0.9) 1(0.8) _(0.99) B(0.7)
        let out = [0.9, 0.05, 0.03, 0.02, 0.1, 0.05, 0.8, 0.05, 0.0, 0.0, 0.01, 0.99, 0.1, 0.7, 0.1, 0.1];
        assert_eq!(decode_plate(&out, &alpha, '_', 0.5), Some(("A1B".into(), 0.7)));
        assert_eq!(decode_plate(&out, &alpha, '_', 0.75), None);
        assert_eq!(decode_plate(&out[..3], &alpha, '_', 0.1), None);
    }

    #[test]
    fn regions_crops_and_ocr_input() {
        assert_eq!(clip_box([-5.0, 2.0, 50.0, 300.0], 40, 100), Some([0, 2, 40, 100]));
        assert_eq!(clip_box([10.0, 10.0, 12.0, 30.0], 40, 100), None);
        assert_eq!(plate_region([0, 0, 100, 100]), [10, 55, 90, 100]);
        let (w, h) = (8, 4);
        let mut f = vec![0u8; w * h * 3];
        for (i, p) in f.chunks_exact_mut(3).enumerate() {
            p.copy_from_slice(&[(i % w) as u8 * 10, 0, 255]);
        }
        let c = crop(&f, w, [2, 1, 5, 3]);
        assert_eq!(c.len(), 3 * 2 * 3);
        assert_eq!(c[0], 20);
        let g = ocr_input(&f, w, [0, 0, 8, 4], 4, 2, 1);
        assert_eq!(g.len(), 8);
        assert!(g.iter().all(|v| (0.0..=1.0).contains(v)));
        let rgb = ocr_input(&f, w, [0, 0, 8, 4], 4, 2, 3);
        assert_eq!(rgb.len(), 24);
        assert!((rgb[0] - 1.0).abs() < 1e-6, "R plane first (BGR->RGB)");
    }

    #[test]
    fn open_vocab_labels_and_scene_cosine() {
        let classes = vec!["forklift".to_string(), "hard hat".to_string()];
        let rows = [[0.0, 0.0, 5.0, 5.0, 0.9, 0.0], [1.0, 1.0, 2.0, 2.0, 0.8, 1.0], [0.0, 0.0, 1.0, 1.0, 0.7, 7.0]];
        let l = label_rows(&rows, &classes, &["hard hat".to_string()]);
        assert_eq!(l.len(), 1);
        assert_eq!(l[0].0, "hard hat");
        assert_eq!(label_rows(&rows, &classes, &[]).len(), 2);
        assert!((cosine(&[1.0, 0.0], &[2.0, 0.0]) - 1.0).abs() < 1e-9);
        assert!(cosine(&[1.0, 0.0], &[0.0, 3.0]).abs() < 1e-9);
        assert_eq!(centre_square(1280, 720), [280, 0, 1000, 720]);
        let p = serde_json_lite(r#"{"smoke or fire": [0.1, -0.2, 3e-1], "a \"q\"": []}"#).unwrap();
        assert_eq!(p["smoke or fire"], vec![0.1, -0.2, 0.3]);
        assert!(p.contains_key("a \"q\""));
        assert!(serde_json_lite("[1]").is_err());
    }
}
