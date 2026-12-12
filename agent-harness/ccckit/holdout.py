"""Leak-free local judging for scored levels (w5's tests/eval.py): run a candidate against a HOLDOUT COPY of the level.

    from ccckit import holdout
    shadow = holdout.make(N, {"in/train.csv": train.drop(hold.index)})   # the train file WITHOUT the hidden rows
    text = holdout.run(N, "w3-model", "levels/lN/tests/holdout/in_hold.csv")   # solve.py's stdout on a holdout input

Why: a solve.py loads its training data itself, through `ccckit.paths.level_file(N, "in/…")`, which resolves under
$CCC_LEVELS_DIR. Scoring it on rows that are still in that train file is a leak (rehearsal T9 L5: the leaky eval ranked
the candidates upside down against the platform). `make` builds the shadow level levels/lN/tests/holdout/levels/lN/:
the files you pass are written there (reduced), everything else in levels/lN/ is symlinked (no disk, always current).
`run` executes the candidate with CCC_LEVELS_DIR pointing at the shadow, from an empty temp cwd like ./ccc run does.
The holdout inputs you score should look like the real test file (same columns, target missing); keep their truth in
tests/holdout/ (never inside the shadow's in/). Stdlib + ccckit.paths only."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .paths import level_dir, repo_root


def _num(n) -> int:
    return int(str(n).strip().lower().removeprefix("l"))


def shadow_levels(n) -> Path:
    """The shadow LEVELS dir of level n (the value for CCC_LEVELS_DIR)."""
    return level_dir(n) / "tests" / "holdout" / "levels"


def _mirror(src: Path, dst: Path, replaced: set[str], prefix: str) -> None:
    """Symlink src's entries into dst; descend into directories that hold a replaced file."""
    dst.mkdir(parents=True, exist_ok=True)
    for p in sorted(src.iterdir()):
        rel_path = f"{prefix}{p.name}"
        link = dst / p.name
        if rel_path in replaced:
            continue
        if p.is_dir() and any(r.startswith(rel_path + "/") for r in replaced):
            _mirror(p, link, replaced, rel_path + "/")
        elif not link.exists() and not link.is_symlink():
            link.symlink_to(p.resolve(), target_is_directory=p.is_dir())


def make(n, files: dict, clean: bool = True) -> Path:
    """Build the shadow level: `files` maps level-relative paths ("in/train.csv") to their reduced content (a pandas
    DataFrame, str or bytes); every other file of levels/lN/ is symlinked (tests/ itself is left out). Returns the
    shadow LEVELS dir. clean=True rebuilds it from scratch."""
    real = level_dir(n).resolve()
    shadow = shadow_levels(n) / f"l{_num(n)}"
    if clean and shadow.exists():
        shutil.rmtree(shadow)
    replaced = {str(k).strip("/") for k in files}
    shadow.mkdir(parents=True, exist_ok=True)
    for p in sorted(real.iterdir()):
        if p.name == "tests" or p.name.startswith("."):
            continue
        link = shadow / p.name
        if p.name in replaced:
            continue
        if p.is_dir() and any(r.startswith(p.name + "/") for r in replaced):
            _mirror(p, link, replaced, p.name + "/")
        elif not link.exists() and not link.is_symlink():
            link.symlink_to(p, target_is_directory=p.is_dir())
    for rel_path in replaced:
        content = files[rel_path] if rel_path in files else files["/" + rel_path]
        dst = shadow / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        if hasattr(content, "to_csv"):
            content.to_csv(dst, index=False)
        elif isinstance(content, bytes):
            dst.write_bytes(content)
        else:
            dst.write_text(str(content))
    return shadow_levels(n)


def run(n, cand, input_path, timeout: float = 600, env: dict | None = None) -> str:
    """Run levels/lN/cand/<cand>/solve.py (or the solve.py path given as `cand`) on one input with the levels dir
    swapped for the shadow (make() first). Returns stdout; raises RuntimeError (stderr tail) on failure or timeout."""
    solve = Path(cand) if str(cand).endswith(".py") else level_dir(n) / "cand" / str(cand) / "solve.py"
    if not solve.exists():
        raise FileNotFoundError(f"{solve} does not exist")
    shadow = shadow_levels(n)
    if not (shadow / f"l{_num(n)}").is_dir():
        raise RuntimeError(f"no shadow level yet: holdout.make({n}, {{...}}) first ({shadow})")
    e = {**os.environ, "CCC_LEVELS_DIR": str(shadow.resolve()), "CCC_LEVEL": str(_num(n)),
         "PYTHONPATH": str(repo_root()) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
         **(env or {})}
    cwd = tempfile.mkdtemp(prefix="ccc-holdout-")
    try:
        r = subprocess.run([sys.executable, str(solve.resolve()), str(Path(input_path).resolve())], cwd=cwd,
                           capture_output=True, text=True, env=e, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{solve.name} timed out after {timeout:.0f} s on {Path(input_path).name}") from exc
    finally:
        shutil.rmtree(cwd, ignore_errors=True)
    if r.returncode != 0:
        raise RuntimeError(f"{solve.name} rc={r.returncode} on {Path(input_path).name}: {r.stderr.strip()[-800:]}")
    return r.stdout
