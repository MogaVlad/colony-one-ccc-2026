"""Live `./ccc play` against the mock v3 interactive level, through a headless browser + the bridge (temp dirs).

    .venv/bin/python -m harness.orch.tests.live_play       (CDP 9380-9395, mock 8870-8899; never 9222)

mock serve --variant v3 → headless browser (temp profile) → bridge → portal → `mock unlock 3` → level 3 files + intake
→ level.json mode INTERACTIVE + interactive paths → cand/w2-fast/policy.py (tests/hunt_policy.py) →
1 `play --dry-run` sends nothing   2 `play --max-actions 2` = 2 actions   3 two plays at once: the actions lock serializes
them and the second waits out the game's 429   4 `play` to the end: FOUND, answer file, level.passed L3
5 `pack 3 w2-fast.play` gate passes   6 `final 3 w2-fast` skips the smoke run (INTERACTIVE).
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
POLICY = Path(__file__).resolve().parent / "hunt_policy.py"
UI_POLICY = Path(__file__).resolve().parent / "hunt_ui_policy.py"
N = 3

if __name__ == "__main__" and not os.environ.get("CCC_TEST_LIVE_PLAY_TMP"):  # isolate before harness.config is imported
    sys.path.insert(0, str(ROOT))
    from harness.orch.selftest import _free_port
    tmp = tempfile.mkdtemp(prefix="ccc-live-play-")
    cdp, mockp = _free_port(9380, 9395), _free_port(8870, 8899, span=3)
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_LIVE_PLAY_TMP=tmp, CCC_NO_HERDR="1", CCC_CDP_PORT=str(cdp), CCC_MOCK_PORT=str(mockp),
                      CCC_BRIDGE_GAME_HOSTS=f"localhost:{mockp + 1}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{mockp}")
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.live_play"])

from harness import events  # noqa: E402
from harness.config import RUN  # noqa: E402
from harness.orch.common import level_dir, read_json  # noqa: E402

FAILS: list[str] = []
PORT, MOCK = os.environ.get("CCC_CDP_PORT", ""), int(os.environ.get("CCC_MOCK_PORT") or 0)
TMP = Path(os.environ.get("CCC_TEST_LIVE_PLAY_TMP", "."))


def check(cond: bool, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return cond


def ccc(*args: str, timeout: float = 120, show: bool = True) -> subprocess.CompletedProcess:
    cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if show:
        print("  $ ./ccc " + " ".join(args) + "\n    " + (cp.stdout + cp.stderr).strip()[-1500:].replace("\n", "\n    "),
              flush=True)
    return cp


def wait_event(type_: str, level: int | None = None, timeout: float = 60, after: int = 0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for e in events.read(after=after, types=[type_]):
            if level is None or e.get("level") == level:
                return e
        time.sleep(0.5)
    return None


def game_state() -> dict:
    out = TMP / "state.json"
    ccc("web", "fetch", f"/api/contestant/level/{N}/state", "-q", "--out", str(out), show=False)
    return read_json(out, {}) or {}


def setup() -> bool:
    portal = f"http://127.0.0.1:{MOCK}/"
    ccc("mock", "serve", "--daemon", "--variant", "v3", "--portal-port", str(MOCK), "--game-port", str(MOCK + 1),
        "--files-port", str(MOCK + 2), "--cooldown", "1", "--action-cooldown", "1.0", timeout=60)
    RUN.mkdir(parents=True, exist_ok=True)
    (RUN / "login.json").write_text(json.dumps({"username": "test", "password": "test"}))  # temp run dir; mock login
    (RUN / "login.json").chmod(0o600)
    ccc("browser", "start", "--headless", "--profile", str(TMP / "profile"), "--url", portal, "--port", PORT, timeout=60)
    ccc("bridge", "run", "--port", PORT, timeout=60)
    if not check(bool(wait_event("bridge.attached", timeout=30)), "setup: headless browser + bridge attached"):
        return False
    ccc("web", "goto", portal, "--port", PORT, timeout=60)
    if not check(bool(wait_event("level.detected", 1, timeout=60)), "setup: mock v3 game open, level 1 detected"):
        return False
    seq = events.last_seq()
    ccc("mock", "unlock", str(N), timeout=30)
    det = wait_event("level.detected", N, timeout=45, after=seq)
    if not det:
        ccc("web", "goto", portal, "--port", PORT, timeout=60)
        det = wait_event("level.detected", N, timeout=45, after=seq)
    ready = wait_event("level.ready", N, timeout=90, after=seq) if det else None
    if det and not ready:
        ccc("web", "download", str(N), "--port", PORT, timeout=120)
        ready = wait_event("level.ready", N, timeout=60, after=seq) or (ccc("intake", str(N)).returncode == 0 or None)
    if not check(bool(det and ready), f"setup: mock unlock {N} → level {N} detected, files, intake"):
        return False
    paths = json.dumps({"state_path": "/api/contestant/level/{N}/state", "action_path": "/api/contestant/level/{N}/action",
                        "method": "POST"})
    ccc("level", str(N), "--set", "mode=INTERACTIVE", "--set", f"interactive={paths}", show=False)
    c = level_dir(N) / "cand" / "w2-fast"
    c.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(POLICY, c / "policy.py")
    return True


def main() -> int:
    if not shutil.which("chromium") and not shutil.which("google-chrome") and not (ROOT / ".venv").exists():
        print("SKIP  no browser")
        return 0
    try:
        if not setup():
            return 1
        st0 = game_state()
        check(st0.get("status") == "PLAYING" and st0.get("actionsUsed") == 0, f"state: fresh episode {st0.get('episode')}")

        seq = events.last_seq()
        cp = ccc("play", str(N), "w2-fast", "--dry-run")
        st = game_state()
        check(cp.returncode == 0 and f"would send POST /api/contestant/level/{N}/action" in cp.stdout
              and st.get("actionsUsed") == 0 and not wait_event("play.step", N, timeout=1, after=seq),
              "1 play --dry-run: prints the action, the game saw nothing")

        cp = ccc("play", str(N), "w2-fast", "--max-actions", "2")
        st = game_state()
        check(cp.returncode == 0 and "max-actions after 2 action(s)" in cp.stdout and st.get("actionsUsed") == 2,
              f"2 play --max-actions 2: exactly 2 actions in the game ({st.get('actions')})")

        procs = [subprocess.Popen([str(ROOT / "ccc"), "play", str(N), "w2-fast", "--max-actions", "1", "--min-interval",
                                   "0"], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                 for _ in range(2)]
        outs = [p.communicate(timeout=120)[0] for p in procs]
        for o in outs:
            print("    " + o.strip().replace("\n", "\n    "))
        st = game_state()
        check(all(p.returncode == 0 for p in procs) and st.get("actionsUsed") == 4,
              "3 two plays at once: both actions land (actions lock serializes them)")
        check(any("×429 waited out" in o for o in outs), "3 the second play waited out the game's 429 (cooldownMs)")

        # UI mode (no JSON API): screen text + elements + screenshot → clicks / keys; memory via $CCC_PLAY_LOG
        ui_dir = level_dir(N) / "cand" / "w2-fast.ui"
        ui_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(UI_POLICY, ui_dir / "policy.py")
        ep0 = game_state().get("episode")
        cp = ccc("play", str(N), "w2-fast.ui", "--ui", "--dry-run")
        check(cp.returncode == 0 and "would do" in cp.stdout and game_state().get("episode") == ep0,
              "U1 play --ui --dry-run: reads the screen, prints the UI action, sends nothing")
        cp = ccc("play", str(N), "w2-fast.ui", "--ui", "--min-interval", "0.5", timeout=180)
        st = game_state()
        done = [e for e in events.read(after=seq, types=["play.done"]) if e.get("cand") == "w2-fast.ui"]
        ans = (level_dir(N) / "cand" / "w2-fast.ui.play" / "out" / f"out_level-{N}_1-world.txt")
        logs = sorted((level_dir(N) / "play").glob("*w2-fast.ui-ui/*.png"))
        check(cp.returncode == 0 and st.get("episode", 0) > (ep0 or 0) and st.get("actions") == ["S", "probe"]
              and done and done[-1].get("reason") == "done" and done[-1].get("steps", 0) >= 3,
              f"U2 play --ui: navigate to level 3 → 'New trip' (text) → ArrowDown (key) → Probe (element selector) = new trip "
              f"{st.get('episode')}, actions {st.get('actions')}; memory decided each step")
        check(ans.exists() and ans.read_text().strip() == f"{st.get('x')} {st.get('y')}" and len(logs) >= 3,
              f"U3 answer read from the screen ({ans.read_text().strip() if ans.exists() else '-'}), {len(logs)} screenshots")

        seq = events.last_seq()
        cp = ccc("play", str(N), "w2-fast", timeout=240)
        st = game_state()
        ans = (level_dir(N) / "cand" / "w2-fast.play" / "out" / f"out_level-{N}_1-world.txt")
        found = st.get("found") or {}
        check(cp.returncode == 0 and st.get("status") == "FOUND" and "done after" in cp.stdout
              and ans.exists() and ans.read_text().strip() == f"{found.get('x')} {found.get('y')}",
              f"4 play to the end: FOUND at {found}, answer file {ans.name}")
        passed = wait_event("level.passed", N, timeout=20, after=seq)
        done = wait_event("play.done", N, timeout=1, after=seq) or {}
        logp = Path(ROOT / done["log"]) if done.get("log") and not Path(done["log"]).is_absolute() else Path(done.get("log", "-"))
        n_log = len(logp.read_text().splitlines()) if logp.exists() else -1
        check(bool(passed) and done.get("reason") == "done" and n_log == done.get("steps", -2) + 1,
              f"4 level.passed L{N}, play.done ({done.get('steps')} steps, log {n_log} lines)")

        cp = ccc("pack", str(N), "w2-fast.play")
        man = read_json(level_dir(N) / "submit" / "MANIFEST.json", {}) or {}
        check(cp.returncode == 0 and man.get("gate_pass") and not man.get("forced"),
              "5 pack 3 w2-fast.play: gate passes on the intake-made level.json (example n/a)")
        cp = ccc("final", str(N), "w2-fast", "--no-commit")
        check(cp.returncode == 0 and "smoke: skipped (INTERACTIVE" in cp.stdout, "6 final: smoke skipped on INTERACTIVE")
    finally:
        for args in (["bridge", "stop"], ["browser", "stop", "--port", PORT], ["mock", "stop"]):
            ccc(*args, timeout=60, show=False)
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nlive play: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
