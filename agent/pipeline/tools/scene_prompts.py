"""Export the scene embedder and the prompt vectors it compares against.

    pip install open_clip_torch onnx torch
    python -m tools.scene_prompts models/scene.onnx models/scene_prompts.json "smoke or fire" "a crowd" "flooded floor"

Writes the CLIP image encoder (224x224, CLIP mean/std, L2-normalised by the
box) and {prompt: vector} computed here, off the box, so the box runs no
text model. A task agent's `scene` prompt must be one of these strings: add
one = run this again with the full list. Set SCENE_MODEL_PATH and
SCENE_PROMPTS_PATH.
"""

from __future__ import annotations

import json
import sys


def export(model_path: str, prompts_path: str, prompts: list[str], arch: str = "ViT-B-32", tag: str = "laion2b_s34b_b79k") -> None:
    import open_clip
    import torch

    model, _, _ = open_clip.create_model_and_transforms(arch, pretrained=tag)
    model.eval()
    tok = open_clip.get_tokenizer(arch)
    with torch.no_grad():
        t = model.encode_text(tok(prompts))
        t = t / t.norm(dim=-1, keepdim=True)

    class Image(torch.nn.Module):
        def __init__(self, m):
            super().__init__()
            self.m = m

        def forward(self, x):
            return self.m.encode_image(x)

    torch.onnx.export(Image(model), torch.zeros(1, 3, 224, 224), model_path, input_names=["image"],
                      output_names=["embedding"], dynamic_axes={"image": {0: "n"}, "embedding": {0: "n"}}, opset_version=17)
    with open(prompts_path, "w") as f:
        json.dump({p: v.tolist() for p, v in zip(prompts, t)}, f)
    print(f"wrote {model_path} and {prompts_path} ({len(prompts)} prompts)")


if __name__ == "__main__":
    if len(sys.argv) < 4:
        raise SystemExit(__doc__)
    export(sys.argv[1], sys.argv[2], sys.argv[3:])
