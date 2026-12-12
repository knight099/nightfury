"""Phase 0 of the foveated-sampling spec: the offline four-arm evaluation.

    python -m tools.foveation_eval manifest.jsonl --out results/ [--dry-run]

Each manifest line is one recorded frame:

    {"image": "clips/gate_0231.jpg", "lighting": "night",
     "truth": ["person"], "rois": [[412, 220, 470, 380]]}

or the JSON saved from GET /api/events/regression-set (operator-labelled
events; ``?hard_only=true`` for false alarms and reclassifications), whose
``image`` is a signed link.

``truth`` is the operator's verdict (event types really present; [] for a
false alarm) and ``rois`` the YOLO/motion boxes that made the pipeline
escalate. Every frame is sent to Gemini once per arm per pixel budget:

    full      the true frame (ceiling)
    uniform   evenly downscaled to the budget
    crop      native-resolution window on the ROIs, same pixel count
    variable  foveated on the ROIs (falls back to uniform with no ROI or
              ROIs too far apart: the spec's ladder and dispersion guard)

Reported per arm, budget and lighting: agreement with ``full`` (same event
types), false negatives against ``truth``, and provider-reported image
tokens. Then the spec's gate on NIGHT frames: proceed only if ``variable``
beats both ``uniform`` and ``crop``; if ``crop`` wins, build crop and delete
the foveation design; if ``uniform`` wins, stop.

``--dry-run`` writes the arm images (to look at) and calls no model.
Needs GEMINI_API_KEY otherwise; spend is roughly frames x (1 + 3 x budgets) calls.
"""
import argparse
import json
import os
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import cv2

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import foveate  # noqa: E402

ARMS = ("uniform", "crop", "variable")
DENSITIES = (0.03, 0.10, 0.30)
DEFAULT_K = 2.5

PROMPT = (
    "You are a CCTV analyst. List the security-relevant things in this "
    "{w}x{h} image. Respond ONLY with JSON: "
    '{{"events": [{{"event_type": "person|vehicle|animal|intrusion|loitering|other", '
    '"description": "<short>", "bbox": [x1, y1, x2, y2]}}]}}. '
    "Pixel coordinates in this image. Empty list if nothing."
)


@dataclass
class Answer:
    types: frozenset
    image_tokens: int
    raw: dict


def arm_image(frame, arm: str, density: float, rois, k: float = DEFAULT_K):
    """(image, coord mapper canvas->source or None) for one arm."""
    h, w = frame.shape[:2]
    canvas = foveate.canvas_for_density((w, h), density)
    if arm == "uniform":
        sx, sy = w / canvas[0], h / canvas[1]
        return foveate.uniform(frame, canvas), lambda b: (b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy)
    if arm == "crop":
        roi = foveate.roi_union(rois)
        if roi is None:
            return arm_image(frame, "uniform", density, rois, k)
        img, (x1, y1, x2, y2) = foveate.crop(frame, roi, canvas)
        sx, sy = (x2 - x1) / canvas[0], (y2 - y1) / canvas[1]
        return img, lambda b: (x1 + b[0] * sx, y1 + b[1] * sy, x1 + b[2] * sx, y1 + b[3] * sy)
    if arm == "variable":
        fix = foveate.choose_fixation(rois, (w, h))
        if fix is None:
            return arm_image(frame, "uniform", density, rois, k)
        wm = foveate.build_warp((w, h), canvas, fix, k)
        return foveate.apply(frame, wm), lambda b: wm.bbox_to_source(*b)
    raise ValueError(arm)


def parse(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[4:] if text.startswith("json") else text
    return json.loads(text)


def gemini_ask(model: str):
    from google import genai  # type: ignore
    from google.genai import types  # type: ignore

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

    def ask(image) -> Answer:
        ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        h, w = image.shape[:2]
        r = client.models.generate_content(
            model=model,
            contents=[types.Part.from_bytes(data=buf.tobytes(), mime_type="image/jpeg"), PROMPT.format(w=w, h=h)],
        )
        data = parse(r.text)
        tokens = 0
        for d in getattr(r.usage_metadata, "prompt_tokens_details", None) or []:
            if str(getattr(d, "modality", "")).upper().endswith("IMAGE"):
                tokens += int(getattr(d, "token_count", 0) or 0)
        return Answer(frozenset(e.get("event_type") for e in data.get("events", [])), tokens, data)

    return ask


def load_image(ref: str, base: Path):
    """A local path (relative to the manifest), an https link (the backend's
    /api/events/regression-set export) or a data: URI."""
    import base64
    import urllib.request

    import numpy as np

    if ref.startswith("data:"):
        data = base64.b64decode(ref.split(",", 1)[1])
    elif ref.startswith(("https://", "http://")):
        with urllib.request.urlopen(ref, timeout=30) as r:  # noqa: S310 — operator-supplied manifest
            data = r.read()
    else:
        return cv2.imread(str(base / ref))
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def evaluate(manifest: list[dict], ask, densities=DENSITIES, out_dir: Path | None = None, base: Path = Path(".")):
    """Run every frame through every arm. Returns (rows, summary, decision)."""
    rows = []
    for i, item in enumerate(manifest):
        try:
            frame = load_image(item.get("image") or "", base)
        except Exception as exc:  # noqa: BLE001 — skip the frame, keep the run
            print(f"skip {item.get('image', '')[:80]}: {exc}", file=sys.stderr)
            continue
        if frame is None:
            print(f"skip {item['image']}: unreadable", file=sys.stderr)
            continue
        lighting = item.get("lighting", "unknown")
        truth = frozenset(item.get("truth") or [])
        rois = [tuple(r) for r in item.get("rois") or []]
        full = ask(frame) if ask else None
        for density in densities:
            for arm in ARMS:
                img, _to_source = arm_image(frame, arm, density, rois)
                if out_dir is not None:
                    cv2.imwrite(str(out_dir / f"{i:05d}_{arm}_{int(density * 100):02d}.jpg"), img)
                if ask is None:
                    continue
                a = ask(img)
                rows.append({
                    "image": item["image"], "lighting": lighting, "arm": arm, "density": density,
                    "agrees": a.types == full.types,
                    "false_negative": bool(truth) and not truth <= a.types,
                    "has_truth": "truth" in item,
                    "image_tokens": a.image_tokens, "full_image_tokens": full.image_tokens,
                })
    summary = summarise(rows)
    return rows, summary, decide(summary)


def summarise(rows):
    acc = defaultdict(lambda: {"n": 0, "agree": 0, "fn": 0, "labelled": 0, "tokens": 0})
    for r in rows:
        s = acc[(r["lighting"], r["density"], r["arm"])]
        s["n"] += 1
        s["agree"] += r["agrees"]
        s["tokens"] += r["image_tokens"]
        if r["has_truth"]:
            s["labelled"] += 1
            s["fn"] += r["false_negative"]
    out = {}
    for (lighting, density, arm), s in acc.items():
        out[f"{lighting}/{density}/{arm}"] = {
            "n": s["n"],
            "agreement": s["agree"] / s["n"],
            "fn_rate": s["fn"] / s["labelled"] if s["labelled"] else None,
            "mean_image_tokens": s["tokens"] / s["n"],
        }
    return out


def _score(m):
    return m["agreement"] - (m["fn_rate"] or 0.0)


def decide(summary) -> dict:
    """The spec's gate, on night frames, at every budget measured."""
    per_density = {}
    for key, m in summary.items():
        lighting, density, arm = key.split("/")
        if lighting == "night":
            per_density.setdefault(density, {})[arm] = m
    if not per_density:
        return {"verdict": "no night frames: the gate cannot be evaluated", "winners": {}}
    winners = {}
    for density, arms in per_density.items():
        if not set(ARMS) <= arms.keys():
            continue
        best = max(ARMS, key=lambda a: (_score(arms[a]), a == "uniform", a == "crop"))
        winners[density] = best
    if winners and all(w == "variable" for w in winners.values()):
        verdict = "proceed to Phase 1: foveation beats uniform and crop on night footage"
    elif winners and sum(w == "crop" for w in winners.values()) >= sum(w == "uniform" for w in winners.values()):
        verdict = "crop wins: implement crop, delete the foveation design"
    else:
        verdict = "uniform wins or ties: stop, the result does not transfer to CCTV"
    return {"verdict": verdict, "winners": winners}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("manifest", help="JSONL, or the JSON body of GET /api/events/regression-set")
    p.add_argument("--out", default="foveation_eval_out")
    p.add_argument("--model", default="gemini-2.5-flash")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--densities", default=",".join(str(d) for d in DENSITIES))
    args = p.parse_args(argv)

    manifest_path = Path(args.manifest)
    text = manifest_path.read_text()
    if text.lstrip().startswith("{") and '"items"' in text[:200]:
        manifest = json.loads(text)["items"]
    else:
        manifest = [json.loads(line) for line in text.splitlines() if line.strip()]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ask = None if args.dry_run else gemini_ask(args.model)
    densities = tuple(float(d) for d in args.densities.split(","))
    rows, summary, decision = evaluate(manifest, ask, densities, out_dir=out, base=manifest_path.parent)
    (out / "rows.json").write_text(json.dumps(rows, indent=1))
    (out / "summary.json").write_text(json.dumps({"summary": summary, "decision": decision}, indent=1))
    if args.dry_run:
        print(f"wrote arm images for {len(manifest)} frames to {out}/ (no model calls)")
        return 0
    for key in sorted(summary):
        m = summary[key]
        fn = "—" if m["fn_rate"] is None else f"{m['fn_rate']:.0%}"
        print(f"{key:28s} n={m['n']:4d} agree={m['agreement']:.0%} fn={fn:>4s} img_tokens={m['mean_image_tokens']:.0f}")
    print("\nGATE:", decision["verdict"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
