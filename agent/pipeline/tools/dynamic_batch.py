"""Give a YOLO ONNX export a dynamic batch dimension.

The stock Ultralytics export fixes batch = 1 and bakes it into a few
Reshape shapes, so the shared Rust engine (nwframe.Detector) could only run
one camera's frame per inference. This marks the input/output batch as
dynamic and turns each Reshape target starting with a literal 1 into -1
(or 0, copy from input, when the shape already has a -1), then checks that
batch 4 runs and that each item matches a batch-1 run of the original.

    python -m tools.dynamic_batch models/yolo26n.onnx models/yolo26n.onnx

Needs ``pip install onnx``. A batch-1 call on the result gives the same
output as the original, so the Python path is unaffected.
"""
import argparse
import sys

import numpy as np


def make_dynamic(src: str, dst: str) -> int:
    import onnx
    from onnx import numpy_helper

    m = onnx.load(src)
    g = m.graph
    g.input[0].type.tensor_type.shape.dim[0].dim_param = "batch"
    for o in g.output:
        o.type.tensor_type.shape.dim[0].dim_param = "batch"
    del g.value_info[:]
    inits = {i.name: i for i in g.initializer}
    consts = {n.output[0]: n for n in g.node if n.op_type == "Constant"}
    changed = 0
    for n in g.node:
        if n.op_type != "Reshape":
            continue
        name = n.input[1]
        if name in inits:
            arr = numpy_helper.to_array(inits[name]).copy()
        elif name in consts:
            arr = numpy_helper.to_array(consts[name].attribute[0].t).copy()
        else:
            continue
        if arr.ndim != 1 or len(arr) == 0 or arr[0] != 1:
            continue
        arr[0] = 0 if (arr == -1).any() else -1
        if name in inits:
            inits[name].CopyFrom(numpy_helper.from_array(arr.astype(np.int64), name))
        else:
            consts[name].attribute[0].t.CopyFrom(numpy_helper.from_array(arr.astype(np.int64)))
        changed += 1
    onnx.save(m, dst)
    return changed


def check(original: str, dynamic: str, size: int = 640) -> float:
    import onnxruntime as ort

    x = np.random.default_rng(0).random((4, 3, size, size), dtype=np.float32)
    dyn = ort.InferenceSession(dynamic)
    ref = ort.InferenceSession(original)
    name = dyn.get_inputs()[0].name
    out = dyn.run(None, {name: x})[0]
    return max(float(np.abs(out[i:i + 1] - ref.run(None, {name: x[i:i + 1]})[0]).max()) for i in range(4))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("src")
    p.add_argument("dst")
    a = p.parse_args()
    import shutil
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".onnx") as orig:
        shutil.copyfile(a.src, orig.name)
        n = make_dynamic(orig.name, a.dst)
        diff = check(orig.name, a.dst)
    print(f"{a.dst}: {n} reshapes made batch-dynamic; batch 4 vs batch 1 max diff {diff:.2e}")
    return 0 if diff < 1e-2 else 1


if __name__ == "__main__":
    sys.exit(main())
