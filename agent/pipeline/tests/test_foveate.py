"""Foveation warp: exact inverse, edges preserved, k=0 is a resize; Phase 0 harness."""
import json

import cv2
import numpy as np
import pytest

import foveate
from tools import foveation_eval as ev

SRC = (1280, 720)


@pytest.mark.parametrize("fix", [(640, 360), (100, 650), (1200, 40)])
@pytest.mark.parametrize("k", [0.0, 1.0, 2.5, 4.0])
def test_round_trip_is_exact(fix, k):
    wm = foveate.build_warp(SRC, foveate.canvas_for_density(SRC, 0.1), fix, k)
    rng = np.random.default_rng(0)
    xs, ys = rng.uniform(0, SRC[0], 500), rng.uniform(0, SRC[1], 500)
    cx, cy = wm.to_canvas(xs, ys)
    bx, by = wm.to_source(cx, cy)
    assert np.allclose(bx, xs, atol=1e-6) and np.allclose(by, ys, atol=1e-6)
    cw, ch = wm.canvas_size
    assert cx.min() >= -1e-6 and cx.max() <= cw + 1e-6 and cy.min() >= -1e-6 and cy.max() <= ch + 1e-6


def test_frame_edges_map_to_canvas_edges_and_fovea_is_magnified():
    wm = foveate.build_warp(SRC, (400, 225), (320, 200), 2.5)
    for corner in [(0, 0), (1280, 0), (1280, 720), (0, 720)]:
        cx, cy = wm.to_canvas(*corner)
        assert {round(float(cx)), round(float(cy))} <= {0, 400, 225}
    # 10 source px at the fixation span more canvas px than a uniform resize would.
    a = np.array(wm.to_canvas(320, 200)); b = np.array(wm.to_canvas(330, 200))
    assert np.linalg.norm(b - a) > 10 * 400 / 1280 * 1.5


def test_k_zero_equals_uniform_resize():
    wm = foveate.build_warp(SRC, (320, 180), (640, 360), 0.0)
    x, y = wm.to_source(np.array([0.0, 160, 320]), np.array([0.0, 90, 180]))
    assert np.allclose(x, [0, 640, 1280]) and np.allclose(y, [0, 360, 720])


def test_bbox_to_source_contains_the_original_box():
    wm = foveate.build_warp(SRC, (400, 225), (600, 300), 3.0)
    box = (500, 250, 760, 420)
    cx, cy = wm.to_canvas(np.array([box[0], box[2]]), np.array([box[1], box[3]]))
    back = wm.bbox_to_source(cx[0], cy[0], cx[1], cy[1])
    assert back[0] <= box[0] + 1 and back[1] <= box[1] + 1 and back[2] >= box[2] - 1 and back[3] >= box[3] - 1


def test_apply_and_crop_match_the_pixel_budget():
    frame = np.random.default_rng(1).integers(0, 255, (720, 1280, 3), dtype=np.uint8)
    canvas = foveate.canvas_for_density(SRC, 0.1)
    out = foveate.apply(frame, foveate.build_warp(SRC, canvas, (640, 360), 2.5))
    assert out.shape[1::-1] == canvas
    img, win = foveate.crop(frame, (600, 300, 660, 420), canvas)
    assert img.shape[1::-1] == canvas and (win[2] - win[0], win[3] - win[1]) == canvas  # native resolution
    big, win = foveate.crop(frame, (0, 0, 1200, 700), canvas)
    assert big.shape[1::-1] == canvas and win[2] - win[0] >= 1200


def test_dispersion_guard():
    assert foveate.choose_fixation([], SRC) is None
    assert foveate.choose_fixation([(600, 300, 640, 400)], SRC) == (620, 350)
    assert foveate.choose_fixation([(10, 10, 60, 120), (1200, 600, 1270, 710)], SRC) is None


def _night(arm_scores):
    return {f"night/0.1/{a}": {"n": 10, "agreement": s, "fn_rate": 0.0, "mean_image_tokens": 0}
            for a, s in arm_scores.items()}


def test_gate():
    assert ev.decide(_night({"uniform": 0.5, "crop": 0.6, "variable": 0.8}))["verdict"].startswith("proceed")
    assert ev.decide(_night({"uniform": 0.5, "crop": 0.9, "variable": 0.8}))["verdict"].startswith("crop wins")
    assert ev.decide(_night({"uniform": 0.8, "crop": 0.8, "variable": 0.8}))["verdict"].startswith("uniform")
    assert "no night" in ev.decide({})["verdict"]


def test_harness_end_to_end_with_a_fake_model(tmp_path):
    frame = np.zeros((720, 1280, 3), np.uint8)
    cv2.rectangle(frame, (600, 300), (660, 420), (255, 255, 255), -1)
    cv2.imwrite(str(tmp_path / "a.jpg"), frame)
    (tmp_path / "m.jsonl").write_text(json.dumps(
        {"image": "a.jpg", "lighting": "night", "truth": ["person"], "rois": [[600, 300, 660, 420]]}) + "\n")

    def ask(img):  # "sees" the person only when it covers enough pixels
        mask = img.mean(axis=2) > 128
        seen = mask.sum() > 0.004 * img.shape[0] * img.shape[1] and mask.sum() > 60
        return ev.Answer(frozenset({"person"} if seen else set()), img.shape[0] * img.shape[1] // 750, {})

    manifest = [json.loads(line) for line in (tmp_path / "m.jsonl").read_text().splitlines()]
    rows, summary, decision = ev.evaluate(manifest, ask, densities=(0.03,), out_dir=tmp_path, base=tmp_path)
    assert len(rows) == 3 and (tmp_path / "00000_variable_03.jpg").exists()
    assert summary["night/0.03/crop"]["agreement"] == 1.0
    assert decision["winners"]


def test_dry_run_cli(tmp_path):
    cv2.imwrite(str(tmp_path / "a.jpg"), np.zeros((720, 1280, 3), np.uint8))
    (tmp_path / "m.jsonl").write_text(json.dumps({"image": "a.jpg"}) + "\n")
    assert ev.main([str(tmp_path / "m.jsonl"), "--out", str(tmp_path / "o"), "--dry-run"]) == 0
    assert len(list((tmp_path / "o").glob("*.jpg"))) == 9


def test_harness_reads_the_backend_export_with_data_uris(tmp_path):
    import base64
    ok, buf = cv2.imencode(".jpg", np.zeros((720, 1280, 3), np.uint8))
    uri = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()
    (tmp_path / "export.json").write_text(json.dumps({"count": 1, "items": [
        {"image": uri, "lighting": "night", "truth": [], "rois": []}]}))
    assert ev.main([str(tmp_path / "export.json"), "--out", str(tmp_path / "o"), "--dry-run"]) == 0
    assert len(list((tmp_path / "o").glob("*.jpg"))) == 9
