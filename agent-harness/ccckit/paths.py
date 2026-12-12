"""Level paths that work from anywhere: cand/<you>/, final/, a next level's base.py, a temp copy with a temp cwd.

    from ccckit.paths import level_dir, level_file
    train = level_file(2, "in/in_level-2_train.csv")   # an earlier level's data (honours CCC_LEVELS_DIR)
    here = Path(__file__).parent / "vocab.json"        # your own files: next to solve.py

Never write '../' paths or paths relative to the working directory: `./ccc run` and `./ccc gate` execute a temp copy
of your cand dir with an empty temp cwd, `./ccc final` runs final/solve.py, and the next level starts from base.py.
Stdlib only, so importing it costs nothing.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

_MARKERS = ("ccc", "contest.toml")  # the repo root holds the ./ccc entry point and contest.toml


def _is_root(d: Path) -> bool:
    return all((d / m).is_file() for m in _MARKERS)


def repo_root() -> Path:
    """The repo root: found upwards from this package (always inside the repo), then from the cwd."""
    for start in (Path(__file__).resolve().parent, Path.cwd().resolve()):
        for d in (start, *start.parents):
            if _is_root(d):
                return d
    raise FileNotFoundError("repo root not found (no ./ccc + contest.toml above ccckit/ or the cwd)")


def levels_dir() -> Path:
    """levels/ under the repo root, or $CCC_LEVELS_DIR (relative values are taken from the repo root)."""
    env = os.environ.get("CCC_LEVELS_DIR")
    if env:
        p = Path(env).expanduser()
        return p if p.is_absolute() else repo_root() / p
    return repo_root() / "levels"


def current_level() -> int:
    """The level being solved: $CCC_LEVEL (set by ./ccc run/gate/final), else the levels/lN that holds the script."""
    env = os.environ.get("CCC_LEVEL", "").strip()
    if env.isdigit():
        return int(env)
    script = Path(sys.argv[0] or ".").resolve()
    for d in (script, *script.parents):
        if re.fullmatch(r"l\d+", d.name) and (d.parent.name == "levels" or d.parent == levels_dir().resolve()):
            return int(d.name[1:])
    raise RuntimeError("current level unknown: pass N explicitly (level_dir(3)) or run through ./ccc")


def level_dir(n: int | str | None = None) -> Path:
    """levels/lN (N may be 3, "3" or "l3"); None = the current level."""
    if n is None:
        return levels_dir() / f"l{current_level()}"
    s = str(n).strip().lower().removeprefix("l")
    if not s.isdigit():
        raise ValueError(f"bad level {n!r}")
    return levels_dir() / f"l{int(s)}"


def level_file(n: int | str | None, relpath: str | Path, must_exist: bool = True) -> Path:
    """levels/lN/<relpath>, e.g. level_file(2, "in/in_level-2_a.txt"). Raises FileNotFoundError when missing."""
    rp = Path(relpath)
    if rp.is_absolute() or ".." in rp.parts:
        raise ValueError(f"relpath must stay inside the level dir: {relpath!r}")
    p = level_dir(n) / rp
    if must_exist and not p.exists():
        raise FileNotFoundError(f"{p} does not exist (level_file({n!r}, {str(relpath)!r}))")
    return p


__all__ = ["repo_root", "levels_dir", "current_level", "level_dir", "level_file"]
