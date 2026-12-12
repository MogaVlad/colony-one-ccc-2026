"""Shared helpers for the orchestration commands: level.json, roster, paths, clocks."""
from __future__ import annotations

import fcntl
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..config import LEVELS, PROMPTS, ROOT, RUN, cfg, current_level, level_dir

PY = sys.executable  # .venv python (./ccc runs through it)

LEVEL_DEFAULTS = {
    "mode": "UNKNOWN", "fast": False, "examples": [], "inputs": [], "upload": {},
    "threshold": None, "metric": None, "line_ending": "\n", "float_tol": None,
    "unordered_lines": False, "timeout_s": 120, "batch": False,
    "accepted_cand": None, "accepted_at": None, "answers": "unique",
}
MODES = ("EXACT", "THRESHOLD", "OPTIMIZE", "INTERACTIVE", "UNKNOWN")


class OrchError(RuntimeError):
    """User-facing error: printed without a traceback."""


# ---------------------------------------------------------------- time

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")


def hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def parse_ts(s) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@contextmanager
def level_lock(n: int, what: str):
    """Serialize verify / pack of one level across processes (the orchestrator and autopilot may both run them)."""
    d = level_dir(n)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f".{what}.lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def epoch_since_seq() -> int:
    """Last event seq before the current contest epoch (the bridge's run/bridge-state.json); 0 when unknown.
    Level events at or below it belong to an earlier contest or rehearsal in the same run/."""
    return int(((read_json(RUN / "bridge-state.json", {}) or {}).get("epoch") or {}).get("since_seq") or 0)


def fmt_dur(secs: float | None) -> str:
    if secs is None:
        return "-"
    secs = int(max(0, secs))
    return f"{secs // 60}:{secs % 60:02d}" if secs < 3600 else f"{secs // 3600}h{secs % 3600 // 60:02d}"


def level_elapsed(lv: dict) -> float | None:
    t = parse_ts(lv.get("detected_at") or lv.get("ready_at"))
    return (now_utc() - t).total_seconds() if t else None


def clock_tag(n: int, lv: dict | None = None) -> str:
    """`[L3 06:42]` = level number + time since the level was detected."""
    lv = lv if lv is not None else load_level(n)
    el = level_elapsed(lv)
    return f"[L{n} {fmt_dur(el) if el is not None else '--:--'}]"


# ---------------------------------------------------------------- paths

def rel(p: Path | str) -> str:
    """Path relative to the repo root when inside it, else absolute (temp level dirs in selftest)."""
    p = Path(p).resolve()
    try:
        return str(p.relative_to(ROOT.resolve()))
    except ValueError:
        return str(p)


def state_file() -> Path:
    """STATE.md: repo root normally; next to the levels dir when CCC_LEVELS_DIR points elsewhere."""
    if os.environ.get("CCC_STATE_FILE"):
        return Path(os.environ["CCC_STATE_FILE"])
    if LEVELS.resolve() != (ROOT / "levels").resolve():
        return LEVELS.parent / "STATE.md"
    return ROOT / "STATE.md"


def levels_in_repo() -> bool:
    try:
        LEVELS.resolve().relative_to(ROOT.resolve())
        return True
    except ValueError:
        return False


def resolve_level(n: int | None) -> int:
    if n is not None:
        return int(n)
    cur = current_level()
    if cur is None:
        raise OrchError("no level folder yet (levels/lN); pass N explicitly")
    return cur


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    write_atomic(Path(path), json.dumps(data, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- level.json

def load_level(n: int) -> dict:
    data = read_json(level_dir(n) / "level.json", {}) or {}
    out = {**LEVEL_DEFAULTS, "level": n}
    out.update(data)
    return out


def save_level(n: int, lv: dict) -> None:
    write_json(level_dir(n) / "level.json", lv)


def update_level(n: int, **fields) -> dict:
    """Read-modify-write only the given keys (keeps whatever intake wrote)."""
    p = level_dir(n) / "level.json"
    data = read_json(p, {}) or {"level": n}
    data.update(fields)
    write_json(p, data)
    return load_level(n)


def level_mode(lv: dict) -> str:
    m = str(lv.get("mode") or "UNKNOWN").upper()
    if m == "UNKNOWN" and lv.get("mode_hint"):
        m = str(lv["mode_hint"]).upper()
    return m if m in MODES else "UNKNOWN"


def is_fast(lv: dict) -> bool:
    v = lv.get("fast")
    return v is True or str(v).lower() in ("yes", "true", "1")


# ---------------------------------------------------------------- roster

def roster() -> list[tuple[str, str, str]]:
    """(name, model, effort) per worker; an optional 4th roster field is its launcher (roster_launcher)."""
    return [tuple(r[:3]) for r in cfg()["workers"]["roster"]]


def roster_launcher(name: str) -> str | None:
    """The 4th roster field (e.g. "claude" | "codex"), None when absent."""
    r = next((r for r in cfg()["workers"]["roster"] if r[0] == name), None)
    return r[3] if r and len(r) > 3 and r[3] else None


def worker_names() -> list[str]:
    return [r[0] for r in roster()]


PILOT = "pilot"


def members(pilot: bool = True) -> list[tuple[str, str, str]]:
    """Everyone `up` launches: the worker roster plus the pilot (contest.toml [pilot]) as the 6th pane."""
    pc = cfg().get("pilot")
    extra = [(PILOT, pc.get("model", "sonnet"), pc.get("effort", "high"))] if pilot and pc else []
    return roster() + extra


def author_of(cand: str) -> str:
    """Candidate dir -> worker that owns it (`w3-model.lgbm` -> `w3-model`)."""
    for w in sorted(worker_names(), key=len, reverse=True):
        if cand == w or cand.startswith(w + ".") or cand.startswith(w + "-") or cand.startswith(w + "_"):
            return w
    return cand


def parse_only(s: str | None) -> list[str] | None:
    """`--only w2,w5-judge` -> full roster names (prefix match on `wK`)."""
    if not s:
        return None
    names = [m[0] for m in members()]
    out = []
    for tok in [t.strip() for t in s.split(",") if t.strip()]:
        hit = [w for w in names if w == tok] or [w for w in names if w.startswith(tok + "-") or w.startswith(tok)]
        if not hit:
            raise OrchError(f"unknown worker {tok!r}; roster: {', '.join(names)}")
        out.append(hit[0])
    return out


def worker(tok: str) -> str:
    return parse_only(tok)[0]


def prompt_path(*parts: str) -> Path:
    return PROMPTS.joinpath(*parts)


__all__ = [n for n in dir() if not n.startswith("_")] + ["LEVELS", "ROOT", "RUN", "PROMPTS", "cfg", "level_dir"]
