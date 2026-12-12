"""ONE real codex session (w6-codex, gpt-6-luna on the ChatGPT login) on a tiny mock level, in temp dirs (small usage).

    .venv/bin/python -m harness.orch.tests.live_codex      (inside herdr; needs the codex CLI; SKIPs otherwise)

1 `./ccc up --only w6-codex` → herdr agent kind codex, named w6-codex, in its own capped scope with its launch flags
2 `./ccc dispatch 1 --only w6-codex` → the task file starts with its role card; the nudge reaches it (herdr prompt)
3 codex writes cand/w6-codex/solve.py and marks candidate (./ccc mark) → statusd's worker.status; the gate passes
4 herdr's restore simulated: /quit, then a bare `codex resume <its session>` → supervise relaunches it in the SAME
  pane with `codex resume <id>` + its flags (health.restarted restored-without-flags)
5 `./ccc down` → /quit to codex, tab closed
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]

if __name__ == "__main__" and not os.environ.get("CCC_TEST_LIVE_CODEX_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-live-codex-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_CDP_PORT="9387", CCC_SUPERVISE_CHILD="1", CCC_TEST_LIVE_CODEX_TMP=tmp,
                      CCC_MEMGUARD_ONLY="-no-such-scope-")
    for k in ("CCC_NO_HERDR", "CCC_NO_SYSTEMD"):
        os.environ.pop(k, None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.live_codex"])

from harness import events  # noqa: E402
from harness.config import LEVELS  # noqa: E402
from harness.orch import herdr, team  # noqa: E402
from harness.orch.common import read_json, write_json  # noqa: E402

FAILS: list[str] = []
TMP = Path(os.environ.get("CCC_TEST_LIVE_CODEX_TMP", "."))


def check(cond, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return bool(cond)


def ccc(*args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    print("  $ ./ccc " + " ".join(args) + "\n    " + (cp.stdout + cp.stderr).strip()[-900:].replace("\n", "\n    "),
          flush=True)
    return cp


def until(fn, timeout: float = 20, step: float = 1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def make_level() -> None:
    """Level 1 from the mock's level-1 export (like the offline selftest): EXACT, example + 3 inputs."""
    src = TMP / "export"
    ccc("mock", "export", "1", str(src), timeout=60)
    L = LEVELS / "l1"
    for d in ("in", "expected", "status", "tasks"):
        (L / d).mkdir(parents=True, exist_ok=True)
    ex, ins, upload = [], [], {}
    for f in sorted(src.glob("*")):
        if f.name.startswith("in_"):
            shutil.copyfile(f, L / "in" / f.name)
            if "example" not in f.name:
                ins.append(f"in/{f.name}")
                upload[f"in/{f.name}"] = {"name": "out_" + f.name[3:], "file_id": f.name.split("_", 2)[-1].rsplit(".", 1)[0]}
        elif f.name.startswith("out_"):
            shutil.copyfile(f, L / "expected" / f.name)
    for e in sorted((L / "expected").glob("*example*")):
        ex.append([f"in/in_{e.name[4:]}", f"expected/{e.name}"])
    for p in sorted(src.glob("*.pdf")) + sorted(src.glob("*.txt")):
        if not p.name.startswith(("in_", "out_")):
            (L / "statement").mkdir(exist_ok=True)
            shutil.copyfile(p, L / "statement" / p.name)
    write_json(L / "level.json", {"level": 1, "mode": "EXACT", "examples": ex, "inputs": ins, "upload": upload})
    (L / "brief.md").write_text("mode: EXACT\nfast: yes\nmetric: none\n## Task\nSee the statement and the example: "
                                "reproduce the example output exactly for every input.\n")
    Path(os.environ["CCC_STATE_FILE"]).write_text("# STATE\n")


def main() -> int:
    if os.environ.get("HERDR_ENV") != "1" or not shutil.which("herdr") or not shutil.which("codex"):
        print("SKIP  needs herdr and the codex CLI")
        return 0
    taken = [a for a in herdr.agents_safe() if a.get("name") == "w6-codex"]
    if taken:
        print("SKIP  w6-codex is in use (herdr names are global)")
        return 0
    tab = None
    try:
        make_level()
        cp = ccc("up", "--only", "w6-codex", "--no-pilot")
        tab = (read_json(team.TEAM, {}) or {}).get("tab")
        pane = (read_json(team.PANES, {}) or {}).get("w6-codex")
        a = until(lambda: herdr.by_name().get("w6-codex"), 60) or {}
        proc = team.agent_proc(pane) or {}
        check(cp.returncode == 0 and a.get("agent") == "codex" and a.get("pane_id") == pane
              and str(proc.get("unit")).startswith("ccc-agent-w6-codex-") and "gpt-6-luna" in proc.get("argv", [])
              and team.launch_problems("w6-codex", proc) == [],
              f"1 w6-codex: herdr kind {a.get('agent')} in {pane}, scope {proc.get('unit')}, {proc.get('argv', [])[1:5]}")
        until(lambda: (herdr.by_name().get("w6-codex") or {}).get("agent_status") in ("idle", "done"), 60)

        seq = events.last_seq()
        cp = ccc("dispatch", "1", "--only", "w6-codex")
        task = LEVELS / "l1" / "tasks" / "w6-codex.md"
        check(cp.returncode == 0 and " sent" in cp.stdout and task.exists()
              and task.read_text().startswith("# Your role card (prompts/roles/w6-codex.md)")
              and "INDEPENDENT SOLVER" in task.read_text() and "Independent route" in task.read_text(),
              "2 dispatch: role card on top of the task file, nudge sent through herdr agent prompt")
        st = until(lambda: (read_json(LEVELS / "l1" / "status" / "w6-codex.json", {}) or {}).get("state") == "candidate",
                   900, 5)
        ws = [e for e in events.read(after=seq, types=["worker.status"]) if e.get("worker") == "w6-codex"]
        check(bool(st) and any(e.get("state") == "candidate" for e in ws),
              f"3 codex marked its own candidate; statusd emitted worker.status ({[e.get('state') for e in ws]})")
        cp = ccc("gate", "1", "w6-codex")
        check(cp.returncode == 0 and "PASS" in cp.stdout.splitlines()[0], "3 its candidate passes the gate")
        until(lambda: (herdr.by_name().get("w6-codex") or {}).get("agent_status") in ("idle", "done"), 120, 2)

        proc = team.agent_proc(pane) or {}
        sid = team.codex_session(proc.get("pid"))
        check(bool(sid), f"4 codex session id from the rollout file it has open: {sid}")
        if sid:
            team.exit_agent(pane, proc)
            herdr.pane_run(pane, f"codex resume {sid}")
            until(lambda: team.resume_id((team.agent_proc(pane) or {}).get("argv", [])) == sid, 30)
            until(lambda: herdr.by_pane().get(pane), 30)
            subprocess.run(["herdr", "agent", "rename", pane, "w6-codex"], capture_output=True, timeout=10)
            seq = events.last_seq()
            ccc("supervise", "--once", "--no-browser")
            new = until(lambda: team.agent_proc(pane) if "--dangerously-bypass-approvals-and-sandbox" in
                        (team.agent_proc(pane) or {}).get("argv", []) else None, 60) or {}
            ev = [e for e in events.read(after=seq, types=["health.restarted"]) if e.get("component") == "worker:w6-codex"]
            check(ev and ev[-1].get("reason") == "restored-without-flags" and team.resume_id(new.get("argv", [])) == sid
                  and str(new.get("unit")).startswith("ccc-agent-w6-codex-"),
                  f"4 bare `codex resume` repaired in the SAME pane: codex resume {sid} + flags, in its scope")
        cp = ccc("down", timeout=120)
        gone = until(lambda: herdr.tab_get(tab or "") is None, 20)
        check(cp.returncode == 0 and "/quit sent" in cp.stdout and gone, "5 down: /quit to codex, tab closed")
        tab = None if gone else tab
    finally:
        if tab and herdr.tab_get(tab):
            subprocess.run(["herdr", "tab", "close", tab], capture_output=True)
        for args in (["statusd", "--stop"], ["autopilot", "--stop"]):
            subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, timeout=60)
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nlive codex: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
