"""`./ccc` entry point. Each subsystem registers its own subcommands.

Subsystem modules expose `register(sub)` where `sub` is the argparse subparsers object, and set
`func` defaults on their parsers. Owners:
  harness/cli.py           core: wait, emit, events, clock, paths   (orchestrator-owned)
  harness/bridge/cli.py    browser, bridge, web ...                 (bridge worker)
  harness/intake/cli.py    intake, profile, scan                    (intake worker)
  harness/orch/cli.py      up, down, dispatch, status, run, verify, gate, pack, final, selftest (orch worker)
  mock/cli.py              mock                                     (mock worker)
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys
from datetime import datetime, timezone

from . import events
from .config import cfg, ensure_dirs

SUBSYSTEMS = ["harness.bridge.cli", "harness.intake.cli", "harness.orch.cli", "mock.cli", "harness.launch"]


def _cmd_wait(a):
    after = events.get_cursor(a.cursor) if a.cursor else a.after
    evs = events.wait(after=after, types=a.type or None, timeout=a.timeout)
    for ev in evs:
        print(json.dumps(ev, ensure_ascii=False))
    if a.cursor and evs:
        events.set_cursor(a.cursor, evs[-1]["seq"])
    if not evs:
        print(f"(no matching event within {a.timeout:.0f}s)")
    return 0


HUMAN_SPEAKERS = ("", "launcher")  # CCC_AGENT values that may emit human* events ("" = a human's own shell)
HUMAN_ASK = "human.ask"            # the orchestrator asking the human (its HUMAN: lines): anyone may emit it


def _cmd_emit(a):
    payload = json.loads(a.json) if a.json else {}
    agent = os.environ.get("CCC_AGENT", "")
    human = a.type.startswith("human")  # `./ccc wait --type human` prefix-matches every human* type
    if human and a.type != HUMAN_ASK and agent not in HUMAN_SPEAKERS:
        print(f"refused: {a.type} events come only from the human or the launcher (this shell has CCC_AGENT={agent}). "
              f"To ask the human: ./ccc emit {HUMAN_ASK} '{{\"text\": \"…\"}}'", file=sys.stderr)
        return 2
    by = agent or "tty"  # who emitted it: the orchestrator trusts `human` only with by = tty / launcher
    if human:
        payload["by"] = by
    else:
        payload.setdefault("by", by)
    ev = events.emit(a.type, **payload)
    print(json.dumps(ev, ensure_ascii=False))
    if a.type == HUMAN_ASK:
        _notify_human(str(payload.get("text") or "")[:300])
    return 0


def _notify_human(text: str) -> None:
    """human.ask: a herdr notification + run/HUMAN-ALERT.txt, so the human sees it without a launcher being awake."""
    try:
        from .orch.team import alert_human
        alert_human("CCC: the team needs you", text or "see ./ccc events --type human.ask")
    except Exception as exc:  # noqa: BLE001 — the event is already written; the alert is best effort
        print(f"WARN: human alert not shown: {exc!r}", file=sys.stderr)


def _cmd_events(a):
    for ev in events.read(after=a.after, types=a.type or None)[-a.tail:]:
        print(json.dumps(ev, ensure_ascii=False))
    return 0


def _cmd_clock(a):
    c = cfg()["contest"]
    start = datetime.fromisoformat(c["start_utc"].replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    el = (now - start).total_seconds()
    total = c["duration_min"] * 60
    if el < 0:
        print(f"contest starts in {int(-el // 3600)}h{int(-el % 3600 // 60):02d}m")
    else:
        rem = max(0, total - el)
        print(f"elapsed {int(el // 60)}:{int(el % 60):02d}  remaining {int(rem // 60)}:{int(rem % 60):02d}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ccc", description="CCC 2026 contest harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    w = sub.add_parser("wait", help="block until a new event arrives (run in background to get woken)")
    w.add_argument("--type", action="append", help="event type or prefix* (repeatable)")
    w.add_argument("--after", type=int, default=None, help="only events with seq > AFTER (default: now)")
    w.add_argument("--cursor", help="named cursor: resume after the last event this cursor returned")
    w.add_argument("--timeout", type=float, default=600)
    w.set_defaults(func=_cmd_wait)

    e = sub.add_parser("emit", help="append an event")
    e.add_argument("type")
    e.add_argument("json", nargs="?", help='payload, e.g. \'{"text":"hi"}\'')
    e.set_defaults(func=_cmd_emit)

    ev = sub.add_parser("events", help="print recent events")
    ev.add_argument("--after", type=int, default=0)
    ev.add_argument("--type", action="append")
    ev.add_argument("--tail", type=int, default=30)
    ev.set_defaults(func=_cmd_events)

    c = sub.add_parser("clock", help="contest elapsed / remaining")
    c.set_defaults(func=_cmd_clock)

    # One broken subsystem must never take down the others (e.g. `./ccc wait` mid-contest).
    for mod in SUBSYSTEMS:
        try:
            importlib.import_module(mod).register(sub)
        except ModuleNotFoundError as exc:
            if exc.name and (exc.name == mod or mod.startswith(exc.name)):
                continue  # subsystem not built yet
            print(f"ccc: WARNING: subsystem {mod} failed to load: {exc!r}", file=sys.stderr)
        except Exception as exc:
            print(f"ccc: WARNING: subsystem {mod} failed to load: {exc!r}", file=sys.stderr)
    return p


def main(argv: list[str] | None = None) -> int:
    ensure_dirs()
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
