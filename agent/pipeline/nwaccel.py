"""The Rust (``nwframe``) versions of the per-sample stages, with the Python
code kept as the fallback.

``RUST_STAGES`` = ``auto`` (default: use nwframe when it is installed) or
``off``. Covered here: YOLO detect + pose (one shared onnxruntime engine that
batches across cameras, preprocessing and decoding in Rust), ByteTrack + the
smoother + line and polygon zones, snapshot / live-frame encoding with the
boxes drawn, and the stripes-v2 re-ID vector. The per-frame loop has its own
switch, ``FRAME_LOOP`` (``frame_source.py``).

The engine loads the onnxruntime shared library that the ``onnxruntime``
wheel already installs, so there is one copy of the runtime on the box.
"""
from __future__ import annotations

import glob
import logging
import os
import threading

from config import config

logger = logging.getLogger(__name__)

try:
    import nwframe  # type: ignore
except ImportError:  # pragma: no cover - depends on the build
    nwframe = None

_lock = threading.Lock()
_runtime: bool | None = None


def rust():
    """The nwframe module, or None when it is absent or RUST_STAGES=off."""
    if nwframe is None or config.rust_stages.lower() == "off":
        return None
    return nwframe


def onnxruntime_library() -> str | None:
    try:
        import onnxruntime
    except ImportError:
        return None
    capi = os.path.join(os.path.dirname(onnxruntime.__file__), "capi")
    for pattern in ("libonnxruntime.so*", "libonnxruntime*.dylib", "onnxruntime.dll"):
        found = sorted(p for p in glob.glob(os.path.join(capi, pattern)) if "providers" not in p)
        if found:
            return found[-1]
    return None


def inference():
    """nwframe ready to run models (onnxruntime loaded), or None."""
    global _runtime
    nw = rust()
    if nw is None:
        return None
    with _lock:
        if _runtime is None:
            lib = os.environ.get("ORT_DYLIB_PATH") or onnxruntime_library()
            try:
                if lib is None:
                    raise RuntimeError("onnxruntime shared library not found")
                nw.init_onnxruntime(lib, config.yolo_intra_threads)
                _runtime = True
            except Exception as exc:  # noqa: BLE001 - fall back to Python
                logger.warning("Rust inference unavailable (%s); using onnxruntime from Python", exc)
                _runtime = False
    return nw if _runtime else None


def model_file(path: str) -> str:
    """``path``, or its ``.int8.onnx`` sibling when YOLO_PRECISION=int8 and
    the file exists (made by ``tools/quantize_int8.py``)."""
    if config.yolo_precision.lower() == "int8":
        q = path[:-5] + ".int8.onnx" if path.endswith(".onnx") else path + ".int8"
        if os.path.exists(q):
            return q
        logger.warning("YOLO_PRECISION=int8 but %s does not exist; using %s", q, path)
    return path


_ORT_NAMES = {
    "cuda": "CUDAExecutionProvider", "openvino": "OpenVINOExecutionProvider",
    "coreml": "CoreMLExecutionProvider", "directml": "DmlExecutionProvider",
    "xnnpack": "XnnpackExecutionProvider",
}


def ort_providers() -> list[str]:
    """INFERENCE_PROVIDER for the Python onnxruntime path: the providers this
    onnxruntime build has, CPU last."""
    want = config.inference_provider.lower()
    if want in ("", "cpu"):
        return ["CPUExecutionProvider"]
    try:
        import onnxruntime
        have = set(onnxruntime.get_available_providers())
    except ImportError:
        have = set()
    names = list(_ORT_NAMES) if want == "auto" else [want]
    chosen = [_ORT_NAMES[n] for n in names if _ORT_NAMES.get(n) in have]
    if not chosen:
        logger.warning("INFERENCE_PROVIDER=%s not in this onnxruntime build; using CPU", want)
    return chosen + ["CPUExecutionProvider"]
