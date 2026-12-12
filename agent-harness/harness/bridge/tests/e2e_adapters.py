"""Adapter layer test against the dev page (docs/ADAPTIVE.md): chain + fallback, capability.fail,
hot reload of live_*.py (incl. a broken one), generic layer alone, action hold, doctor --web,
engine-diff, bridge reload.

  .venv/bin/python -m harness.bridge.tests.e2e_adapters [--cdp 9323] [--ports 8785] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .e2e_mock import ROOT, RESULTS, ccc, check, events, wait_event

LIVE_FAIL = '''
from harness.bridge.adapters.base import Adapter
class Live(Adapter):
    name = "live_test"
    async def download(self, ctx, n):
        raise RuntimeError("live adapter deliberately broken")
ADAPTER = Live()
'''
LIVE_OK = '''
from harness.bridge.adapters.base import Adapter
class Live(Adapter):
    name = "live_test"
    async def download(self, ctx, n):
        ctx.log("live adapter v2 at work")
        return [ctx.store(n, "live-note.txt", b"written by live adapter v2")]
ADAPTER = Live()
'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9323)
    ap.add_argument("--ports", type=int, default=8785)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-ad-"))
    run, live = tmp / "run", tmp / "live"
    run.mkdir()
    live.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "dev", "password": "devpass123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0", CCC_BRIDGE_LIVE_DIR=str(live))
    dev = subprocess.Popen([sys.executable, "-m", "harness.bridge.devpage.server", "--portal", str(pp), "--game", str(gp),
                            "--files", str(fp)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"temp dir {tmp}")
    try:
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url", f"http://127.0.0.1:{pp}/", env=env)
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout, r.stdout.strip())
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 1 and any(f.endswith(".zip") for f in e["files"]), 60)
        check("level 1 auto-downloaded via adapters", e is not None)
        r = ccc("bridge", "adapters", env=env)
        check("bridge adapters lists engine2026 + generic", "engine2026" in r.stdout and "generic" in r.stdout)

        r = ccc("bridge", "doctor", "--web", env=env)
        print(r.stdout)
        check("doctor --web: all capabilities OK", r.returncode == 0, r.stdout.strip().splitlines()[-1][:120] if r.stdout else r.stderr[-200:])
        n0 = len(events(env))
        r = ccc("web", "sandbox", 1, env=env)
        e = wait_event(env, lambda e: e["type"] == "capability.fail" and e["seq"] > n0, 5)
        check("all layers fail → capability.fail (sandbox on a level without one)",
              r.returncode != 0 and e is not None and e["capability"] == "sandbox" and len(e["tried"]) == 2,
              str(e and [t["adapter"] for t in e["tried"]]))

        # live adapter: broken first (falls through to engine2026), then fixed (hot reload, no restart)
        (live / "live_test.py").write_text(LIVE_FAIL)
        r = ccc("web", "download", 1, "--no-intake", env=env)
        check("broken live adapter → falls back to engine2026", r.returncode == 0 and "live adapter deliberately broken" in r.stdout
              and "done by engine2026" in r.stdout, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        time.sleep(1.1)
        (live / "live_test.py").write_text(LIVE_OK)
        r = ccc("web", "download", 1, "--no-intake", env=env)
        check("hot-reloaded live adapter wins", "live adapter v2 at work" in r.stdout and (tmp / "levels/l1/raw/live-note.txt").exists())
        (live / "live_bad.py").write_text("def broken(:\n")
        r = ccc("bridge", "adapters", env=env)
        check("syntax error in a live adapter is reported, not fatal", "live_bad.py" in r.stdout and "FAIL" in r.stdout
              and "engine2026" in r.stdout)
        r = ccc("bridge", "reload", env=env)
        time.sleep(1)
        log = (run / "bridge.log").read_text()
        check("bridge reload → daemon re-imports adapters (SIGHUP)", "reload requested" in r.stdout and "adapter live_test.py: ok" in log)
        (live / "live_bad.py").unlink()
        (live / "live_test.py").unlink()

        # generic layer alone
        genv = dict(env, CCC_BRIDGE_ADAPTERS="generic")
        (tmp / "levels/l1/raw/level-1.zip").unlink()
        r = ccc("web", "download", 1, "--no-intake", env=genv)
        check("generic layer alone: download via a download-like button + browser download",
              r.returncode == 0 and (tmp / "levels/l1/raw/level-1.zip").exists(), r.stdout.strip().splitlines()[-1] if r.stdout else "")
        out = tmp / "out"
        out.mkdir()
        (out / "out_level-1_1-a.txt").write_text("ok 1 1-a\n")
        r = ccc("web", "submit", 1, out / "out_level-1_1-a.txt", env=genv)
        print(r.stdout)
        check("generic layer alone: submit + verdict from any verdict-like JSON", r.returncode == 0 and "via generic" in r.stdout
              and "1/1 correct" in r.stdout)
        r = ccc("bridge", "doctor", "--web", "--no-emit", env=genv)
        print(r.stdout)
        check("generic layer alone: doctor --web runs", "game_frame" in r.stdout and "OK" in r.stdout)

        # pilot hold: actions refused, recording continues
        ccc("bridge", "hold", "--minutes", "1", env=env)
        t = time.time()
        r = ccc("web", "click", "Download Level 1", "--lock-wait", "2", env=env)
        check("hold → bridge actions refused", r.returncode != 0 and "held by pilot" in r.stdout, f"{time.time() - t:.1f}s")
        hb = json.loads((run / "bridge.json").read_text())
        check("recording continues during hold", time.time() - hb["updated_epoch"] < 5 and hb["attached"])
        r = ccc("web", "text", env=env)
        check("read-only commands work during hold", r.returncode == 0 and "Level" in r.stdout)
        ccc("bridge", "release", env=env)
        r = ccc("web", "click", "css=#lvl", env=env)
        check("after release: actions work", r.returncode == 0, r.stdout.strip())

        r = ccc("bridge", "doctor", "--engine-diff", env=env)
        print(r.stdout)
        check("engine-diff runs and writes a report", "engine diff vs docs/PLATFORM.md" in r.stdout
              and (run / "capture/engine-diff.json").exists())
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        if not a.keep:
            ccc("bridge", "release", env=env)
            ccc("bridge", "stop", env=env)
            ccc("browser", "stop", env=env)
            dev.terminate()
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if not a.keep and n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
