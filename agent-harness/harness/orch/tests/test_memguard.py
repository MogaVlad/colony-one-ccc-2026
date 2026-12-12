"""Machine-wide memory guard with real scopes and small fake hogs under a FAKE MemAvailable (no memory pressure).

    .venv/bin/python -m harness.orch.tests.test_memguard   (also a step of ./ccc selftest --offline; SKIP w/o systemd)

Only scopes whose unit carries this run's tag are considered (CCC_MEMGUARD_ONLY), so nothing else on the machine (a live
rehearsal's agents) can be touched; herdr is faked (no real agent is prompted).
  ccc-agent-w2-fast-<tag>-*   agent 150 MB (--append-system-prompt-file: protected) + hog 100 MB
  ccc-agent-w5-judge-<tag>-*  agent 20 MB + "node" (MCP) 180 MB (protected) + hog 70 MB, which starts
  ccc-solve-<tag>-*           solver 90 MB (owner w5-judge through its parent: like ./ccc run from a worker)
  outside any scope           200 MB (never touched)
MemAvailable 8000M → nothing; 1000M → kill hog 100 → (rate limit 5 s) → solver 90 → hog 70 → nothing left: one warn.
Then the real supervise loop (guard thread, every 2 s) kills a new hog within seconds.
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

if __name__ == "__main__" and not os.environ.get("CCC_TEST_MG_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-mg-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_MG_TMP=tmp, CCC_CDP_PORT="9391", CCC_MEMGUARD_ONLY=f"-mg{os.getpid()}-")
    os.environ.pop("CCC_NO_SYSTEMD", None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_memguard"])

from harness import events  # noqa: E402
from harness.config import ROOT  # noqa: E402
from harness.orch import health, herdr, sysd  # noqa: E402

FAILS: list[str] = []
TMP = Path(os.environ.get("CCC_TEST_MG_TMP", "."))
TAG = os.environ.get("CCC_MEMGUARD_ONLY", "-mgX-").strip("-")
HOG = "import sys, time\ns = b'x' * (int(sys.argv[1]) << 20)\ntime.sleep(120)\n"


def check(cond, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return bool(cond)


def scope(unit: str, script: str) -> subprocess.Popen:
    return subprocess.Popen(["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", "--", "bash", "-c", script],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def pids_of(name: str, hog: Path) -> list[int]:
    """The hog processes (python or 'node', never the bash parent) whose argv holds hog.py and `name`."""
    out = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                argv = [x for x in (d / "cmdline").read_bytes().decode("utf-8", "replace").split("\0") if x]
            except OSError:
                continue
            if argv and Path(argv[0]).name != "bash" and str(hog) in argv and name in argv:
                out.append(int(d.name))
    return out


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


def main() -> int:
    if not sysd.scope_ok():
        print("SKIP  systemd-run --user --scope not available here")
        print("\nmemguard: all PASS (skipped)")
        return 0
    hog = TMP / "hog.py"
    hog.write_text(HOG)
    h = f"python3 {hog}"
    ms = sysd.unit_stamp()
    procs = [
        scope(f"ccc-agent-w2-fast-{TAG}-{ms}",
              f"{h} 150 A-agent --append-system-prompt-file prompts/roles/w2-fast.md & {h} 100 A-hog & wait"),
        scope(f"ccc-agent-w5-judge-{TAG}-{ms}",
              f"{h} 20 B-agent --append-system-prompt-file prompts/roles/w5-judge.md & (exec -a node {h} 180 B-node) & "
              f"{h} 70 B-hog & systemd-run --user --scope --quiet --unit=ccc-solve-{TAG}-{ms} -- {h} 90 S-solver & wait"),
    ]
    outside = subprocess.Popen([sys.executable, str(hog), "200", "O-outside"])
    try:
        names = ["A-agent", "A-hog", "B-agent", "B-node", "B-hog", "S-solver", "O-outside"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not all(pids_of(n, hog) for n in names):
            time.sleep(0.2)
        pid = {n: (pids_of(n, hog) or [0])[0] for n in names}
        need = {"A-agent": 150, "A-hog": 100, "B-agent": 20, "B-node": 180, "B-hog": 70, "S-solver": 90, "O-outside": 200}
        while time.monotonic() < deadline and any(sysd.rss_bytes(pid[n]) < (need[n] - 5) << 20 for n in names):
            time.sleep(0.2)
        check(all(pid.values()), f"setup: test processes up in their scopes {pid}")

        g = health.MemGuard()
        cands = g.candidates()
        if not check(cands and all(TAG in u for _, _, u in cands),
                     f"safety: every candidate is in this run's scopes ({sorted({u for _, _, u in cands})})"):
            return 1
        check({p for _, p, _ in cands} == {pid["A-hog"], pid["B-hog"], pid["S-solver"]},
              "candidates: hogs and the solver only (agents, the MCP 'node', small shells, outside: never)")

        told: list[tuple[str, str]] = []
        herdr.available = lambda: True
        herdr.pane_ids = lambda: ["wT:pA", "wT:pB"]
        herdr.process_info = lambda p: {"foreground_process_group_id": pid["A-agent"] if p == "wT:pA" else pid["B-agent"]}
        herdr.prompt = lambda target, text: told.append((target, text))

        os.environ["CCC_MEMGUARD_AVAILABLE"] = "8000M"
        check(g.check(now=100.0) is None and all(alive(p) for p in pid.values()), "8000M available: nothing killed")
        os.environ["CCC_MEMGUARD_AVAILABLE"] = "1000M"
        seq = events.last_seq()
        e1 = g.check(now=100.0) or {}
        time.sleep(0.3)
        check(e1.get("pid") == pid["A-hog"] and not alive(pid["A-hog"]) and e1.get("owner") == "w2-fast"
              and e1.get("scope", "").startswith("ccc-agent-w2-fast-") and "A-hog" in e1.get("cmd", "")
              and e1.get("rss_mb", 0) >= 95, f"1000M: killed the largest solver/experiment, A's hog ({e1.get('rss_mb')} MB)")
        ev = [e for e in events.read(after=seq, types=["health.memguard"])]
        check(ev and {"pid", "rss", "scope", "cmd"} <= set(ev[-1]), "event health.memguard {pid, rss, scope, cmd, owner}")
        check(told and told[0][0] == "wT:pA" and told[0][1].startswith("Your process ")
              and "was killed by the memory guard (machine low on memory): use less memory." in told[0][1],
              f"owner told in its own pane (found by its claude pid): {told[:1]}")
        check(g.check(now=104.0) is None and alive(pid["S-solver"]) and alive(pid["B-hog"]),
              "rate limit: no second kill within 5 s")
        e2 = g.check(now=105.5) or {}
        time.sleep(0.3)
        check(e2.get("pid") == pid["S-solver"] and not alive(pid["S-solver"]) and e2.get("owner") == "w5-judge"
              and e2.get("scope", "").startswith("ccc-solve-") and told[-1][0] == "wT:pB",
              "next: the ccc-solve solver; owner w5-judge through its parent chain, told in its pane")
        e3 = g.check(now=111.0) or {}
        time.sleep(0.3)
        check(e3.get("pid") == pid["B-hog"] and not alive(pid["B-hog"]), "next: B's hog")
        seq = events.last_seq()
        check(g.check(now=117.0) is None and g.check(now=118.0) is None, "nothing killable left: no kill")
        warns = [e for e in events.read(after=seq, types=["health.warn"]) if e.get("component") == "memguard"]
        check(len(warns) == 1, "...one health.warn memguard (not one per check)")
        check(all(alive(pid[n]) for n in ("A-agent", "B-agent", "B-node", "O-outside")),
              "agents, the MCP node and the process outside our scopes all survived")

        # the real supervise loop: guard thread every 2 s
        os.environ["CCC_MEMGUARD_AVAILABLE"] = "1000M"
        sv = subprocess.Popen([sys.executable, "-m", "harness.cli", "supervise", "--foreground", "--no-browser",
                               "--no-workers"], cwd=ROOT, env={**os.environ, "CCC_NO_HERDR": "1"},
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        seq = events.last_seq()
        procs.append(scope(f"ccc-agent-w3-model-{TAG}-{sysd.unit_stamp()}", f"{h} 100 C-hog & wait"))
        t0 = time.monotonic()
        got = None
        while time.monotonic() - t0 < 15 and not got:
            got = next((e for e in events.read(after=seq, types=["health.memguard"]) if "C-hog" in e.get("cmd", "")), None)
            time.sleep(0.3)
        sv.send_signal(signal.SIGTERM)
        out = sv.communicate(timeout=30)[0]
        check(bool(got) and got.get("owner") == "w3-model" and time.monotonic() - t0 < 15,
              f"supervise loop: a new hog killed within {time.monotonic() - t0:.1f} s (guard thread)")
        check("memory guard every 2 s below 2500M" in out, "supervise announces the guard (threshold from [limits])")
    finally:
        for p in procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        for n in ("A-agent", "B-agent", "B-node", "B-hog", "S-solver", "A-hog", "C-hog"):
            for q in pids_of(n, hog):
                try:
                    os.kill(q, signal.SIGKILL)
                except OSError:
                    pass
        outside.kill()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\nmemguard: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
