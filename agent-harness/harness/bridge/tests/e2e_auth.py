"""Bridge auth + T0 test against the dev page (harness/bridge/devpage/server.py), which has a
login page, SESSION/XSRF cookies, /api/auth/*, a scheduled contest start and expiry hooks.

  .venv/bin/python -m harness.bridge.tests.e2e_auth [--cdp 9322] [--ports 8780] [--keep]

Checks: restore_on_startup pref; auth.lost when the portal shows /login; auto re-login from
run/login.json → auth.restored; contest arm (waits for RUNNING, opens the game, game-info, level 1
files); keepalive detects an expired session → auto re-login; game-token rotation → game page
reload → restored; wrong password → 3 failures then stop; browser login --auto; password never
written anywhere but run/login.json.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from .e2e_mock import ROOT, RESULTS, ccc, check, events, wait_event

PASSWORD = "devpass123"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9322)
    ap.add_argument("--ports", type=int, default=8780)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-auth-"))
    run = tmp / "run"
    run.mkdir()
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0", CCC_BRIDGE_KEEPALIVE_S="4", CCC_BRIDGE_RELOGIN_S="5")
    portal = f"http://127.0.0.1:{pp}"
    dev = subprocess.Popen([sys.executable, "-m", "harness.bridge.devpage.server", "--portal", str(pp), "--game", str(gp),
                            "--files", str(fp), "--start-in", "55"], cwd=ROOT, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    print(f"temp dir {tmp}")

    def login_json(pw):
        p = run / "login.json"
        p.write_text(json.dumps({"username": "dev", "password": pw}))
        p.chmod(0o600)

    def get(path):
        with urllib.request.urlopen(portal + path, timeout=5) as r:
            return r.read()

    try:
        time.sleep(1)
        prof = tmp / "profile"
        r = ccc("browser", "start", "--headless", "--profile", prof, "--url", portal + "/", env=env)
        check("browser start", r.returncode == 0, r.stdout.strip().splitlines()[0] if r.stdout else r.stderr[-200:])
        prefs = json.loads((prof / "Default/Preferences").read_text())
        check("profile pref session.restore_on_startup = 1", prefs.get("session", {}).get("restore_on_startup") == 1)
        r = ccc("bridge", "run", env=env)
        check("bridge run", r.returncode == 0 and "attached" in r.stdout, r.stdout.strip())
        e = wait_event(env, lambda e: e["type"] == "auth.lost", 20)
        check("auth.lost when the portal is on /login", e is not None, (e or {}).get("detail", ""))
        login_json(PASSWORD)
        e = wait_event(env, lambda e: e["type"] == "auth.restored", 40)
        check("auto re-login from run/login.json → auth.restored", e is not None, (e or {}).get("source", ""))
        r = ccc("browser", "check-login", env=env)
        check("browser check-login 200", r.returncode == 0, r.stdout.strip().splitlines()[0] if r.stdout else "")

        # before the start: no game frame → game capabilities WAIT, exit 0, no capability.fail
        n0 = len(events(env))
        r = ccc("bridge", "doctor", "--web", env=env)
        print(r.stdout)
        fails = [x for x in events(env)[n0:] if x["type"] == "capability.fail"]
        check("doctor --web before the start: 9 game capabilities WAIT, enter/auth OK, exit 0, no capability.fail",
              r.returncode == 0 and r.stdout.count("WAIT (contest not started") == 9 and not fails
              and re.search(r"^enter\s+OK", r.stdout, re.M) and re.search(r"^auth\s+OK", r.stdout, re.M),
              f"rc={r.returncode} WAIT={r.stdout.count('WAIT (contest not started')} fails={len(fails)}")

        # T0: contest starts ~55 s after the dev server started
        t0 = time.time()
        r = ccc("contest", "arm", "--now", env=env, timeout=300)
        print(r.stdout[-2500:])
        check("contest arm returns 0", r.returncode == 0, f"{time.time() - t0:.0f}s")
        ev = events(env)
        check("contest.running emitted", any(x["type"] == "contest.running" for x in ev))
        check("game.info emitted", any(x["type"] == "game.info" for x in ev))
        check("level 1 ZIP in levels/l1/raw", (tmp / "levels/l1/raw/level-1.zip").exists())
        r = ccc("bridge", "doctor", "--web", env=env)
        check("doctor --web after the start: probed for real, all OK, no WAIT", r.returncode == 0 and "WAIT" not in r.stdout,
              r.stdout.strip().splitlines()[-1][:100] if r.stdout else "")

        # keepalive notices an expired portal session → auto re-login
        n0 = len(events(env))
        get("/dev/expire-session")
        e = wait_event(env, lambda e: e["type"] == "auth.lost" and e["seq"] > n0, 20)
        check("expired session → auth.lost (keepalive)", e is not None, (e or {}).get("detail", ""))
        e = wait_event(env, lambda e: e["type"] == "auth.restored" and e["seq"] > n0, 40)
        check("→ auto re-login → auth.restored", e is not None, (e or {}).get("source", ""))
        time.sleep(3)
        r = ccc("web", "state", env=env)
        check("game frame back after re-login", "← GAME" in r.stdout)

        # game token rotated (portal session fine): the next in-frame call gets 403, asks the portal for a
        # fresh token (POST /api/game-token, like the portal itself) and retries; no incident needed
        get("/dev/rotate-token")
        r = ccc("web", "fetch", "/api/contestant/contestant-info", "-q", env=env)
        sec = json.loads((run / "secrets.json").read_text())
        check("rotated game token → transparent refresh via /api/game-token", r.stdout.startswith("200")
              and sec.get("token_source") == "api/game-token", r.stdout.strip()[:60])
        # game page reload path: token gone from the game itself → daemon reloads the page
        n0 = len(events(env))
        get("/dev/rotate-token")
        ccc("web", "eval", "() => location.reload()", "--frame", "game", env=env)  # the game's own calls now 403
        time.sleep(4)
        r = ccc("web", "fetch", "/api/contestant/contestant-info", "-q", env=env)
        check("game API works after the game reloaded with a rotated token", r.stdout.startswith("200"), r.stdout.strip()[:60])

        # wrong password: 3 attempts then stop
        n0 = len(events(env))
        login_json("wrong-password")
        get("/dev/expire-session")
        t1 = time.time()
        while time.time() - t1 < 60:
            errs = [x for x in events(env)[n0:] if x["type"] == "bridge.error" and "auto re-login failed" in x.get("detail", "")]
            if len(errs) >= 3:
                break
            time.sleep(1)
        time.sleep(8)
        errs = [x for x in events(env)[n0:] if x["type"] == "bridge.error" and "auto re-login failed" in x.get("detail", "")]
        check("wrong password → exactly 3 failed auto re-logins, then stops", len(errs) == 3, f"{len(errs)} failures")
        login_json(PASSWORD)
        r = ccc("browser", "login", "--auto", env=env)
        check("browser login --auto (manual recovery)", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else "")
        e = wait_event(env, lambda e: e["type"] == "auth.restored" and e["seq"] > n0, 10)
        check("auth.restored after manual login", e is not None)

        # browser restart keeps the session cookie (restore_on_startup)
        ccc("browser", "stop", env=env)
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", prof, "--url", portal + "/", env=env)
        time.sleep(4)
        r = ccc("browser", "check-login", env=env)
        check("session survives a browser restart", r.returncode == 0, r.stdout.strip().splitlines()[0] if r.stdout else "")

        leaks = []
        for p in list(run.rglob("*")) + list((tmp / "levels").rglob("*")):
            if p.is_file() and p.name != "login.json" and "profile" not in p.parts and p.stat().st_size < 50_000_000:
                if PASSWORD.encode() in p.read_bytes() or b"wrong-password" in p.read_bytes():
                    leaks.append(str(p.relative_to(tmp)))
        check("password only in run/login.json", not leaks, ", ".join(leaks[:5]))
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        if not a.keep:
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
