"""Live herdr check of up / supervise relaunch / down, with fake agents instead of claude (no real usage).

    .venv/bin/python -m harness.orch.tests.live_team       (inside herdr; temp run dir, CDP port 9398, own tab)

1 `./ccc up --only w2-fast,w5-judge --launcher fake_agent.sh`  2 kill w2-fast (pane drops to its shell)
3 `./ccc supervise --once --no-browser` ×2 → w2-fast relaunched in the SAME pane, still 2 panes in the tab
4 add an orphan pane to the tab (the old bug's leftover)      5 `./ccc down` → the whole tab is gone
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FAKE = Path(__file__).resolve().parent / "fake_agent.sh"
FAILS: list[str] = []


def check(cond: bool, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return cond


def h(*args: str) -> dict:
    r = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=30)
    try:
        return json.loads(r.stdout or "{}").get("result", {})
    except json.JSONDecodeError:
        return {}


def ccc(env: dict, *args: str, timeout: float = 180) -> subprocess.CompletedProcess:
    cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
    print("  $ ./ccc " + " ".join(args) + "\n    " + (cp.stdout + cp.stderr).strip().replace("\n", "\n    "), flush=True)
    return cp


def agents() -> dict[str, dict]:
    return {a["name"]: a for a in h("agent", "list").get("agents", []) if a.get("name")}


def tab_panes(tab: str) -> list[str]:
    return [p["pane_id"] for p in h("pane", "list").get("panes", []) if p.get("tab_id") == tab]


def until(fn, timeout: float = 20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(0.5)
    return fn()


def taken_elsewhere() -> list[str]:
    """Test names held by another checkout's team (a live rehearsal): herdr names are global, so skip, never clash."""
    from harness.orch import team
    return [n for n, a in agents().items() if n in ("w2-fast", "w5-judge") and team.foreign_cwd(a["pane_id"])]


def main() -> int:
    if taken_elsewhere():
        print(f"SKIP  agent names {taken_elsewhere()} are in use by another team (herdr names are global)")
        return 0
    if os.environ.get("HERDR_ENV") != "1" or not shutil.which("herdr"):
        print("SKIP  not inside herdr")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="ccc-live-team-"))
    env = {**os.environ, "CCC_RUN_DIR": str(tmp / "run"), "CCC_LEVELS_DIR": str(tmp / "levels"),
           "CCC_STATE_FILE": str(tmp / "STATE.md"), "CCC_CDP_PORT": "9398", "CCC_SUPERVISE_CHILD": "1"}
    env.pop("CCC_NO_HERDR", None)
    run = tmp / "run"
    tab = None
    try:
        cp = ccc(env, "up", "--only", "w2-fast,w5-judge", "--no-pilot", "--launcher", str(FAKE))
        team = json.loads((run / "team.json").read_text()) if (run / "team.json").exists() else {}
        panes = json.loads((run / "panes.json").read_text()) if (run / "panes.json").exists() else {}
        tab = team.get("tab")
        live = agents()
        if not check(cp.returncode == 0 and tab and {"w2-fast", "w5-judge"} <= set(live)
                     and live["w2-fast"]["pane_id"] == panes.get("w2-fast"), f"up: fake agents named in tab {tab}"):
            return 1
        p_w2 = panes["w2-fast"]
        n_before = len(tab_panes(tab))

        # pre-dispatch latency through real herdr: level.ready → autopilot (started by up) → a nudge per worker
        lv = tmp / "levels" / "l1"
        (lv / "in").mkdir(parents=True)
        (lv / "level.json").write_text(json.dumps({"level": 1, "mode": "EXACT", "mode_hint": "EXACT", "inputs": []}))
        t0 = time.time()
        ccc(env, "emit", "level.ready", '{"level": 1, "mode_hint": "EXACT"}', timeout=30)
        logf = lv / "tasks" / "dispatch.log"
        got = until(lambda: logf.exists() and all(f"pre {w} " in logf.read_text() for w in ("w2-fast", "w5-judge")), 20)
        lat = time.time() - t0
        print(f"  pre-dispatch: {lat:.2f} s from level.ready to nudges for both fake agents "
              f"(herdr refuses prompts to fake agents; real claude takes them)", flush=True)
        check(bool(got) and lat < 10, f"pre-dispatch via autopilot: level.ready → nudge attempts in {lat:.1f} s")

        pg = h("pane", "process-info", "--pane", p_w2).get("process_info", {}).get("foreground_process_group_id")
        os.killpg(int(pg), 15)
        dead = until(lambda: "w2-fast" not in agents() and h("pane", "process-info", "--pane", p_w2)
                     .get("process_info", {}).get("foreground_process_group_id")
                     == h("pane", "process-info", "--pane", p_w2).get("process_info", {}).get("shell_pid"))
        check(bool(dead), f"crash: w2-fast gone, pane {p_w2} back at its shell prompt")

        for _ in range(2):
            ccc(env, "supervise", "--once", "--no-browser", timeout=200)
        live = until(lambda: agents() if "w2-fast" in agents() else None) or {}
        check(live.get("w2-fast", {}).get("pane_id") == p_w2, f"supervise: w2-fast relaunched in the same pane {p_w2}")
        check(len(tab_panes(tab)) == n_before, f"supervise: no new pane ({len(tab_panes(tab))} panes in the tab)")

        orphan = h("pane", "split", p_w2, "--direction", "down", "--cwd", str(ROOT), "--no-focus").get("pane", {}).get("pane_id")
        check(bool(orphan) and orphan in tab_panes(tab), f"orphan pane {orphan} added to the tab")
        cp = ccc(env, "down", timeout=120)
        gone = until(lambda: h("tab", "get", tab) == {}, 10)
        check(cp.returncode == 0 and gone, f"down: tab {tab} closed, orphan included")
        check(not ({"w2-fast", "w5-judge"} & set(agents())), "down: no test agents left")
        check(not (run / "panes.json").exists() and not (run / "statusd.pid").exists(), "down: panes.json removed, statusd stopped")
    finally:
        if tab and h("tab", "get", tab):
            subprocess.run(["herdr", "tab", "close", tab], capture_output=True)
        ccc(env, "statusd", "--stop", timeout=30)
        ccc(env, "autopilot", "--stop", timeout=30)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nlive team: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
