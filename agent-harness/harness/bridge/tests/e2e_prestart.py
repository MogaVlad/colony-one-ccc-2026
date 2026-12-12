"""`bridge doctor --web` before T0 against the mock's scheduled start: no game frame + contest not
RUNNING → game capabilities WAIT, exit 0, no capability.fail; after the start → real probes, all OK.

  .venv/bin/python -m harness.bridge.tests.e2e_prestart [--cdp 9326] [--ports 8740] [--keep]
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
    ap.add_argument("--cdp", type=int, default=9326)
    ap.add_argument("--ports", type=int, default=8740)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp != 9301 and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-pre-"))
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
        r = ccc("mock", "serve", "--daemon", "--start-in", "60", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve --start-in 60", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        time.sleep(2)
        r = ccc("browser", "login", "--auto", env=env)
        check("login (countdown page, no game frame yet)", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        n0 = len(events(env))
        r = ccc("bridge", "doctor", "--web", env=env)
        print(r.stdout)
        fails = [x for x in events(env)[n0:] if x["type"] == "capability.fail"]
        check("before the start: 9 game capabilities WAIT (contest not started)",
              r.stdout.count("WAIT (contest not started") == 9, f"{r.stdout.count('WAIT')} WAIT")
        check("before the start: enter + auth probed and OK", "enter        OK" in r.stdout and "auth         OK" in r.stdout)
        check("before the start: exit 0", r.returncode == 0, f"rc={r.returncode}")
        check("before the start: no capability.fail events", not fails, str([f["capability"] for f in fails]))
        r = ccc("bridge", "doctor", "--web", "--cap", "download", env=env)
        check("--cap download before the start → WAIT, exit 0", r.returncode == 0 and "WAIT" in r.stdout)
        r = ccc("contest", "arm", "--now", env=env, timeout=300)
        check("contest arm after the scheduled start", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        n0 = len(events(env))
        r = ccc("bridge", "doctor", "--web", env=env)
        print(r.stdout)
        check("after the start: real probes, all OK, no WAIT", r.returncode == 0 and "WAIT" not in r.stdout
              and r.stdout.count("engine2026") >= 9)
        check("after the start: no capability.fail", not [x for x in events(env)[n0:] if x["type"] == "capability.fail"])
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
