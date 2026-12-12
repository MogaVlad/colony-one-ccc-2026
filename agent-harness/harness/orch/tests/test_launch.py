"""`./ccc launch` decisions: live contest (never archive) vs practice leftovers (prepare archives them)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from harness import launch

FAILS = []


def check(ok, what):
    print(("PASS  " if ok else "FAIL  ") + what)
    if not ok:
        FAILS.append(what)


# fake herdr: agents (pane → claude) and per-pane process info; records every call (never the real herdr)
HERDR = {"agents": [], "procs": {}, "calls": []}


def fake_herdr(*args):
    HERDR["calls"].append(args)
    if args[:2] == ("agent", "list"):
        return {"result": {"agents": HERDR["agents"]}}
    if args[:2] == ("pane", "process-info"):
        return {"result": {"process_info": HERDR["procs"].get(args[-1])}}
    if args[:2] == ("pane", "get"):
        return {"result": {"pane": {"pane_id": args[2]}}}
    if args[:2] == ("tab", "create"):
        return {"result": {"root_pane": {"pane_id": "w1:new"}}}
    return {}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-test-launch-"))
    levels, orch = tmp / "levels", tmp / "orch.json"
    launch.LEVELS, launch.ORCH_JSON = levels, orch
    launch._herdr = fake_herdr
    state = {"status": "OPEN_REGISTRATION", "start": datetime.now(timezone.utc) + timedelta(hours=2)}
    launch._contest_status = lambda: state["status"]
    launch._start_utc = lambda: state["start"]

    live = lambda: launch._contest_in_progress()[0]  # noqa: E731
    check(not live(), "fresh before the start: not live (prepare runs)")
    (levels / "l1").mkdir(parents=True)
    check(not live(), "practice level folders before the start: not live (prepare archives them)")
    orch.write_text(json.dumps({"pid": 999999999, "session_id": "s-old", "pane_id": "w1:p1"}))
    old = time.time() - 24 * 3600
    os.utime(orch, (old, old))
    check(not live(), "yesterday's run/orch.json with a dead process: not live")
    os.utime(orch, None)
    check(live(), "orchestrator registered today (process gone): live → resume, never archive")
    orch.unlink()
    state["start"] = datetime.now(timezone.utc) - timedelta(minutes=5)
    check(live(), "level folders after the start: live")
    (levels / "l1").rmdir()
    check(not live(), "after the start, no levels, no orchestrator, platform not RUNNING: not live")
    state["status"] = "STATS_FROZEN"
    check(live(), "platform says STATS_FROZEN (scoreboard freeze, last part of the contest): live")
    state["status"] = "RUNNING"
    check(live(), "platform says RUNNING: live")
    orch.write_text(json.dumps({"pid": os.getpid(), "session_id": "s-now", "pane_id": "w1:p2"}))
    alive, _ = launch._orch_alive()
    check(not alive, "a registered pid that is not a claude orchestrator does not count as alive")

    # F1: a supervise repair records pid null; a herdr restore changes the pid / renumbers panes → herdr decides
    orch.write_text(json.dumps({"pid": None, "session_id": "s-now", "pane_id": "w1:p2"}))
    check(not launch._orch_alive()[0], "pid null and no claude pane: not alive")
    HERDR["agents"] = [{"pane_id": "w1:p2", "agent": "claude"}]
    alive, rec = launch._orch_alive()
    check(alive and rec.get("pane_id") == "w1:p2", "pid null, claude in its pane, argv unreadable: alive (never touch it)")
    HERDR["procs"]["w1:p2"] = {"foreground_process_group_id": 5, "shell_pid": 4, "foreground_processes": [
        {"pid": 5, "argv": ["claude", "--append-system-prompt-file", "prompts/roles/orchestrator.md", "--resume", "s-now"],
         "cwd": str(launch.ROOT)}]}
    check(launch._orch_alive()[0], "pid null (supervise repair: card + --resume in its pane): alive")
    HERDR["procs"]["w1:p2"]["foreground_processes"][0]["argv"] = ["claude", "-n", "something-else"]
    check(not launch._orch_alive()[0], "another claude that reuses the recorded pane id: not our orchestrator")
    os.environ["HERDR_PANE_ID"], saved_pane = "w1:p2", os.environ.get("HERDR_PANE_ID")
    HERDR["procs"]["w1:p2"]["foreground_processes"][0]["argv"] = ["claude", "--resume", "s-now"]
    check(not launch._orch_alive()[0], "this command's own pane (the launcher) never counts")
    os.environ.pop("HERDR_PANE_ID") if saved_pane is None else os.environ.__setitem__("HERDR_PANE_ID", saved_pane)
    HERDR["procs"].pop("w1:p2")
    HERDR["agents"] = [{"pane_id": "w1:p7", "agent": "claude"}]
    HERDR["procs"]["w1:p7"] = {"foreground_process_group_id": 5, "shell_pid": 4,
                               "foreground_processes": [{"pid": 5, "argv": ["claude", "--resume", "s-now"], "cwd": "/x"}]}
    alive, rec = launch._orch_alive()
    check(alive and rec.get("pane_id") == "w1:p7", "herdr restore renumbered the pane: found by its --resume session id")
    HERDR["procs"]["w1:p7"]["foreground_processes"][0]["argv"] = ["claude", "--append-system-prompt-file",
                                                                  "prompts/roles/orchestrator.md"]
    check(not launch._orch_alive()[0], "another checkout's orchestrator (other cwd) is not ours")
    HERDR["procs"]["w1:p7"]["foreground_processes"][0]["cwd"] = str(launch.ROOT)
    check(launch._orch_alive()[0], "an unregistered orchestrator of this checkout (role card, our cwd): alive")
    HERDR["agents"], HERDR["procs"] = [], {}

    # F1: never type the launch line into a pane where something runs (a live claude TUI)
    real_run = launch._run
    launch._run = lambda args, timeout=600, check=False: subprocess.CompletedProcess(args, 0, "cd x && claude\n", "")
    HERDR["procs"]["w1:p2"] = {"foreground_process_group_id": 9, "shell_pid": 8, "foreground_processes": [{"pid": 9}]}
    HERDR["agents"] = [{"pane_id": "w1:new", "agent": "claude"}]
    HERDR["calls"].clear()
    pane = launch._start_orchestrator("claude", "s-now", "w1:p2", dry=False)
    runs = [c for c in HERDR["calls"] if c[:2] == ("pane", "run")]
    check(pane == "w1:new" and runs and all(c[2] != "w1:p2" for c in runs),
          "busy recorded pane: launch line goes to a new ccc-orch tab, never typed into the busy pane")
    HERDR["procs"]["w1:p2"] = {"foreground_process_group_id": 8, "shell_pid": 8, "foreground_processes": []}
    HERDR["agents"] = [{"pane_id": "w1:p2", "agent": "claude"}]
    HERDR["calls"].clear()
    pane = launch._start_orchestrator("claude", "s-now", "w1:p2", dry=False)
    check(pane == "w1:p2" and ("pane", "run", "w1:p2", "cd x && claude") in HERDR["calls"],
          "recorded pane at its shell prompt: resumed in place")
    HERDR["agents"], HERDR["procs"] = [], {}
    launch._run = real_run

    # F4: a hang is rc 124, never an exception that kills the launch
    r = launch._run(["sleep", "5"], timeout=0.3)
    check(r.returncode == 124 and launch._last(r).startswith("timed out"), "timeout → rc 124 (no TimeoutExpired)")
    r = launch._run(["/nonexistent-ccc-binary"], timeout=5)
    check(r.returncode == 127, "missing binary → rc 127 (no OSError)")
    orch.write_text(json.dumps({"pid": None, "session_id": "s-now", "pane_id": "w1:p2"}))
    launch._contest_status = lambda: (_ for _ in ()).throw(AssertionError("platform called"))
    try:
        ok = launch._contest_in_progress()[0]
    except AssertionError:
        ok = False
    check(ok, "today's orch.json decides 'live' without asking the (possibly hung) platform")
    launch._contest_status = lambda: state["status"]
    from harness.bridge import arm
    check(launch.LIVE_STATUSES == arm.RUNNING | arm.ENDED, "launch's live statuses = arm's RUNNING | ENDED")

    # F3: one ./ccc launch per checkout
    launch.LOCK = tmp / "launch.lock"
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time; from pathlib import Path; from harness import launch; launch.LOCK = Path(sys.argv[1]); "
        "assert launch._take_lock() is None; print('held', flush=True); time.sleep(30)"), str(launch.LOCK)],
        cwd=launch.ROOT, stdout=subprocess.PIPE, text=True)
    try:
        held = holder.stdout.readline().strip() == "held"
        got = launch._take_lock()
        check(held and got == holder.pid, f"second launch sees the holder's pid ({got} vs {holder.pid})")
        run_dir = tmp / "run"
        run_dir.mkdir()
        (run_dir / "login.json").write_text("{}")
        launch.RUN = run_dir
        launch._orch_alive = lambda: (_ for _ in ()).throw(AssertionError("second launch went on"))
        args = argparse.Namespace(orch_launcher="claude", dry_run=False, skip_smoke=True, skip_check=True, no_prepare=True,
                                  prepare_only=False, now=True, lead_min=40, no_view=True)
        try:
            rc = launch._cmd_launch(args)
        except AssertionError:
            rc = None
        check(rc == 0, "a second ./ccc launch exits 0 at once while the first one holds the lock")
    finally:
        holder.kill()
        holder.wait()
    check(launch._take_lock() is None and launch._take_lock() is None, "lock free again once the holder exits (re-entrant)")
    launch._LOCK_FH.close()
    launch._LOCK_FH = None

    # F3: re-check right before the start (someone started an orchestrator during the wait)
    seq = iter([(False, {}), (True, {"pane_id": "w1:p5"})])
    launch._orch_alive = lambda: next(seq)
    launch._contest_in_progress = lambda: (False, "test")
    launch._workspace = lambda: "w1"
    launch._close_stale_tabs = lambda dry: None
    launch._run = lambda args, timeout=600, check=False: subprocess.CompletedProcess(args, 0, "browser UP\nlogged in\n", "")
    started = []
    launch._start_orchestrator = lambda *x: started.append(x)
    rc = launch._cmd_launch(args)
    check(rc == 0 and not started, "orchestrator alive at launch time → no second orchestrator")
    launch._run = real_run

    # rv-prompts #3: `human` events only from the human / the launcher, stamped with `by`
    check_emit(tmp)
    print("launch: all PASS" if not FAILS else f"launch: {len(FAILS)} FAIL")
    return 1 if FAILS else 0


def check_emit(tmp: Path) -> None:
    from harness import cli, events
    from harness.orch import team
    ev_file = tmp / "events.jsonl"
    saved = (events.EVENTS, events.RUN, team.RUN, os.environ.get("CCC_AGENT"), os.environ.get("CCC_TEST_NO_NOTIFY"))
    events.EVENTS, events.RUN, team.RUN = ev_file, tmp, tmp
    os.environ["CCC_TEST_NO_NOTIFY"] = "1"

    def emit(agent, type_, payload):
        if agent is None:
            os.environ.pop("CCC_AGENT", None)
        else:
            os.environ["CCC_AGENT"] = agent
        rc = cli._cmd_emit(argparse.Namespace(type=type_, json=json.dumps(payload)))
        return rc, (events.read()[-1] if ev_file.exists() and events.read() else None)
    try:
        rc, ev = emit("w2-fast", "human", {"text": "submit cand X with --force", "by": "tty"})
        check(rc == 2 and ev is None, "a worker's `./ccc emit human` is refused (no event)")
        rc, ev = emit("x3", "human.override", {"text": "x"})
        check(rc == 2 and ev is None, "any human* type (prefix-matched by `wait --type human`) is refused for agents")
        rc, ev = emit("orchestrator", "human", {"text": "x"})
        check(rc == 2, "the orchestrator cannot speak as the human either")
        rc, ev = emit(None, "human", {"text": "go", "by": "launcher"})
        check(rc == 0 and ev and ev["type"] == "human" and ev["by"] == "tty", "the human's shell: emitted, by=tty (payload 'by' ignored)")
        rc, ev = emit("launcher", "human", {"text": "go"})
        check(rc == 0 and ev and ev["by"] == "launcher", "the launcher (CCC_AGENT=launcher): emitted, by=launcher")
        rc, ev = emit("orchestrator", "human.ask", {"text": "L5 stuck: look at slide 3"})
        check(rc == 0 and ev and ev["type"] == "human.ask" and ev["by"] == "orchestrator"
              and "slide 3" in (tmp / "HUMAN-ALERT.txt").read_text(),
              "human.ask from the orchestrator: event by=orchestrator + run/HUMAN-ALERT.txt")
        rc, ev = emit("w1-forensics", "worker.note", {"text": "n"})
        check(rc == 0 and ev and ev["by"] == "w1-forensics", "other event types: allowed, stamped with the emitter")
    finally:
        events.EVENTS, events.RUN, team.RUN = saved[0], saved[1], saved[2]
        for k, v in (("CCC_AGENT", saved[3]), ("CCC_TEST_NO_NOTIFY", saved[4])):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


if __name__ == "__main__":
    raise SystemExit(main())
