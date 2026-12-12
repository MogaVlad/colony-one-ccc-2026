"""Cached deep-learning models for the contest (CPU): verify they load offline, fetch the missing ones.

  .venv/bin/python scripts/dl_models.py                 load every model with HF_HUB_OFFLINE=1 + one tiny forward pass
  .venv/bin/python scripts/dl_models.py --fetch         first download the models that do not load offline
  .venv/bin/python scripts/dl_models.py --only clip,resnet18

Downloads go through the same loaders the workers use, so only the files they need land in ~/.cache/huggingface
(e.g. CLIP's pytorch_model.bin, not its TF/Flax weights). Exit 1 if any model fails the offline check.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

# (loader, HF repo / timm name); timm names resolve to the HF repo timm/<name>
MODELS = [
    ("st", "sentence-transformers/all-MiniLM-L6-v2"),
    ("st", "BAAI/bge-small-en-v1.5"),
    ("clip", "openai/clip-vit-base-patch32"),
    ("timm", "resnet18.a1_in1k"),
    ("timm", "efficientnet_b0.ra_in1k"),
    ("timm", "convnext_tiny.fb_in22k_ft_in1k"),
    ("timm", "vit_small_patch14_dinov2.lvd142m"),
]


def load(kind: str, name: str) -> int:
    """Load the model the way ccckit / the workers do, run one forward pass, return the feature dimension."""
    import torch
    torch.set_num_threads(min(4, os.cpu_count() or 1))
    with torch.inference_mode():
        if kind == "st":
            from sentence_transformers import SentenceTransformer
            m = SentenceTransformer(name, device="cpu")
            return int(m.encode(["a bird flies back along the same route"], normalize_embeddings=True).shape[1])
        if kind == "timm":
            import timm
            m = timm.create_model(name, pretrained=True, num_classes=0).eval()
            cfg = timm.data.resolve_data_config({}, model=m)
            return int(m(torch.zeros(1, *cfg["input_size"])).shape[1])
        if kind == "clip":
            from PIL import Image
            from transformers import CLIPModel, CLIPProcessor
            m, p = CLIPModel.from_pretrained(name).eval(), CLIPProcessor.from_pretrained(name)
            x = p(text=["a photo of a bird"], images=Image.new("RGB", (224, 224)), return_tensors="pt", padding=True)
            return int(m(**x).image_embeds.shape[1])
    raise ValueError(f"unknown loader {kind!r}")


def verify(models) -> list[dict]:
    """Offline check in a child process (HF_HUB_OFFLINE must be set before huggingface_hub is imported)."""
    env = {**os.environ, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    r = subprocess.run([sys.executable, __file__, "--child", json.dumps(models)], env=env, capture_output=True, text=True)
    rows = [json.loads(ln) for ln in r.stdout.splitlines() if ln.startswith("{")]
    done = {(x["kind"], x["name"]) for x in rows}
    rows += [{"kind": k, "name": n, "ok": False, "error": f"child crashed: {r.stderr.strip()[-300:]}"}
             for k, n in models if (k, n) not in done]
    return rows


def child(models) -> None:
    for kind, name in models:
        t = time.time()
        try:
            row = {"kind": kind, "name": name, "ok": True, "dim": load(kind, name)}
        except Exception as exc:  # noqa: BLE001 - report every model
            row = {"kind": kind, "name": name, "ok": False, "error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:200]}"}
        row["s"] = round(time.time() - t, 1)
        print(json.dumps(row), flush=True)


def main() -> int:
    a = sys.argv[1:]
    if a[:1] == ["--child"]:
        child([tuple(x) for x in json.loads(a[1])])
        return 0
    models = MODELS
    if "--only" in a:
        keys = a[a.index("--only") + 1].split(",")
        models = [m for m in MODELS if any(k in m[1] for k in keys)]
    rows = verify(models)
    if "--fetch" in a and any(not r["ok"] for r in rows):
        for r in rows:
            if not r["ok"]:
                t = time.time()
                print(f"fetching {r['name']} ...", flush=True)
                try:
                    load(r["kind"], r["name"])
                    print(f"  downloaded in {time.time() - t:.0f}s", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"  download failed: {type(exc).__name__}: {str(exc).splitlines()[0][:200]}", flush=True)
        rows = verify(models)
    for r in rows:
        print(f"{'OK  ' if r['ok'] else 'FAIL'} {r['kind']:4s} {r['name']:40s} "
              + (f"dim={r['dim']:<5d} {r['s']:5.1f}s" if r["ok"] else r.get("error", "")))
    bad = [r["name"] for r in rows if not r["ok"]]
    print(f"{len(rows) - len(bad)}/{len(rows)} models load offline (HF_HUB_OFFLINE=1)"
          + (f"; missing: {', '.join(bad)} -> scripts/dl_models.py --fetch" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
