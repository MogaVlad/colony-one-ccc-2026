"""Optional heavy dependencies (torch, timm, sentence-transformers…) are imported lazily through `require`,
so the rest of ccckit works in a venv without them."""
import importlib
import os

HINT = {
    "torch": "uv pip install --python .venv torch torchvision --index-url https://download.pytorch.org/whl/cpu",
    "timm": "uv pip install --python .venv timm (needs torch)",
    "sentence_transformers": "uv pip install --python .venv sentence-transformers (needs torch)",
    "transformers": "uv pip install --python .venv sentence-transformers (brings transformers; needs torch)",
}
FALLBACK = {
    "torch": "image.classic_features + image.linear_head, or tabular.cv_predict on the features",
    "timm": "image.classic_features + image.linear_head",
    "sentence_transformers": "text.tfidf_clf / text.tfidf_zero_shot / text.tfidf_nearest",
    "transformers": "image.classic_features + image.linear_head (CLIP zero-shot has no torch-free equivalent)",
}

# Threads per model: 5 workers share one machine; LightGBM/OpenMP spin-waits badly when oversubscribed (8 solvers x 16
# threads finished no 0.8 s fit in 60 s). ./ccc run sets OMP_NUM_THREADS = cores / concurrent solvers (harness
# verify._env) and the panes export cores / 4; CCC_NJOBS overrides both.
N_JOBS = int(os.environ.get("CCC_NJOBS") or os.environ.get("OMP_NUM_THREADS") or max(1, (os.cpu_count() or 4) // 4))
_HF_FAMILY = ("torch", "timm", "sentence_transformers", "transformers", "open_clip")
# Cached models only: with huggingface.co unreachable a pretrained load otherwise hangs for minutes before it gives up
# (fx-ml review: > 170 s). Must be in the environment before huggingface_hub is imported; ./ccc run and the panes set it
# too. A model that is not cached fails fast instead (scripts/dl_models.py --fetch downloads it).
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
               "TOKENIZERS_PARALLELISM": "false"}


def require(name: str):
    if name in _HF_FAMILY:
        for k, v in OFFLINE_ENV.items():
            os.environ.setdefault(k, v)
    try:
        mod = importlib.import_module(name)
    except ImportError as exc:
        raise ImportError(f"ccckit: optional package {name!r} is not installed ({exc}). "
                          f"Fallback: {FALLBACK.get(name, 'see ccckit/README.md')}. Install: {HINT.get(name, 'uv pip install --python .venv ' + name)}") from exc
    if name in _HF_FAMILY:
        _torch_threads()
    return mod


_TORCH_SET = []


def _torch_threads() -> None:
    """torch defaults to one thread per core in every process; with 5 workers that oversubscribes the CPU.
    Capped to N_JOBS once per process unless OMP_NUM_THREADS is set."""
    if _TORCH_SET or os.environ.get("OMP_NUM_THREADS"):
        return
    _TORCH_SET.append(1)
    try:
        import torch
        torch.set_num_threads(N_JOBS)
    except Exception:  # noqa: BLE001
        pass


def available() -> dict:
    """Which optional packages import here, e.g. {'torch': False, 'timm': False, ...}."""
    out = {}
    for n in ("torch", "timm", "sentence_transformers", "transformers", "open_clip", "ultralytics", "lightgbm", "xgboost", "catboost",
              "optuna", "polars", "ortools", "networkx", "cv2", "skimage"):
        try:
            importlib.import_module(n)
            out[n] = True
        except Exception:  # noqa: BLE001
            out[n] = False
    return out
