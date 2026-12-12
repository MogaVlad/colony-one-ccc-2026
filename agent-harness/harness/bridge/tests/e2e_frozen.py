"""`contest arm` when the contest is already in its scoreboard freeze (status STATS_FROZEN, the real platform's last
phase, labelled "Running"): a bridge/arm restart in the last hour must still enter the game.

  .venv/bin/python -m harness.bridge.tests.e2e_frozen [--cdp 9327] [--ports 8750] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path

from .e2e_mock import ROOT, RESULTS, ccc, check, events


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9327)
    ap.add_argument("--ports", type=int, default=8750)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp != 9301 and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-frozen-"))
    run = tmp / "run"
    run.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0")
    slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
    print(f"temp dir {tmp}")
    try:
        # started 2 h ago, 150 min long (ends in 30 min), last 60 min frozen → STATS_FROZEN now
        r = ccc("mock", "serve", "--daemon", "--start-in", "-7200", "--duration", "150", "--portal-port", pp,
                "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve (contest started 2 h ago)", r.returncode == 0, r.stderr[-200:])
        r = ccc("mock", "schedule", "--frozen-min", "60", env=env)
        check("mock schedule --frozen-min 60", r.returncode == 0, (r.stdout + r.stderr)[-200:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        time.sleep(2)
        r = ccc("browser", "login", "--auto", env=env)
        check("login", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        r = ccc("contest", "status", env=env)
        check("the platform record says STATS_FROZEN", "STATS_FROZEN" in r.stdout, r.stdout.strip()[-200:])
        n0 = len(events(env))
        r = ccc("contest", "arm", "--now", env=env, timeout=300)
        evs = events(env)[n0:]
        check("contest arm during the freeze: rc 0", r.returncode == 0,
              r.stdout.strip().splitlines()[-1] if r.stdout else r.stderr[-200:])
        check("contest.running emitted (STATS_FROZEN counts as running)", any(e["type"] == "contest.running" for e in evs),
              str(sorted({e["type"] for e in evs}))[:200])
        check("the game was entered: level 1 detected / game.info",
              any(e["type"] in ("level.detected", "game.info") for e in evs), str(sorted({e["type"] for e in evs}))[:200])
    finally:
        if not a.keep:
            ccc("browser", "stop", env=env)
            ccc("mock", "stop", env=env)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if not a.keep and n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
