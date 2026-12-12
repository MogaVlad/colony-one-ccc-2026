"""Append-only event bus (run/events.jsonl).

Every component reports what happened by appending one JSON object per line. The orchestrator
blocks on `./ccc wait`, which returns as soon as a new matching event appears; running that in a
background shell is how the orchestrator gets woken up.

Event fields: seq (int, assigned here), ts (ISO UTC), type (str), plus free-form payload.
Types in use (keep this list in sync with docs/ARCHITECTURE.md):
  bridge.attached / bridge.detached / bridge.error / auth.lost / auth.restored
  level.detected {level, source}         new level seen in the browser
  level.files    {level, files:[...]}    level files saved into levels/lN/raw/
  level.ready    {level}                 intake finished; statement + inputs in place
  submit.sent    {level, file}
  submit.result  {level, file, correct, score, message, cooldown_s, cases:[...]}
  level.passed   {level}
  worker.status  {worker, level, state, summary}
  human          {text}
  note           {text}
"""
from __future__ import annotations

import fcntl
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import EVENTS, RUN


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def emit(type_: str, **payload) -> dict:
    """Append an event and return it (with its seq)."""
    RUN.mkdir(parents=True, exist_ok=True)
    with open(EVENTS, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        seq = sum(1 for _ in f) + 1
        ev = {"seq": seq, "ts": _now(), "type": type_, **payload}
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        f.flush()
        fcntl.flock(f, fcntl.LOCK_UN)
    return ev


def read(after: int = 0, types: list[str] | None = None) -> list[dict]:
    if not EVENTS.exists():
        return []
    out = []
    with open(EVENTS, encoding="utf-8") as f:
        for line in f:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("seq", 0) <= after:
                continue
            if types and not any(ev["type"] == t or ev["type"].startswith(t.rstrip("*")) for t in types):
                continue
            out.append(ev)
    return out


def last_seq() -> int:
    if not EVENTS.exists():
        return 0
    with open(EVENTS, encoding="utf-8") as f:
        return sum(1 for _ in f)


def wait(after: int | None = None, types: list[str] | None = None, timeout: float = 600,
         poll: float = 0.5) -> list[dict]:
    """Block until at least one event newer than `after` (default: now) matches `types`."""
    start_seq = last_seq() if after is None else after
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        evs = read(start_seq, types)
        if evs:
            return evs
        time.sleep(poll)
    return []


def cursor_path(name: str) -> Path:
    return RUN / f"cursor-{name}"


def get_cursor(name: str) -> int:
    p = cursor_path(name)
    return int(p.read_text()) if p.exists() else 0


def set_cursor(name: str, seq: int) -> None:
    cursor_path(name).write_text(str(seq))
