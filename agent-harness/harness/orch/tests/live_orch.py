"""Live orchestrator repair with real herdr and a fake agent as the orchestrator (no real usage; temp run dir).

    .venv/bin/python -m harness.orch.tests.live_orch       (inside herdr; own tab, removed afterwards)

1 the orchestrator launch line from `./ccc orch-cmd --launcher fake_agent.sh` runs in a test pane (own scope)
2 `./ccc orch-register` from "inside" it (HERDR_PANE_ID, CLAUDE_PID, CLAUDE_CODE_SESSION_ID as claude sets them)
3 `./ccc supervise --once` leaves the healthy orchestrator alone (same pid)
4 herdr's restore simulated: a bare `fake_agent.sh --resume orch-live-1` in that pane → `supervise --once` relaunches
  it in the SAME pane with the recorded launch + --resume orch-live-1, then the restart message reaches it;
  health.restarted {component: orchestrator, reason: restored-without-flags}
5 the next `supervise --once` leaves the repaired orchestrator alone
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FAKE = Path(__file__).resolve().parent / "fake_agent.sh"

if __name__ == "__main__" and not os.environ.get("CCC_TEST_LIVE_ORCH_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-live-orch-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_CDP_PORT="9392", CCC_SUPERVISE_CHILD="1", CCC_TEST_LIVE_ORCH_TMP=tmp)
    for k in ("CCC_NO_HERDR", "CCC_NO_SYSTEMD", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID"):
        os.environ.pop(k, None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.live_orch"])

from harness import events  # noqa: E402
from harness.orch import herdr, sysd, team  # noqa: E402
from harness.orch.common import read_json  # noqa: E402

FAILS: list[str] = []
TMP = Path(os.environ.get("CCC_TEST_LIVE_ORCH_TMP", "."))
SID = "orch-live-1"


def check(cond: bool, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return cond


def ccc(*args: str, env: dict | None = None, timeout: float = 200) -> subprocess.CompletedProcess:
    cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                        env={**os.environ, **(env or {})})
    print("  $ ./ccc " + " ".join(args) + "\n    " + (cp.stdout + cp.stderr).strip()[-900:].replace("\n", "\n    "),
          flush=True)
    return cp


def until(fn, timeout: float = 20, step: float = 0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def screen(pane: str) -> str:
    return subprocess.run(["herdr", "pane", "read", pane, "--source", "recent-unwrapped"], capture_output=True,
                          text=True, timeout=10).stdout


def restarts(seq: int) -> list[dict]:
    return [e for e in events.read(after=seq, types=["health.restarted", "health.failed"])
            if e.get("component") == "orchestrator"]


def main() -> int:
    if os.environ.get("HERDR_ENV") != "1" or not shutil.which("herdr"):
        print("SKIP  needs herdr")
        return 0
    res = herdr.call("tab", "create", "--workspace", os.environ["HERDR_WORKSPACE_ID"], "--cwd", str(ROOT), "--label",
                     "ccc-test-orch", "--no-focus")["result"]
    tab, pane = res["tab"]["tab_id"], res["root_pane"]["pane_id"]
    try:
        line = team.orchestrator_cmd(str(FAKE), "ccc-orch-test", prompt="")
        herdr.pane_run(pane, line)
        proc = until(lambda: team.agent_proc(pane) if (team.agent_proc(pane) or {}).get("argv", [])[-1:] ==
                     ["prompts/roles/orchestrator.md"] else None, 20) or {}
        check(str(proc.get("unit")).startswith("ccc-agent-orch-") == sysd.scope_ok()
              and (proc.get("env") or {}).get("CCC_AGENT") == "orchestrator",
              f"1 orchestrator (fake) launched by the orch-cmd line in {pane} ({proc.get('unit')})")
        cp = ccc("orch-register", "--launcher", str(FAKE),
                 env={"HERDR_PANE_ID": pane, "CLAUDE_PID": str(proc.get("pid")), "CLAUDE_CODE_SESSION_ID": SID})
        rec = read_json(team.ORCH, {}) or {}
        check(cp.returncode == 0 and rec.get("pane_id") == pane and rec.get("session_id") == SID
              and rec.get("pid") == proc.get("pid") and rec.get("name") == "ccc-orch-test" and rec.get("role_card"),
              "2 orch-register: run/orch.json {pane_id, session_id, pid, launch_cmd}")

        seq = events.last_seq()
        ccc("supervise", "--once", "--no-browser")
        check(not restarts(seq) and (team.agent_proc(pane) or {}).get("pid") == proc.get("pid"),
              "3 supervise leaves the healthy orchestrator alone (same pid, no event)")

        os.killpg(proc["pgid"], signal.SIGTERM)
        until(lambda: herdr.shell_idle(pane), 15)
        herdr.pane_run(pane, f"bash {FAKE} --resume {SID}")
        bare = until(lambda: team.agent_proc(pane) if (team.agent_proc(pane) or {}).get("argv", [])[-1:] == [SID]
                     else None, 15) or {}
        check(team.orch_problems(rec, bare) != [], f"4 bare restore in {pane}: {team.orch_problems(rec, bare)}")
        seq = events.last_seq()
        ccc("supervise", "--once", "--no-browser")
        new = until(lambda: team.agent_proc(pane) if "prompts/roles/orchestrator.md" in
                    (team.agent_proc(pane) or {}).get("argv", []) else None, 20) or {}
        ev = restarts(seq)
        check(ev and ev[-1]["type"] == "health.restarted" and ev[-1].get("reason") == "restored-without-flags",
              f"4 health.restarted orchestrator restored-without-flags ({(ev or [{}])[-1].get('detail', '')[-120:]})")
        argv = new.get("argv", [])
        check(argv[-2:] == ["--resume", SID] and "ccc-orch-test" in argv and (new.get("env") or {}).get("CCC_AGENT") ==
              "orchestrator" and str(new.get("unit")).startswith("ccc-agent-orch-") == sysd.scope_ok(),
              f"4 relaunched in the SAME pane {pane}: recorded launch + --resume {SID} ({new.get('unit')})")
        got = until(lambda: "got: You were restarted: re-read your role card cold-start step 5-6" in screen(pane), 15)
        check(bool(got), "4 the restart message reached the relaunched orchestrator")

        seq = events.last_seq()
        ccc("supervise", "--once", "--no-browser")
        check(not restarts(seq) and (team.agent_proc(pane) or {}).get("pid") == new.get("pid"),
              "5 the repaired orchestrator is left alone")
    finally:
        try:
            herdr.tab_close(tab)
        except herdr.HerdrError:
            pass
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nlive orch: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
