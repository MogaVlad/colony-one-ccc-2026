"""Live memory containment + restore repair with real herdr panes and fake agents (no real usage, tiny caps).

    .venv/bin/python -m harness.orch.tests.live_mem       (inside herdr; temp run dir, own tab, worker_mem 512M, swap 0)

1 `./ccc up --only w2-fast,w5-judge --launcher fake_agent.sh` → each agent in its own ccc-agent-<name>-<ms> scope
  (MemoryMax 512M, MemorySwapMax 0, OOMPolicy=continue); statusd as the user service ccc-statusd-<hash>
2 a 1 GB allocation inside w2-fast's scope is OOM-killed ALONE: the fake agent, its pane, w5-judge and herdr survive;
  the scope keeps running; memory.events counts the kill; a 100 MB allocation still works
3 `./ccc supervise` = user service ccc-supervise-<hash> outside herdr that still reaches herdr; --stop stops it
4 herdr's session restore simulated: w2-fast's pane runs a bare `fake_agent.sh --resume sess-live-1` (no CCC_AGENT, no
  role card, no scope) → `./ccc supervise --once` relaunches it in the SAME pane with its flags + --resume sess-live-1,
  health.restarted {reason: restored-without-flags}
5 `./ccc down` → tab closed, statusd unit stopped
"""
from __future__ import annotations

import json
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

if __name__ == "__main__" and not os.environ.get("CCC_TEST_LIVE_MEM_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-live-mem-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_CDP_PORT="9394", CCC_SUPERVISE_CHILD="1", CCC_TEST_LIVE_MEM_TMP=tmp,
                      CCC_LIMIT_WORKER_MEM="512M", CCC_LIMIT_SWAP_MAX="0",
                      CCC_MEMGUARD_ONLY="-live-mem-no-such-scope-")  # its supervise's guard must never touch others'
                                                                       # scopes (a live rehearsal may be running)
    for k in ("CCC_NO_HERDR", "CCC_NO_SYSTEMD"):
        os.environ.pop(k, None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.live_mem"])

from harness import events  # noqa: E402
from harness.config import RUN  # noqa: E402
from harness.orch import sysd, team  # noqa: E402
from harness.orch.common import read_json  # noqa: E402

FAILS: list[str] = []
TMP = Path(os.environ.get("CCC_TEST_LIVE_MEM_TMP", "."))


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
        return {"raw": r.stdout}


def ccc(*args: str, timeout: float = 180) -> subprocess.CompletedProcess:
    cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    print("  $ ./ccc " + " ".join(args) + "\n    " + (cp.stdout + cp.stderr).strip()[-1200:].replace("\n", "\n    "),
          flush=True)
    return cp


def agents() -> dict[str, dict]:
    return {a["name"]: a for a in h("agent", "list").get("agents", []) if a.get("name")}


def until(fn, timeout: float = 20, step: float = 0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def type_line(pane: str, text: str) -> None:
    subprocess.run(["herdr", "pane", "send-text", pane, text], capture_output=True, timeout=10)
    subprocess.run(["herdr", "pane", "send-keys", pane, "enter"], capture_output=True, timeout=10)


def screen(pane: str) -> str:
    r = subprocess.run(["herdr", "pane", "read", pane, "--source", "recent-unwrapped"], capture_output=True, text=True,
                       timeout=10)
    return r.stdout


def show(unit: str, *props: str) -> dict:
    out = subprocess.run(["systemctl", "--user", "show", unit, *[f"-p{p}" for p in props]], capture_output=True,
                         text=True, timeout=10).stdout
    return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)


def oom_kills(pid: int) -> int:
    cg = Path(f"/proc/{pid}/cgroup").read_text().strip().split("::", 1)[-1]
    ev = Path(f"/sys/fs/cgroup{cg}/memory.events").read_text()
    return int(next(ln.split()[1] for ln in ev.splitlines() if ln.startswith("oom_kill ")))


def taken_elsewhere() -> list[str]:
    """Test names held by another checkout's team (a live rehearsal): herdr names are global, so skip, never clash."""
    from harness.orch import team
    return [n for n, a in agents().items() if n in ("w2-fast", "w5-judge") and team.foreign_cwd(a["pane_id"])]


def main() -> int:
    if taken_elsewhere():
        print(f"SKIP  agent names {taken_elsewhere()} are in use by another team (herdr names are global)")
        shutil.rmtree(TMP, ignore_errors=True)
        return 0
    if os.environ.get("HERDR_ENV") != "1" or not shutil.which("herdr") or not sysd.scope_ok():
        print("SKIP  needs herdr and systemd --user scopes")
        return 0
    tab = None
    try:
        cp = ccc("up", "--only", "w2-fast,w5-judge", "--no-pilot", "--launcher", str(FAKE))
        tm, panes = read_json(team.TEAM, {}) or {}, read_json(team.PANES, {}) or {}
        tab = tm.get("tab")
        live = until(lambda: agents() if {"w2-fast", "w5-judge"} <= set(agents()) else None) or {}
        if not check(cp.returncode == 0 and tm.get("scoped") and {"w2-fast", "w5-judge"} <= set(live),
                     f"1 up: fake agents named in tab {tab}, team scoped"):
            return 1
        p2, p5 = panes["w2-fast"], panes["w5-judge"]
        proc = team.agent_proc(p2)
        unit = proc.get("unit") or ""
        props = show(unit, "MemoryMax", "MemorySwapMax", "OOMPolicy", "ActiveState")
        check(unit.startswith("ccc-agent-w2-fast-") and (proc.get("env") or {}).get("CCC_AGENT") == "w2-fast"
              and props.get("MemoryMax") == str(512 * 2**20) and props.get("MemorySwapMax") == "0"
              and props.get("OOMPolicy") == "continue", f"1 w2-fast runs in {unit} {props}")
        check(team.launch_problems("w2-fast", proc) == [], "1 supervise's launch check passes a proper launch")
        sd_unit = sysd.service_name("ccc-statusd")
        check(sysd.is_active(sd_unit) and sysd.unit_of_pid(team.read_pid()) == f"{sd_unit}.service",
              f"1 statusd runs as the user service {sd_unit} (outside herdr)")

        before = oom_kills(proc["pid"])
        type_line(p2, "!hog 1024")
        got = until(lambda: "hog 1024 rc=" in screen(p2), 40)
        txt = screen(p2)
        rc = txt.rsplit("hog 1024 rc=", 1)[-1].split()[0] if got else "?"
        live = agents()
        check(rc == "137", f"2 a 1 GB allocation in w2-fast's 512M scope was killed (rc={rc})")
        alive = True
        try:
            os.kill(proc["pid"], 0)
        except OSError:
            alive = False
        check(alive and live.get("w2-fast", {}).get("pane_id") == p2 and live.get("w5-judge", {}).get("pane_id") == p5
              and bool(h("agent", "list").get("agents")) and sysd.is_active(unit),
              "2 ...ALONE: the fake agent, its pane, w5-judge, herdr and the scope survive")
        check(oom_kills(proc["pid"]) > before, f"2 memory.events oom_kill counted in {unit}")
        type_line(p2, "!hog 100")
        until(lambda: "hog 100 rc=" in screen(p2), 30)
        check("hog 100 rc=0" in screen(p2), "2 a 100 MB allocation in the same scope still works")

        cp = ccc("supervise")
        sv_unit = sysd.service_name("ccc-supervise")
        st = until(lambda: ((read_json(RUN / "supervise-state.json", {}) or {}).get("status") or {})
                   .get("worker:w2-fast") == "ok", 30)
        check(sysd.is_active(sv_unit) and bool(st) and f"unit {sv_unit}" in cp.stdout,
              f"3 supervise runs as the user service {sv_unit} and reaches herdr from outside it")
        cp = ccc("supervise", "--stop")
        check(not sysd.is_active(sv_unit), "3 supervise --stop stops the unit")

        os.killpg(team.agent_proc(p2)["pgid"], signal.SIGTERM)
        until(lambda: herdr_idle(p2), 15)
        type_line(p2, f"bash {FAKE} --resume sess-live-1")
        until(lambda: (team.agent_proc(p2) or {}).get("argv", [])[-1:] == ["sess-live-1"], 15)
        subprocess.run(["herdr", "agent", "rename", p2, "w2-fast"], capture_output=True, timeout=10)
        bare = team.agent_proc(p2) or {}
        check(team.launch_problems("w2-fast", bare) != [], f"4 bare restore detected: {team.launch_problems('w2-fast', bare)}")
        seq = events.last_seq()
        ccc("supervise", "--once", "--no-browser", timeout=200)
        new = until(lambda: team.agent_proc(p2) if "--append-system-prompt-file" in
                    (team.agent_proc(p2) or {}).get("argv", []) else None, 30) or {}
        ev = [e for e in events.read(after=seq, types=["health.restarted"]) if e.get("component") == "worker:w2-fast"]
        check(ev and ev[-1].get("reason") == "restored-without-flags", f"4 health.restarted {ev[-1:] and ev[-1].get('detail')}")
        check(new.get("argv", [])[-2:] == ["--resume", "sess-live-1"] and "prompts/roles/w2-fast.md" in new.get("argv", [])
              and (new.get("env") or {}).get("CCC_AGENT") == "w2-fast"
              and str(new.get("unit")).startswith("ccc-agent-w2-fast-") and agents().get("w2-fast", {}).get("pane_id") == p2,
              f"4 relaunched in the SAME pane {p2} with its flags, scope and --resume sess-live-1")

        cp = ccc("down", timeout=120)
        gone = until(lambda: h("tab", "get", tab) == {}, 10)
        check(cp.returncode == 0 and gone and not sysd.is_active(sd_unit), "5 down: tab closed, statusd unit stopped")
    finally:
        if tab and h("tab", "get", tab):
            subprocess.run(["herdr", "tab", "close", tab], capture_output=True)
        subprocess.run([str(ROOT / "ccc"), "supervise", "--stop"], cwd=ROOT, capture_output=True, timeout=60)
        subprocess.run([str(ROOT / "ccc"), "statusd", "--stop"], cwd=ROOT, capture_output=True, timeout=60)
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nlive mem: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


def herdr_idle(pane: str) -> bool:
    from harness.orch import herdr
    return bool(herdr.shell_idle(pane))


if __name__ == "__main__":
    sys.exit(main())
