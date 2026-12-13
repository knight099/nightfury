"""On-demand skills for task agents on the Python pipeline: the same Rust code
nwpipe runs (nwframe.PlateReader / OpenVocab / SceneEmbedder), loaded once
when their model paths are set. Without nwframe or a model, that skill is
absent and the agent's heartbeat report names it."""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def class_list(v: str) -> list[str]:
    """A JSON list, or a file holding one, one name a line, or a CSV with a
    `display_name` column (YAMNet's class map)."""
    try:
        text = v if v.lstrip().startswith("[") else open(v).read()
    except OSError:
        return []
    try:
        out = json.loads(text)
        return [str(x) for x in out] if isinstance(out, list) else []
    except ValueError:
        pass
    import csv
    rows = [r for r in csv.reader(l for l in text.splitlines() if l.strip())]
    if not rows:
        return []
    if "display_name" in rows[0]:
        i = rows[0].index("display_name")
        return [r[i] for r in rows[1:] if len(r) > i]
    return [l.strip() for l in text.splitlines() if l.strip()]


class Skills:
    def __init__(self) -> None:
        self.plates = self.open_vocab = self.scene = self.audio = None
        try:
            import nwframe  # type: ignore
        except ImportError:
            return
        provider = _env("INFERENCE_PROVIDER", "cpu")
        if _env("PLATE_OCR_MODEL_PATH"):
            try:
                self.plates = nwframe.PlateReader(
                    _env("PLATE_OCR_MODEL_PATH"), _env("PLATE_OCR_ALPHABET", "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_"),
                    _env("PLATE_OCR_PAD", "_") or "_", _env("PLATE_DETECT_MODEL_PATH") or None, provider)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"plate_ocr unavailable: {e}")
        if _env("OPEN_VOCAB_MODEL_PATH"):
            try:
                self.open_vocab = nwframe.OpenVocab(_env("OPEN_VOCAB_MODEL_PATH"), class_list(_env("OPEN_VOCAB_CLASSES")), provider)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"open_vocab unavailable: {e}")
        self.audio = None
        if _env("AUDIO_MODEL_PATH"):
            from edge_inputs import load_classifier
            self.audio = load_classifier()
        if _env("SCENE_MODEL_PATH"):
            try:
                prompts = open(_env("SCENE_PROMPTS_PATH")).read() if _env("SCENE_PROMPTS_PATH") else "{}"
                self.scene = nwframe.SceneEmbedder(_env("SCENE_MODEL_PATH"), prompts, provider)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"scene_embed unavailable: {e}")

    def available(self, base: list[str]) -> list[str]:
        out = list(base)
        out += [n for n, m in (("plate_ocr", self.plates), ("open_vocab", self.open_vocab), ("scene_embed", self.scene)) if m is not None]
        out += ["audio_onset", "sensor"] + (["audio_classify"] if self.audio is not None else [])
        return out

    def status(self) -> dict:
        return {"plate_ocr": self.plates is not None, "open_vocab": self.open_vocab is not None,
                "scene_embed": self.scene is not None, "audio_classify": self.audio is not None}


_shared: Skills | None = None


def shared_skills() -> Skills:
    global _shared
    if _shared is None:
        _shared = Skills()
    return _shared
