"""`policy`: the effective submit policy = contest.toml [policy] overridden at runtime by run/policy.json (no git edit).

    ./ccc policy                     print the effective policy (and where each value comes from)
    ./ccc policy penalty <seconds>   wrong-upload penalty: 0 = free (submit the first valid candidate at once);
                                     > 0 = autopilot waits for corroboration on non-OPTIMIZE levels (policy.changed)
    ./ccc policy set upload_every_s <s>   OPTIMIZE upload queue cadence (default 30; 0 = every improvement at once)
    ./ccc policy set probe_every_s <s>    ML-scored OPTIMIZE: at most one probe upload per file every <s> (default 120;
                                          0 = probes off); a probe = never-uploaded valid bytes, the website judges
"""
from __future__ import annotations

from .. import events
from ..config import RUN, cfg
from .common import now_iso, read_json, rel, write_json

OVERRIDE = RUN / "policy.json"
DEFAULTS = {"submit": "auto", "metric_margin": 0.05, "wrong_penalty_s": 0,
            # organizers 2026-10-23: submitting too often temporarily blocks the account from submitting
            "min_resubmit_s": 30, "max_submits_per_min": 20,
            # OPTIMIZE upload queue (autopilot): at most one batch per level every N s; the platform keeps each file's
            # best upload (human, 2026-10-23), so a batch carries the best valid output per file known at send time
            "upload_every_s": 30,
            # probe uploads (files without a check.py SCORE=, e.g. hidden-label ML levels): per file at most one upload
            # of never-uploaded bytes every N s, riding the upload queue; 0 = off
            "probe_every_s": 120}


def effective() -> dict:
    over = read_json(OVERRIDE, {}) or {}
    return {**DEFAULTS, **(cfg().get("policy") or {}), **{k: v for k, v in over.items() if k in DEFAULTS}}


def penalty_s() -> float:
    try:
        return max(0.0, float(effective().get("wrong_penalty_s") or 0))
    except (TypeError, ValueError):
        return 0.0


def upload_every_s() -> float:
    try:
        return max(0.0, float(effective().get("upload_every_s") or 0))
    except (TypeError, ValueError):
        return float(DEFAULTS["upload_every_s"])


def probe_every_s() -> float:
    try:
        return max(0.0, float(effective().get("probe_every_s") or 0))
    except (TypeError, ValueError):
        return float(DEFAULTS["probe_every_s"])


def set_penalty(seconds: float, by: str = "cli") -> dict:
    over = read_json(OVERRIDE, {}) or {}
    old = penalty_s()
    over.update(wrong_penalty_s=float(seconds), set_at=now_iso(), set_by=by)
    write_json(OVERRIDE, over)
    events.emit("policy.changed", key="wrong_penalty_s", old=old, new=float(seconds), by=by)
    return effective()


def cmd_policy(args: list[str]) -> int:
    if args[:1] == ["penalty"] and len(args) == 2:
        eff = set_penalty(float(args[1]))
        print(f"wrong_penalty_s = {eff['wrong_penalty_s']:g} s (run/policy.json; policy.changed emitted)")
        return 0
    if args[:1] == ["improve"] and len(args) == 2 and args[1] in ("final", "all"):
        # the card's "ranked by score → ./ccc policy improve all"; autopilot reads improve_after_pass from run/policy.json
        over = read_json(OVERRIDE, {}) or {}
        over["improve_after_pass"] = args[1]
        write_json(OVERRIDE, over)
        events.emit("policy.changed", key="improve_after_pass", value=args[1], by="cli")
        print(f"improve_after_pass = {args[1]} (run/policy.json; policy.changed emitted)")
        return 0
    if args[:1] == ["set"] and len(args) == 3 and args[1] in ("min_resubmit_s", "max_submits_per_min",
                                                                    "upload_every_s", "probe_every_s"):
        over = read_json(OVERRIDE, {}) or {}
        over[args[1]] = float(args[2])
        write_json(OVERRIDE, over)
        events.emit("policy.changed", key=args[1], value=float(args[2]), by="cli")
        print(f"{args[1]} = {float(args[2]):g} (run/policy.json; policy.changed emitted)")
        return 0
    if args:
        print("usage: ./ccc policy | ./ccc policy penalty <seconds> | ./ccc policy improve final|all"
              " | ./ccc policy set min_resubmit_s|max_submits_per_min|upload_every_s|probe_every_s <n>")
        return 2
    over = read_json(OVERRIDE, {}) or {}
    toml = cfg().get("policy") or {}
    for k, v in effective().items():
        src = rel(OVERRIDE) if k in over else ("contest.toml [policy]" if k in toml else "default")
        print(f"  {k:16s} {v!s:10s} ({src})")
    return 0
