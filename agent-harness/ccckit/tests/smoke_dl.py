"""Text / image smoke test. Torch-based parts (sentence-transformers, timm, CLIP) run only when installed, offline
(HF_HUB_OFFLINE=1) on the cached models; a part whose model is not cached is reported as SKIP
(scripts/dl_models.py --fetch caches them). Without torch the torch-free fallbacks are tested."""
import os, sys, time
os.environ.setdefault("HF_HUB_OFFLINE", "1")
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from ccckit import text, image
from ccckit._optional import available
have = available()
docs = ["the bird flies back along the same route", "they orbit a chosen land together", "they split up on the way back",
        "worms only live in hot regions", "nest together then go off alone", "predators waiting on bluetit routes"] * 10
y = list(range(6)) * 10
pred, cv = text.tfidf_clf(docs, y, docs[:6], cv=3); print("tfidf", pred, round(cv, 3))
p2, s2 = text.tfidf_clf(["alpha beta"] * 3 + ["gamma delta"] * 3 + ["eps zeta"] * 2, [0] * 3 + [1] * 3 + [2] * 2, ["alpha beta"])
print("tfidf tiny classes (folds shrink to 2)", p2, s2); assert list(p2) == [0] and s2 is not None
labels = {"Bluetit": "palindromic route, flies back along the same path", "Blackfinch": "closed loop orbit around a region"}
queries = ["it flies back along the same path it came", "a closed loop orbit around one region"]
lab, _ = text.tfidf_zero_shot(queries, labels); print("tfidf zero-shot", lab); assert lab == ["Bluetit", "Blackfinch"]
idx, _ = text.tfidf_nearest(["orbit a land"], docs[:6], k=2); print("tfidf nearest", idx[0]); assert idx[0][0] == 1
rng = np.random.default_rng(0)
arrs = rng.integers(0, 255, (40, 64, 64, 3), dtype=np.uint8); yy = (arrs[..., 0].mean((1, 2)) > 127).astype(int)
F = image.classic_features(arrs); p, _ = image.linear_head(F[:30], yy[:30], F[30:]); print("classic features", F.shape, "head ok", p.shape)
def cached(fn, what):
    """Run fn; SKIP (not fail) when the model is simply not in the HF cache."""
    try:
        return fn()
    except OSError as e:  # LocalEntryNotFoundError / "couldn't find them in the cached files"
        print(f"SKIP {what}: model not cached ({str(e).splitlines()[0][:80]}); run scripts/dl_models.py --fetch")
if have["sentence_transformers"]:
    for M in (os.environ.get("ST_MODEL", "sentence-transformers/all-MiniLM-L6-v2"), "BAAI/bge-small-en-v1.5"):
        t = time.time()
        r = cached(lambda: text.zero_shot(["it returns the same way it came", "circles around one country"], labels, model=M), M)
        if r:
            print("st zero-shot", M, r[0], f"{time.time()-t:.1f}s"); assert r[0] == ["Bluetit", "Blackfinch"]
else:
    print("SKIP sentence-transformers zero-shot (not installed)")
if have["torch"] and have["timm"]:
    import torch
    print("torch threads", torch.get_num_threads())
    t = time.time(); F = image.embed(arrs, "resnet18", pretrained=False); print("embed (random weights)", F.shape, f"{time.time()-t:.1f}s")
    p, _ = image.linear_head(F[:30], yy[:30], F[30:]); print("head ok", p.shape)
    t = time.time(); F = cached(lambda: image.embed(arrs, "resnet18.a1_in1k"), "timm resnet18.a1_in1k")
    if F is not None:
        print("embed cached resnet18.a1_in1k", F.shape, f"{time.time()-t:.1f}s"); assert F.shape == (40, 512)
    small = rng.integers(0, 255, (24, 32, 32, 3), dtype=np.uint8); ys = (small[..., 1].mean((1, 2)) > 127).astype(int)
    t = time.time(); fa = image.finetune(small, ys, small[:8], model_name="resnet18", epochs=1, pretrained=False, bs=8)
    fb = image.finetune(small, ys, small[:8], model_name="resnet18", epochs=1, pretrained=False, bs=8)
    print("finetune deterministic", bool((fa == fb).all()), f"{time.time()-t:.1f}s"); assert (fa == fb).all()
    cols = np.stack([np.full((32, 32, 3), c, np.uint8) for c in [(220, 30, 30), (30, 30, 220), (30, 200, 30)]])
    t = time.time(); r = cached(lambda: image.clip_zero_shot(cols, ["red", "blue", "green"], template="a {} square"), "CLIP")
    if r:
        print("clip zero-shot", r[0], f"{time.time()-t:.1f}s"); assert r[0] == ["red", "blue", "green"]
else:
    try:
        image.embed(arrs[:2])
        raise AssertionError("embed should raise without torch")
    except ImportError as e:
        print("SKIP timm embed (not installed); graceful error:", str(e)[:90])
print("SMOKE_DL OK")
