"""Website-change test (TESTPLAN T4): mock `--variant v2` breaks the engine adapter on purpose
(files API 404, "Get ZIP for stage N" button, one plain file input per slot inside a closed <details>
with an "Evaluate" button, HTML verdict fragments, "Stage N" tabs). The bridge must still deliver
download + submit + verdicts through its other layers / heuristics.

  .venv/bin/python -m harness.bridge.tests.e2e_v2 [--cdp 9324] [--ports 8760] [--keep]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

from .e2e_mock import RESULTS, ccc, check, events, solve, unzip_level, wait_event


def _ts(e) -> float:
    from datetime import datetime
    return datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9324)
    ap.add_argument("--ports", type=int, default=8760)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-v2-"))
    run, levels, work = tmp / "run", tmp / "levels", tmp / "work"
    run.mkdir()
    work.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0")
    print(f"temp dir {tmp}")
    try:
        r = ccc("mock", "serve", "--daemon", "--variant", "v2", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve --variant v2", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        import tomllib
        from .e2e_mock import ROOT
        slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout)
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 1, 40)
        check("level 1 detected on v2", e is not None, (e or {}).get("source", ""))
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 1 and any(f.endswith(".zip") for f in e["files"]), 90)
        check("v2: level 1 ZIP delivered although the engine download path is gone", e is not None and
              (levels / "l1/raw/level-1.zip").exists())
        fails = [x for x in events(env) if x["type"] == "capability.fail" and x["capability"] == "download"]
        check("no capability.fail for download (a lower layer handled it)", not fails, str(fails[:1]))
        time.sleep(4)
        log = (run / "bridge.log").read_text()
        check("bridge.log shows the fallback", "done by generic after 1 failed layer" in log)

        files = unzip_level(env, 1, work)
        out = work / "out1"
        out.mkdir()
        wrong = work / "wrong"
        wrong.mkdir()
        (wrong / "out_level-1_1-a.txt").write_text("1 2 3\n")
        r = ccc("web", "submit", 1, wrong / "out_level-1_1-a.txt", env=env)
        print(r.stdout)
        e = wait_event(env, lambda e: e["type"] == "submit.result" and e["level"] == 1 and e["file_id"] == "1-a", 30)
        check("v2: wrong answer → WRONG verdict parsed from the HTML fragment", e is not None and e.get("correct") is False,
              (e or {}).get("message", "")[:100])
        for i in ["1-a", "2-b", "3-c"]:
            (out / f"out_level-1_{i}.txt").write_text(solve(1, files[f"in_level-1_{i}.txt"], env))
        # DOM-only verdict (network verdicts ignored on purpose): the page's slot text must give it fast
        n0 = len(events(env))
        r = ccc("web", "submit", 1, out / "out_level-1_1-a.txt", env=dict(env, CCC_BRIDGE_IGNORE_NET_VERDICTS="1"))
        print(r.stdout)
        res = [x for x in events(env)[n0:] if x["type"] == "submit.result"]
        snt = [x for x in events(env)[n0:] if x["type"] == "submit.sent"]
        dt = (_ts(res[0]) - _ts(snt[0])) if res and snt else 99
        check("v2: verdict read from the page (DOM) ≤5 s after submit", bool(res) and res[0].get("source") == "dom"
              and res[0].get("correct") is True and dt <= 5, f"{dt:.1f}s source={res[0].get('source') if res else None}")
        time.sleep(4.5)  # per-file cooldown of 1-a
        n0 = len(events(env))
        r = ccc("web", "submit", 1, *[out / f"out_level-1_{i}.txt" for i in ["1-a", "2-b", "3-c"]], "--again", env=env)
        print(r.stdout)
        check("v2: per-slot inputs + Evaluate buttons → 3/3 correct", r.returncode == 0 and "3/3 correct" in r.stdout)
        sent = {x["file_id"]: _ts(x) for x in events(env)[n0:] if x["type"] == "submit.sent"}
        lat = {x["file_id"]: _ts(x) - sent.get(x["file_id"], 0) for x in events(env)[n0:] if x["type"] == "submit.result"}
        check("v2: every verdict event ≤5 s after its submit", lat and max(lat.values()) <= 5,
              ", ".join(f"{k} {v:.1f}s" for k, v in sorted(lat.items())))
        e = next((x for x in events(env)[n0:] if x["type"] == "level.passed" and x["level"] == 1), None)
        last = max((_ts(x) for x in events(env)[n0:] if x["type"] == "submit.result"), default=0)
        check("v2: level.passed 1 emitted by the bridge ≤5 s after the last verdict", e is not None
              and not str(e.get("reason", "")).startswith("manual") and _ts(e) - last <= 5,
              f"{(e or {}).get('reason')} {(_ts(e) - last) if e else 0:.1f}s")
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 2, 30)
        check("v2: level 2 detected after the pass", e is not None)
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 2 and any(f.endswith(".zip") for f in e["files"]), 90)
        check("v2: level 2 ZIP auto-downloaded", e is not None)
        dup = [x for x in events(env) if x["type"] == "submit.result" and x["level"] == 1]
        check("v2: no duplicate verdict events", len(dup) == 5, f"{len(dup)} (wrong + dom-only + 3)")
        r = ccc("bridge", "doctor", "--web", "--no-emit", env=env)
        print(r.stdout)
        check("v2: doctor --web shows which layer works per capability", "download" in r.stdout)
        # back to v1: the engine layer works again
        ccc("mock", "variant", "v1", env=env)
        ccc("web", "goto", f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        time.sleep(3)
        r = ccc("bridge", "doctor", "--web", "--cap", "download", "--cap", "submit", "--no-emit", env=env)
        print(r.stdout)
        check("v1 again: engine2026 handles download + submit", r.returncode == 0 and r.stdout.count("engine2026") >= 2)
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
