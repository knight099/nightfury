"""Export an open-vocabulary detector with a fixed vocabulary for the box.

    pip install ultralytics
    python -m tools.open_vocab_export "forklift,hard hat,safety vest,pallet" models/open_vocab.onnx

Uses YOLO-World (set_classes bakes the text embeddings into the graph), exported
end-to-end like the stock detector, batch-dynamic. Writes the class names next
to it (`<model>.classes.json`): set OPEN_VOCAB_MODEL_PATH and
OPEN_VOCAB_CLASSES to the two paths. Change the vocabulary = run this again.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path


def export(classes: list[str], dst: str, weights: str = "yolov8s-worldv2.pt") -> None:
    from ultralytics import YOLOWorld

    model = YOLOWorld(weights)
    model.set_classes(classes)
    out = model.export(format="onnx", dynamic=True, nms=True, imgsz=640)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    shutil.move(out, dst)
    Path(dst + ".classes.json").write_text(json.dumps(classes))
    print(f"wrote {dst} and {dst}.classes.json ({len(classes)} classes)")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    export([c.strip() for c in sys.argv[1].split(",") if c.strip()], sys.argv[2], *(sys.argv[3:4]))
