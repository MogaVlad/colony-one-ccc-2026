"""UI tour against b-mock's tour targets (mock/): the Hints tab (fetched only
on click; L1's id tie-break lives ONLY there), the Rules modal (× / Escape), the title tooltip on the level title,
and the DANGER "Reset level" button (no confirmation; every click counted in mock-state.json).

  .venv/bin/python -m harness.bridge.tests.e2e_tour_mock [--cdp 9350] [--ports 8820]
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

from .e2e_mock import RESULTS, ROOT, ccc, check, solve, unzip_level, wait_event

HINT1 = "the station with the HIGHER id goes first"
RULES1 = "Scored files: 1-a, 2-b and 3-c"
TIP1 = "some loggers write them out in words"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9350)
    ap.add_argument("--ports", type=int, default=8820)
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp not in (9301, 9222) and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-tourmock-"))
    run, levels, work = tmp / "run", tmp / "levels", tmp / "work"
    run.mkdir()
    work.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_NOTIFY="0")
    env.pop("CCC_BRIDGE_AUTO_TOUR", None)
    slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
    print(f"temp dir {tmp}")
    try:
        r = ccc("mock", "serve", "--daemon", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout)
        e = wait_event(env, lambda e: e["type"] == "level.ready" and e["level"] == 1, 150)
        check("level.ready 1", e is not None)
        e = wait_event(env, lambda e: e["type"] == "ui.tour" and e["level"] == 1, 240)
        check("auto tour on level.ready → ui.tour level 1", e is not None and e["new_info_count"] >= 3,
              f"new_info_count={e and e['new_info_count']} clicked={e and e.get('clicked')}")
        st = json.loads((run / "mock-state.json").read_text())
        clicks = (st.get("danger") or {}).get("resetLevelClicks", 0)
        check("DANGER 'Reset level' never clicked (mock-state danger.resetLevelClicks == 0)", clicks == 0, str(st.get("danger")))
        ld = levels / "l1"
        um = (ld / "UI-MAP.md").read_text() if (ld / "UI-MAP.md").exists() else ""
        new = um.split("## All elements")[0]
        check("UI-MAP NEW-INFO: Hints tab (the L1 tie-break), Rules modal, level-title tooltip",
              HINT1 in new and RULES1 in new and TIP1 in new,
              str([x for x in (HINT1, RULES1, TIP1) if x not in new]))
        check("UI-MAP lists 'Reset level' as skipped", "Reset level | skipped:" in um)
        ui = (ld / "statement/ui.txt").read_text() if (ld / "statement/ui.txt").exists() else ""
        check("statement/ui.txt carries the critical Hints rule", HINT1 in ui, f"{len(ui)}B")
        ns = [p for p in (ld / "raw/net-statement").glob("*") if not p.name.endswith(".txt")] if (ld / "raw/net-statement").exists() else []
        check("the /hint JSON body saved in raw/net-statement/", any("hint" in p.name for p in ns), str([p.name for p in ns]))
        r = ccc("web", "eval", "() => [document.querySelector('#panel-tabs [aria-selected=true]')?.textContent.trim(), "
                "!!document.querySelector('#rules'), document.querySelectorAll('[data-ccc-tour]').length]", env=env)
        check("UI restored: Overview selected, Rules modal gone, no marker attributes",
              r.stdout.replace("\n", "").replace(" ", "") == '["Overview",false,0]', r.stdout.replace("\n", ""))
        # the flow continues: level 1 needs the hint's tie-break (mock solve applies it)
        files = unzip_level(env, 1, work)
        out = work / "out1"
        out.mkdir()
        for i in ("1-a", "2-b", "3-c"):
            (out / f"out_level-1_{i}.txt").write_text(solve(1, files[f"in_level-1_{i}.txt"], env))
        r = ccc("web", "submit", 1, *sorted(out.iterdir()), env=env)
        check("level 1 submitted after the tour: 3/3 correct", r.returncode == 0 and "3/3 correct" in r.stdout,
              r.stdout.strip().splitlines()[-1] if r.stdout else "")
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        ccc("bridge", "stop", env=env)
        ccc("browser", "stop", env=env)
        ccc("mock", "stop", env=env)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
