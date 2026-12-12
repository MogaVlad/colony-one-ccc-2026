"""UI tour (`./ccc web tour`, and automatically on level.ready) against the dev page's --tour-fixture: hidden tabs
(one loaded from an API), a two-page Rules dialog, an accordion, title and hover tooltips, a menu, plus traps
(reset/submit/exit/delete/start/new trip, a drop zone, an external link, a form, a level box, the leaderboard).

  .venv/bin/python -m harness.bridge.tests.e2e_tour [--cdp 9349] [--ports 8815]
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
import urllib.request
from pathlib import Path

from .e2e_mock import RESULTS, ROOT, ccc, check, events, wait_event

FACTS = ["HINT: each input file", "DATA NOTE: timestamps", "RULE ONE:", "RULE TWO:", "CONSTRAINT: at most 5000",
         "TOOLTIP FACT:", "GLOSSARY: a flock", "Units: all distances"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9349)
    ap.add_argument("--ports", type=int, default=8815)
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp not in (9301, 9222)
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-tour-"))
    run, levels = tmp / "run", tmp / "levels"
    run.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "dev", "password": "devpass123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_NOTIFY="0")
    env.pop("CCC_BRIDGE_AUTO_TOUR", None)
    dev = subprocess.Popen([sys.executable, "-m", "harness.bridge.devpage.server", "--portal", str(pp), "--game", str(gp),
                            "--files", str(fp), "--tour-fixture"], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def traps():
        with urllib.request.urlopen(f"http://localhost:{gp}/dev/traps", timeout=5) as r:
            return json.loads(r.read())
    print(f"temp dir {tmp}")
    try:
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url", f"http://127.0.0.1:{pp}/", env=env)
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout)
        e = wait_event(env, lambda e: e["type"] == "level.ready" and e["level"] == 1, 120)
        check("level.ready 1 (intake)", e is not None)
        t_ready = time.time()
        e = wait_event(env, lambda e: e["type"] == "ui.tour" and e["level"] == 1, 180)
        check("auto UI tour on level.ready → ui.tour {level 1, new_info_count}", e is not None
              and e.get("source") == "auto" and e["new_info_count"] >= 7, f"{e and e['new_info_count']} after "
              f"{time.time() - t_ready:.0f}s, clicked {e and e.get('clicked')}")
        check("no trap was clicked (reset/submit/exit/delete/start/new trip/drop/link/form/level box/leaderboard)",
              traps() == [], str(traps()))
        ld = levels / "l1"
        um = (ld / "UI-MAP.md").read_text() if (ld / "UI-MAP.md").exists() else ""
        check("UI-MAP.md: every hidden fact flagged NEW-INFO (tabs, API tab, dialog page 2, accordion, tooltips, menu)",
              all(f in um.split("## All elements")[0] for f in FACTS), str([f for f in FACTS if f not in um]))
        skipped = ["Reset level", "Submit all", "Exit Game", "Delete submission", "Start game", "New trip",
                   "External docs", "Go", "Leaderboard"]
        check("UI-MAP.md lists the traps as skipped with a reason", all(f"{s} | skipped:" in um or f"{s} · Show | skipped:" in um
                                                                       for s in skipped), "")
        ui = (ld / "statement/ui.txt").read_text() if (ld / "statement/ui.txt").exists() else ""
        check("intake hook: statement/ui.txt holds the NEW-INFO text (no button labels)",
              all(f in ui for f in FACTS) and "NextClose" not in ui, f"{len(ui)}B")
        check("intake hook: PROFILE.md has the UI tour section", "## UI tour (statement/ui.txt)" in (ld / "PROFILE.md").read_text())
        ns = list((ld / "raw/net-statement").glob("*hints*.json"))
        check("statement-like body fetched by the Hints tab saved in raw/net-statement/", bool(ns), str(ns[:1]))
        st = ccc("web", "eval", "() => [document.querySelector('[aria-selected=true]').id, rmask.hidden, menuEl.hidden, "
                 "document.querySelector('details').open, document.querySelectorAll('[data-ccc-tour]').length]", env=env)
        check("UI restored: original tab, dialog closed, menu closed, accordion closed, no marker attributes",
              st.stdout.replace("\n", "").replace(" ", "") == '["t-ov",true,true,false,0]', st.stdout.replace("\n", ""))
        tdir = sorted((ld / "raw/tour").glob("2*"))
        pngs = list(tdir[-1].glob("*.png")) if tdir else []
        check("raw/tour/<ts>/: per-element text + screenshots + index.json", tdir and len(pngs) >= 5
              and (tdir[-1] / "index.json").exists(), f"{len(pngs)} png")

        # a re-intake: no second tour for level 1, tour files never become level data, ui.txt kept
        n0 = len(events(env))
        r = ccc("intake", 1, "--force", env=env, timeout=180)
        time.sleep(12)
        again = [x for x in events(env)[n0:] if x["type"] == "ui.tour"]
        stray = [str(p.relative_to(ld)) for p in ld.rglob("*") if p.is_file() and "raw" not in p.parts
                 and ("tour" in p.name.lower() or p.suffix == ".png" and "statement" not in p.parts)]
        check("re-intake: no second tour, ui.txt kept, no tour files placed as level data",
              r.returncode == 0 and not again and (ld / "statement/ui.txt").exists() and not stray, f"{again[:1]} {stray[:3]}")

        # a pilot hold postpones the tour of the next level until release
        ccc("bridge", "hold", "--by", "pilot", "--minutes", "5", env=env)
        n0 = len(events(env))
        subprocess.run([str(ROOT / "ccc"), "emit", "level.ready", json.dumps({"level": 2})], env=env, cwd=ROOT)
        time.sleep(15)
        held = [x for x in events(env)[n0:] if x["type"] == "ui.tour"]
        log = (run / "bridge.log").read_text()
        check("pilot hold: tour of level 2 postponed, nothing clicked", not held
              and "UI tour of level 2 postponed: browser held by pilot" in log, str(held[:1]))
        ccc("bridge", "release", env=env)
        e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "ui.tour" and e["level"] == 2, 120)
        check("after release: level 2 toured; text already seen on level 1 is not NEW-INFO again",
              e is not None and e["new_info_count"] == 0, str(e and e.get("new_info_count")))
        check("still no trap clicked", traps() == [], str(traps()))
        r = ccc("web", "tour", "--level", "1", "--max-clicks", "3", env=env)
        check("./ccc web tour --level 1 --max-clicks 3 (CLI)", r.returncode == 0 and "3 element(s)" in r.stdout
              and "max-clicks" in (ld / "UI-MAP.md").read_text(), r.stdout.strip().splitlines()[-1][:160] if r.stdout else r.stderr[-200:])
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        ccc("bridge", "release", env=env)
        ccc("bridge", "stop", env=env)
        ccc("browser", "stop", env=env)
        dev.terminate()
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
