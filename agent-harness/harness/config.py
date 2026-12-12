"""Paths and configuration shared by every harness module."""
from __future__ import annotations

import os
import tomllib
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# CCC_RUN_DIR / CCC_LEVELS_DIR let tests (selftest, mock rehearsals) run in isolated dirs.
RUN = Path(os.environ.get("CCC_RUN_DIR", ROOT / "run"))  # runtime state; never read by workers
LEVELS = Path(os.environ.get("CCC_LEVELS_DIR", ROOT / "levels"))
PROMPTS = ROOT / "prompts"
INBOX = ROOT / "inbox"
CAPTURE = RUN / "capture"     # bridge recordings not yet tied to a level
DOWNLOADS = RUN / "downloads"  # browser download directory
EVENTS = RUN / "events.jsonl"
SECRETS = RUN / "secrets.json"  # captured auth headers; bridge-only


@lru_cache(maxsize=1)
def cfg() -> dict:
    with open(ROOT / "contest.toml", "rb") as f:
        return tomllib.load(f)


def expand(p: str) -> Path:
    return Path(os.path.expanduser(p))


def level_dir(n: int) -> Path:
    return LEVELS / f"l{n}"


def ensure_dirs() -> None:
    for d in (RUN, LEVELS, INBOX, CAPTURE, DOWNLOADS):
        d.mkdir(parents=True, exist_ok=True)


def current_level() -> int | None:
    """Highest level number that has a folder, or None."""
    nums = [int(p.name[1:]) for p in LEVELS.glob("l*") if p.name[1:].isdigit()]
    return max(nums) if nums else None
