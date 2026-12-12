"""Images: classical CV first (exact colours, masks, blobs), then frozen-embedding + linear head, then fine-tune."""
from pathlib import Path

import numpy as np
from PIL import Image


def load_dir(d, pattern="*.png", size=None):
    files = sorted(Path(d).glob(pattern))
    imgs = [Image.open(f).convert("RGB") for f in files]
    if size:
        imgs = [i.resize(size) for i in imgs]
    return files, np.stack([np.asarray(i) for i in imgs])


def color_mask(arr, rgb, tol=0):
    """Boolean mask of pixels equal (within tol) to an exact RGB, e.g. clouds [255,255,255], fence [64,40,36]."""
    return (np.abs(arr.astype(int) - np.array(rgb)) <= tol).all(-1)


def merge_occluded(a, b, occ_rgb=(255, 255, 255)):
    """Two views where occluders never overlap -> one clean image (CCC 2023b L3 clouds)."""
    out = a.copy()
    m = color_mask(a, occ_rgb)
    out[m] = b[m]
    return out


def blobs(mask, min_area=5):
    """Connected components -> list of (cx, cy, area). x = column, y = row (check the statement's convention)."""
    from scipy import ndimage
    lab, n = ndimage.label(mask)
    out = []
    for i in range(1, n + 1):
        ys, xs = np.nonzero(lab == i)
        if len(xs) >= min_area:
            out.append((float(xs.mean()), float(ys.mean()), int(len(xs))))
    return out


def dominant_colors(arr, k=8):
    """Most frequent exact colours in an image batch; reveals 'all animals share colour X' style shortcuts."""
    flat = arr.reshape(-1, 3)
    vals, cnt = np.unique(flat, axis=0, return_counts=True)
    order = np.argsort(-cnt)[:k]
    return [(tuple(int(x) for x in vals[i]), int(cnt[i])) for i in order]


def embed(arrs, model_name="resnet18.a1_in1k", batch=64, device=None, pretrained=True, **model_kw):
    """Frozen timm backbone features (N, D) from cached weights (run with HF_HUB_OFFLINE=1). Extra kwargs go to
    timm.create_model, e.g. img_size=224 for vit_small_patch14_dinov2 (default 518 px is ~4 img/s on CPU).
    Needs torch + timm; without them use classic_features()."""
    from ccckit._optional import require
    torch, timm = require("torch"), require("timm")
    device = device or ("cuda" if torch.cuda.is_available() else "cpu")  # ROCm builds also report 'cuda'
    m = timm.create_model(model_name, pretrained=pretrained, num_classes=0, **model_kw).eval().to(device)
    cfg = timm.data.resolve_data_config({}, model=m)
    if "img_size" in model_kw:  # the pretrained config still says the original size
        sz = model_kw["img_size"]
        cfg["input_size"] = (3, sz, sz) if isinstance(sz, int) else (3, *sz)
    tf = timm.data.create_transform(**cfg)
    feats = []
    with torch.inference_mode():
        for i in range(0, len(arrs), batch):
            x = torch.stack([tf(Image.fromarray(a)) for a in arrs[i:i + batch]]).to(device)
            feats.append(m(x).float().cpu().numpy())
    return np.concatenate(feats)


_CLIP = {}


def clip_embed(arrs=None, texts=None, model_name="openai/clip-vit-base-patch32", batch=64):
    """CLIP (cached, CPU) L2-normalised embeddings in one shared space: (image_emb (N, 512) | None, text_emb | None).
    image_emb @ text_emb.T is cosine similarity. Needs torch + transformers."""
    from ccckit._optional import require
    torch, tr = require("torch"), require("transformers")
    if model_name not in _CLIP:
        _CLIP[model_name] = (tr.CLIPModel.from_pretrained(model_name).eval(), tr.CLIPProcessor.from_pretrained(model_name))
    m, proc = _CLIP[model_name]
    norm = lambda x: x / np.linalg.norm(x, axis=1, keepdims=True)  # noqa: E731
    I = T = None
    with torch.inference_mode():  # vision/text tower + projection: stable across transformers 4.x and 5.x
        if arrs is not None:
            out = []
            for i in range(0, len(arrs), batch):
                px = proc(images=[Image.fromarray(np.asarray(a, np.uint8)) for a in arrs[i:i + batch]], return_tensors="pt")
                out.append(m.visual_projection(m.vision_model(pixel_values=px["pixel_values"]).pooler_output).float().numpy())
            I = norm(np.concatenate(out))
        if texts is not None:
            tk = proc(text=list(texts), return_tensors="pt", padding=True, truncation=True)
            T = norm(m.text_projection(m.text_model(input_ids=tk["input_ids"], attention_mask=tk["attention_mask"]).pooler_output).float().numpy())
    return I, T


def clip_zero_shot(arrs, labels, template="a photo of {}", model_name="openai/clip-vit-base-patch32"):
    """Label images without training: labels is a list of names or {label: description}. Returns (pred, S (N, L))."""
    names = list(labels)
    prompts = [labels[k] if isinstance(labels, dict) else template.format(k) for k in names]
    I, T = clip_embed(arrs, prompts, model_name)
    S = I @ T.T
    return [names[i] for i in S.argmax(1)], S


def classic_features(arrs, size=32, bins=16, hog=True):
    """Torch-free image features (N, D): downscaled pixels + per-channel colour histograms + HOG.
    arrs: (N, H, W, 3) uint8. Pair with linear_head() or tabular models."""
    from PIL import Image as _I
    feats = []
    for a in arrs:
        im = _I.fromarray(np.asarray(a, np.uint8))
        small = np.asarray(im.resize((size, size)), np.float32).ravel() / 255.0
        hist = np.concatenate([np.histogram(np.asarray(a)[..., c], bins=bins, range=(0, 256))[0] for c in range(3)]).astype(np.float32)
        hist /= max(hist.sum(), 1.0)
        parts = [small, hist]
        if hog:
            from skimage.feature import hog as _hog
            g = np.asarray(im.convert("L").resize((64, 64)), np.float32) / 255.0
            parts.append(_hog(g, pixels_per_cell=(16, 16), cells_per_block=(2, 2)).astype(np.float32))
        feats.append(np.concatenate(parts))
    return np.stack(feats)


def linear_head(Ftr, ytr, Fte, task="clf"):
    from sklearn.linear_model import LogisticRegression, RidgeCV
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    est = LogisticRegression(max_iter=3000, C=0.5) if task == "clf" else RidgeCV(alphas=np.logspace(-2, 4, 13))
    m = make_pipeline(StandardScaler(), est).fit(Ftr, ytr)
    return m.predict(Fte), m


def finetune(arrs, y, test_arrs, model_name="resnet18.a1_in1k", epochs=8, task="clf", lr=3e-4, bs=32, pretrained=True,
             seed=0):
    """Small full fine-tune with flips; use only when frozen features + linear head miss the threshold.
    Deterministic for a given seed (and thread count): the solution contract wants the same output on every run.
    ~3 s per epoch per 200 images of 200×200 on CPU (resnet18); 1.5 GB for 200 images."""
    from ccckit._optional import require
    torch, timm = require("torch"), require("timm")
    nn = torch.nn
    device = "cuda" if torch.cuda.is_available() else "cpu"
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    gen = torch.Generator().manual_seed(seed)
    try:
        torch.use_deterministic_algorithms(True, warn_only=True)
    except Exception:  # noqa: BLE001 - older torch
        pass
    n_out = len(np.unique(y)) if task == "clf" else 1
    m = timm.create_model(model_name, pretrained=pretrained, num_classes=n_out).to(device)
    cfg = timm.data.resolve_data_config({}, model=m)
    norm = lambda a: (torch.tensor(a).permute(0, 3, 1, 2).float() / 255 - torch.tensor(cfg["mean"])[:, None, None]) / torch.tensor(cfg["std"])[:, None, None]
    X, Xt = norm(arrs), norm(test_arrs)
    Y = torch.tensor(y, dtype=torch.long if task == "clf" else torch.float32)
    opt = torch.optim.AdamW(m.parameters(), lr=lr, weight_decay=1e-4)
    lossf = nn.CrossEntropyLoss() if task == "clf" else nn.MSELoss()
    for ep in range(epochs):
        m.train()
        perm = torch.randperm(len(X), generator=gen)
        for i in range(0, len(X), bs):
            idx = perm[i:i + bs]
            xb = X[idx]
            if rng.random() < 0.5:
                xb = xb.flip(-1)
            out = m(xb.to(device))
            loss = lossf(out, Y[idx].to(device)) if task == "clf" else lossf(out.squeeze(-1), Y[idx].to(device))
            opt.zero_grad(); loss.backward(); opt.step()
    m.eval()
    with torch.inference_mode():
        P = torch.cat([m(Xt[i:i + 128].to(device)).cpu() for i in range(0, len(Xt), 128)])
    return P.argmax(1).numpy() if task == "clf" else P.squeeze(-1).numpy()
