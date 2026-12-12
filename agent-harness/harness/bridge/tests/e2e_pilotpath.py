"""Pilot path end to end: mock variant v2 breaks engine2026, contest.toml [bridge] disable_adapters =
["generic"] removes the heuristic layer → download fails on every layer (capability.fail, tried =
engine2026 only); a pilot-written live_pilot.py (also listed in disable_adapters: must be ignored for
live_*) is hot-loaded after `bridge reload` and delivers the files; a bridge restart keeps generic off.

  .venv/bin/python -m harness.bridge.tests.e2e_pilotpath [--cdp 9327] [--ports 8730] [--keep]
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

from .e2e_mock import ROOT, RESULTS, ccc, check, events, wait_event

LIVE = '''
import re, time
from harness.bridge import actions as Act
from harness.bridge.adapters.base import Adapter

class Live(Adapter):
    name = "live_pilot"
    async def download(self, ctx, n):
        await ctx.refresh()
        ctx.page, ctx.game = await Act.prepare_ui(ctx.page, ctx.game, ctx.log)
        btn = ctx.game.get_by_role("button", name=re.compile(rf"zip for stage {n}\\b", re.I))
        t0 = time.time()
        await btn.first.click(timeout=5000)
        ctx.log("live_pilot clicked the stage ZIP button")
        return await Act.collect_browser_downloads(t0, ctx.log, timeout=30)
ADAPTER = Live()
'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9327)
    ap.add_argument("--ports", type=int, default=8730)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp != 9301 and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-pilot-"))
    run, live, levels = tmp / "run", tmp / "live", tmp / "levels"
    run.mkdir()
    live.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    toml = (ROOT / "contest.toml").read_text()
    toml = toml.replace("disable_adapters = []", 'disable_adapters = ["generic", "live_pilot"]')
    assert 'disable_adapters = ["generic", "live_pilot"]' in toml
    (tmp / "contest.toml").write_text(toml)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0", CCC_BRIDGE_LIVE_DIR=str(live),
               CCC_CONTEST_TOML=str(tmp / "contest.toml"))
    slug = tomllib.loads(toml)["contest"]["slug"]
    print(f"temp dir {tmp}")
    try:
        r = ccc("mock", "serve", "--daemon", "--variant", "v2", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve --variant v2", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        r = ccc("bridge", "adapters", env=env)
        check("bridge adapters: generic OFF (contest.toml)", "OFF" in r.stdout and "disable_adapters" in r.stdout, r.stdout.strip()[-120:])
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout)
        e = wait_event(env, lambda e: e["type"] == "capability.fail" and e["capability"] == "download", 90)
        check("auto-download on v2 with generic disabled → capability.fail(download)", e is not None)
        check("… tried only engine2026", e is not None and [t["adapter"] for t in e["tried"]] == ["engine2026"],
              str(e and e["tried"]))
        check("no level 1 ZIP yet", not (levels / "l1/raw/level-1.zip").exists())

        # supervised restart keeps the setting
        ccc("bridge", "stop", env=env)
        r = ccc("bridge", "run", env=env)
        r2 = ccc("bridge", "adapters", env=env)
        check("after a bridge restart generic is still OFF", "attached" in r.stdout and "OFF" in r2.stdout)

        # the pilot writes a live adapter and reloads
        (live / "live_pilot.py").write_text(LIVE)
        r = ccc("bridge", "reload", env=env)
        check("bridge reload: live_pilot loaded and active despite disable_adapters", "live_pilot" in r.stdout
              and "OFF  live_pilot" not in r.stdout, r.stdout.strip()[:200])
        r = ccc("web", "download", 1, "--no-intake", env=env)
        print(r.stdout)
        check("web download 1 → done by live_pilot", r.returncode == 0 and (levels / "l1/raw/level-1.zip").exists()
              and "live_pilot clicked" in r.stdout, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        if not a.keep:
            ccc("bridge", "stop", env=env)
            ccc("browser", "stop", env=env)
            ccc("mock", "stop", env=env)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if not a.keep and n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
