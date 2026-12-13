"""Make a plate recogniser loadable by nwframe's PlateReader.

fast-plate-ocr (and similar CCT recognisers) export ONNX taking uint8
[N, H, W, C] and returning [N, slots * alphabet] (or [N, slots, alphabet]).
The engine feeds float32 [N, C, H, W] in 0..1, so this wraps the graph:
input * 255 -> Cast(uint8) -> Transpose(NCHW -> NHWC) -> original model.

    pip install onnx
    python -m tools.plate_ocr_wrap in.onnx models/plate_ocr.onnx

Then set PLATE_OCR_MODEL_PATH, and PLATE_OCR_ALPHABET / PLATE_OCR_PAD to the
model's alphabet and pad character (its config file lists both).
"""

from __future__ import annotations

import sys


def wrap(src: str, dst: str) -> None:
    import onnx
    from onnx import TensorProto, helper

    m = onnx.load(src)
    g = m.graph
    inp = g.input[0]
    dims = [d.dim_value or d.dim_param or "N" for d in inp.type.tensor_type.shape.dim]
    if len(dims) != 4:
        raise SystemExit(f"expected a 4-D input, got {dims}")
    if inp.type.tensor_type.elem_type == TensorProto.FLOAT and dims[1] in (1, 3):
        raise SystemExit("already float NCHW; use it as is")
    n, h, w, c = dims
    old = inp.name
    new_in = helper.make_tensor_value_info("image_nchw", TensorProto.FLOAT, [n, c, h, w])
    scale = helper.make_tensor("k255", TensorProto.FLOAT, [], [255.0])
    nodes = [
        helper.make_node("Mul", ["image_nchw", "k255"], ["scaled"]),
        helper.make_node("Cast", ["scaled"], ["as_u8"], to=inp.type.tensor_type.elem_type),
        helper.make_node("Transpose", ["as_u8"], [old], perm=[0, 2, 3, 1]),
    ]
    g.initializer.append(scale)
    del g.input[0]
    g.input.insert(0, new_in)
    for i, node in enumerate(nodes):
        g.node.insert(i, node)
    onnx.checker.check_model(m)
    onnx.save(m, dst)
    print(f"wrote {dst}: float [N,{c},{h},{w}] 0..1 -> {[o.name for o in g.output]}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    wrap(sys.argv[1], sys.argv[2])
