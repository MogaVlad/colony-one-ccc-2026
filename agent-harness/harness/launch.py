"""`./ccc launch`: get the whole contest system running with one command (for the human or a fresh Claude).

Safe to run again at any time:
  - before the contest: browser + login → morning check → prepare (archive practice state) → wait until the launch
    time → orchestrator in its own herdr tab (memory-capped scope) → live view;
  - once the contest system is live (orchestrator registered, or the contest RUNNING, or levels/ in use): it never
    archives anything; it only reports, and resumes the orchestrator if its process died.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import LEVELS, ROOT, RUN, cfg

CCC = str(ROOT / "ccc")
ORCH_JSON = RUN / "orch.json"
TAB_LABEL = "ccc-orch"


def _say(msg: str) -> None:
    print(f"[launch {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _run(args: list[str], timeout: float = 600, check: bool = False) -> subprocess.CompletedProcess:
    """Never raises on a hang: a timeout is rc 124 (a slow platform at 15:20 must not kill the launch)."""
    try:
        r = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        _say(f"WARN: {' '.join(Path(x).name if i == 0 else x for i, x in enumerate(args[:3]))} timed out after "
             f"{timeout:.0f} s")
        r = subprocess.CompletedProcess(args, 124, out, f"timed out after {timeout:.0f} s")
    except OSError as exc:
        r = subprocess.CompletedProcess(args, 127, "", repr(exc))
    if check and r.returncode != 0:
        raise SystemExit(f"launch: {' '.join(args)} failed (rc {r.returncode}):\n{(r.stdout + r.stderr)[-2000:]}")
    return r


def _last(r: subprocess.CompletedProcess) -> str:
    lines = (r.stdout.strip() or r.stderr.strip()).splitlines()
    return lines[-1] if lines else "?"


def _herdr(*args: str) -> dict:
    r = _run(["herdr", *args], timeout=60)
    try:
        return json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def _mem_available_gb() -> float:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1048576
    return 0.0


def _pane_info(pane: str) -> dict:
    """herdr's process info for a pane: {foreground_process_group_id, shell_pid, foreground_processes: [...]}."""
    return (_herdr("pane", "process-info", "--pane", pane).get("result") or {}).get("process_info") or {}


def _shell_idle(pane: str) -> bool:
    """True only when herdr says the pane's shell is at its prompt (safe to type a command); unknown = False."""
    info = _pane_info(pane)
    fg, sh = info.get("foreground_process_group_id"), info.get("shell_pid")
    return fg is not None and fg == sh


def _orch_pane(rec: dict) -> str | None:
    """The pane that hosts our orchestrator per herdr (a supervise repair records pid null; a herdr restore changes the
    pid and may renumber panes): a claude pane whose process resumes its session id or runs the orchestrator card from
    this checkout; the recorded pane also counts when herdr cannot read its argv (unknown → never type into it).
    Never this command's own pane (pane ids are small numbers: a new pane may reuse yesterday's id)."""
    mine = os.environ.get("HERDR_PANE_ID")
    agents = [a for a in (_herdr("agent", "list").get("result") or {}).get("agents", [])
              if a.get("agent") == "claude" and a.get("pane_id") and a.get("pane_id") != mine]
    agents.sort(key=lambda a: a["pane_id"] != rec.get("pane_id"))  # the recorded pane first
    sid = str(rec.get("session_id") or "")
    for a in agents:
        procs = _pane_info(a["pane_id"]).get("foreground_processes") or []
        if not any(p.get("argv") for p in procs):
            if a["pane_id"] == rec.get("pane_id"):
                return a["pane_id"]
            continue
        for p in procs:
            argv = " ".join(p.get("argv") or [])
            if (sid and sid in argv) or ("orchestrator.md" in argv and p.get("cwd")
                                         and Path(p["cwd"]).resolve() == ROOT.resolve()):
                return a["pane_id"]
    return None


def _orch_alive() -> tuple[bool, dict]:
    """(alive, record) for the orchestrator: its registered claude pid, or herdr shows it in a pane (_orch_pane;
    rec gets "pane_id" of that pane)."""
    try:
        rec = json.loads(ORCH_JSON.read_text())
    except (OSError, json.JSONDecodeError):
        rec = {}
    pid = rec.get("pid")
    sid = str(rec.get("session_id") or "")
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace") if pid else ""
    except OSError:
        argv = ""
    if argv and ("orchestrator.md" in argv or (sid and sid in argv)):
        return True, rec
    pane = _orch_pane(rec)
    if pane:
        return True, {**rec, "pane_id": pane}
    return False, rec


def _smoke(launcher: str) -> tuple[bool, str]:
    """One tiny real call with the flags every agent uses (role card, deny list, model, effort): proves the CLI still
    accepts them after an overnight auto-update and that Claude answers (not on a usage limit)."""
    cmd = [*shlex.split(launcher), "-p", "--model", "opus", "--effort", "low", "--disallowedTools",
           "AskUserQuestion,EnterPlanMode,ExitPlanMode", "--append-system-prompt-file", "prompts/roles/explorer.md",
           "Reply with exactly the word OK and nothing else."]
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"{exc!r}"[:200]
    ok = r.returncode == 0 and r.stdout.strip().strip(".").upper() == "OK"
    return ok, " ".join((r.stdout + r.stderr).split())[-200:]


# arm.py's RUNNING | ENDED (kept literal: importing arm pulls in playwright)
LIVE_STATUSES = {"RUNNING", "STATS_FROZEN", "STARTED", "ONGOING", "ACTIVE", "IN_PROGRESS", "LIVE", "OPEN",
                 "FINISHED", "ENDED", "CLOSED", "OVER", "COMPLETED"}


def _contest_status() -> str:
    m = re.search(r"'status': '([A-Z_]+)'", _run([CCC, "contest", "status"], timeout=120).stdout)
    return m.group(1) if m else "UNKNOWN"


def _start_utc() -> datetime:
    return datetime.fromisoformat(cfg()["contest"]["start_utc"].replace("Z", "+00:00"))


def _contest_in_progress() -> tuple[bool, str]:
    """Live = must never be archived. Leftovers from before today's run (practice levels, an old run/orch.json) are not:
    the contest cannot have levels before its start, and today's orchestrator registers at most a few hours before it."""
    alive, rec = _orch_alive()
    if alive:
        return True, "orchestrator running"
    # local evidence first: the platform call can hang exactly when things are broken
    now, start = datetime.now(timezone.utc), _start_utc()
    if rec and ORCH_JSON.exists() and ORCH_JSON.stat().st_mtime >= (start - timedelta(hours=3)).timestamp():
        return True, "orchestrator registered for this contest (its process is gone)"
    if now >= start and LEVELS.exists() and any(p.is_dir() for p in LEVELS.glob("l*")):
        return True, f"{LEVELS} has level folders and the contest has started"
    st = _contest_status()
    if st in LIVE_STATUSES:  # STATS_FROZEN: the scoreboard freeze, still live
        return True, f"contest status {st}"
    return False, f"contest status {st}, no live orchestrator; leftovers (if any) are practice → prepare archives them"


def _launch_time(now: datetime, lead_min: int) -> datetime:
    return max(now, _start_utc() - timedelta(minutes=lead_min))


STALE_TABS = ("ccc-workers", "ccc-orch", "ccc-build", "ccc-review")  # our own tabs only; never the human's


def _workspace() -> str | None:
    """This pane's herdr workspace, else the focused one of the running herdr server (Claude opened outside herdr)."""
    if os.environ.get("HERDR_WORKSPACE_ID"):
        return os.environ["HERDR_WORKSPACE_ID"]
    wss = (_herdr("workspace", "list").get("result") or {}).get("workspaces", [])
    ws = next((w for w in wss if w.get("focused")), wss[0] if wss else None)
    return (ws or {}).get("workspace_id")


def _close_stale_tabs(dry: bool) -> None:
    """Clean start: tabs herdr restored from an earlier run (yesterday's workers/orchestrator/builders) go away, so no
    old session is mistaken for today's team. Never the tab this command runs in."""
    mine = os.environ.get("HERDR_TAB_ID")
    for t in (_herdr("tab", "list").get("result") or {}).get("tabs", []):
        if t.get("label") in STALE_TABS and t.get("tab_id") != mine:
            _say(f"closing stale tab {t['label']} ({t['tab_id']}) from an earlier run (clean start)")
            if not dry:
                _herdr("tab", "close", t["tab_id"])


def _ensure_claude_trust() -> list[str]:
    """Claude Code asks "trust this folder?" the first time it opens a checkout; the orchestrator's pane
    then blocks before cold-start step 0 and nothing notices (school run 2026-10-23: launch said "done", the
    smoke check runs headless and skips the dialog). Pre-accept it for this checkout."""
    done = []
    for f in [Path.home() / ".claude.json"]:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        e = d.setdefault("projects", {}).setdefault(str(ROOT.resolve()), {})
        if e.get("hasTrustDialogAccepted"):
            continue
        e["hasTrustDialogAccepted"] = True
        tmp = f.with_name(f.name + ".ccc-tmp")
        tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
        os.chmod(tmp, f.stat().st_mode & 0o777)
        os.replace(tmp, f)
        done.append(str(f))
    return done


def _await_orch_registered(pane: str | None, since: float, timeout_s: float = 240) -> bool:
    """Cold-start step 0 (./ccc orch-register) writes run/orch.json within ~1 min. A pane stuck at a dialog
    (trust prompt, a new consent screen after a CLI update) never does: alert the human instead of saying "done"."""
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            rec = json.loads(ORCH_JSON.read_text())
            ts = datetime.fromisoformat(str(rec.get("registered_at", "")).replace("Z", "+00:00")).timestamp()
            if ts >= since - 5:
                return True
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        time.sleep(5)
    screen = ""
    if pane:
        r = _run(["herdr", "pane", "read", pane, "--source", "recent-unwrapped", "--lines", "30"], timeout=30)
        screen = " | ".join(x.strip() for x in (r.stdout or "").splitlines() if x.strip())[-600:]
    text = (f"launch: the orchestrator (pane {pane}) has not registered {int(timeout_s)} s after its start: it is "
            f"probably stuck at a dialog. Open the ccc-orch tab and answer it. Screen: {screen}")
    _say("WARN: " + text)
    try:
        from . import events
        from .orch.team import alert_human
        events.emit("human.ask", text=text[:900], by="launch")
        alert_human("CCC: orchestrator stuck at start", text[:300])
    except Exception as exc:  # noqa: BLE001 — the WARN above is already printed
        _say(f"WARN: human alert not shown: {exc!r}")
    return False


def _start_orchestrator(launcher: str, resume: str | None, pane: str | None, dry: bool) -> str | None:
    cmd = [CCC, "orch-cmd", "--launcher", launcher] + (["--resume", resume] if resume else [])
    line = _run(cmd, check=True).stdout.strip().splitlines()[-1]
    if dry:
        _say(f"would run in a herdr pane: {line}")
        return None
    if pane and not (_herdr("pane", "get", pane).get("result") or {}).get("pane"):
        _say(f"pane {pane} no longer exists → new {TAB_LABEL} tab")
        pane = None
    if pane and not _shell_idle(pane):  # never type a command into a running program (a live claude TUI)
        _say(f"pane {pane} is not at a shell prompt (something runs there) → not typing into it; new {TAB_LABEL} tab")
        pane = None
    if not pane:
        ws = _workspace()
        if not ws:
            raise SystemExit("launch: herdr is not running: open a terminal, run `herdr`, then re-run ./ccc launch")
        tab = _herdr("tab", "create", "--workspace", ws, "--cwd", str(ROOT), "--label", TAB_LABEL, "--no-focus")
        pane = (tab.get("result") or {}).get("root_pane", {}).get("pane_id")
        if not pane:
            raise SystemExit(f"launch: could not create the {TAB_LABEL} tab: {tab}")
    _herdr("pane", "run", pane, line)
    for _ in range(60):
        agents = (_herdr("agent", "list").get("result") or {}).get("agents", [])
        if any(a.get("pane_id") == pane and a.get("agent") == "claude" for a in agents):
            _herdr("agent", "rename", pane, "orch")
            return pane
        time.sleep(2)
    _say(f"WARN: no claude agent seen in pane {pane} after 2 min: look at that pane")
    return pane


def _pick_launcher(launcher: str, strict: bool) -> str:
    """Smoke-test the launcher. No answer: strict (clean start) → stop and tell the human; otherwise WARN, carry on."""
    ok, out = _smoke(launcher)
    _say(f"{launcher}: " + ("OK (CLI flags accepted, Claude answers)" if ok else f"NOT OK: {out}"))
    if not ok and strict:
        raise SystemExit("launch: Claude does not answer: usage limit or CLI change. Tell the human")
    if not ok:
        _say("WARN: Claude does not answer right now: starting anyway; tell the human")
    return launcher


# one ./ccc launch per checkout (two waiters would start two orchestrators); outside run/, which prepare archives
LOCK = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()) / (
    "ccc-launch-" + hashlib.sha1(str(ROOT.resolve()).encode()).hexdigest()[:8] + ".lock")
_LOCK_FH = None


def _take_lock() -> int | None:
    """None = this process now holds the launch lock (until it exits); else the holder's pid (0 = unknown)."""
    global _LOCK_FH
    if _LOCK_FH is not None:
        return None
    fh = open(LOCK, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.seek(0)
        txt = fh.read().strip()
        fh.close()
        return int(txt) if txt.isdigit() else 0
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    _LOCK_FH = fh
    return None


def _cmd_launch(a) -> int:
    launcher = a.orch_launcher or cfg().get("orchestrator", {}).get("launcher", "claude")
    dry = a.dry_run

    # 0. preflight
    if os.environ.get("HERDR_ENV") != "1" and not dry:
        _say("WARN: HERDR_ENV is not 1: run ./ccc launch from a herdr pane so the agents get panes")
    if not (RUN / "login.json").exists():
        raise SystemExit("launch: run/login.json missing (contest credentials): create it first ({\"username\", \"password\"}, chmod 600)")
    mem = _mem_available_gb()
    _say(f"memory available: {mem:.1f} GB" + ("" if mem >= 20 else "  ← WARN: close heavy apps (want ≥ 20 GB)"))

    if not dry:
        holder = _take_lock()
        if holder is not None:
            _say(f"another ./ccc launch is already running for this checkout (pid {holder or '?'}): it does the launch, "
                 f"nothing to do here. To change its flags: kill {holder or '<pid>'}, then re-run.")
            return 0

    alive, rec = _orch_alive()
    in_progress, why = (True, "orchestrator running") if alive else _contest_in_progress()
    if not dry and not a.skip_smoke and not alive:
        launcher = _pick_launcher(launcher, strict=not in_progress)
    smoked_at = time.time()
    if in_progress:
        _say(f"contest system already live ({why}): no prepare, no archive")
        if alive:
            _say(f"orchestrator is running (pane {rec.get('pane_id')}, session {rec.get('session_id')}). Nothing to launch.")
        elif rec:
            _say("orchestrator registered but its process is gone → resuming it in its pane")
            _start_orchestrator(launcher, rec.get("session_id"), rec.get("pane_id"), dry)
        else:
            _say("no orchestrator registered → starting one (it catches up from the event log)")
            _start_orchestrator(launcher, None, None, dry)
        if not a.no_view and not dry:
            _run([CCC, "browser", "view"], timeout=120)
        print(_run([CCC, "status"], timeout=120).stdout[-2500:])
        return 0

    # 1. clean start: herdr up, no leftovers from earlier runs; browser + login
    if not _workspace():
        raise SystemExit("launch: herdr is not running: open a terminal, run `herdr`, open Claude in a herdr pane, retry")
    _close_stale_tabs(dry)
    if "browser UP" not in _run([CCC, "browser", "status"], timeout=60).stdout:
        _say("contest browser down → ./ccc browser start")
        if not dry:
            _run([CCC, "browser", "start"], timeout=180, check=True)
    if not dry:
        _say("login: " + _last(_run([CCC, "browser", "login", "--auto", "--no-reload"], timeout=180)))

    # 2. morning check (read-only platform probe)
    check_log = None
    if not a.skip_check:
        _say("morning check (read-only platform probe) …")
        r = _run([str(ROOT / "scripts/morning-check.sh")], timeout=600) if not dry else None
        if r is not None:
            ok = "MORNING CHECK: OK" in r.stdout
            _say("morning check: " + ("OK" if ok else "NOT OK, see run/launch-morning-check.log; the orchestrator's pilot will handle capability failures"))
            check_log = r.stdout + r.stderr  # written after prepare (which archives run/)

    # 3. prepare (archive practice state, tidy the browser)
    if not a.no_prepare:
        _say("prepare-contest (archive practice state, keep login, one browser tab) …")
        if not dry:
            r = _run([str(ROOT / "scripts/prepare-contest.sh")], timeout=600)
            (RUN / "launch-prepare.log").write_text(r.stdout + r.stderr)
    if check_log is not None:
        RUN.mkdir(parents=True, exist_ok=True)
        (RUN / "launch-morning-check.log").write_text(check_log)

    if a.prepare_only:
        at = _launch_time(datetime.now(timezone.utc), a.lead_min)
        _say(f"prepared (browser, login, check, archive). Not launching (--prepare-only): run ./ccc launch again; it "
             f"starts the team at {at.astimezone().strftime('%a %H:%M')} local")
        return 0

    # 4. wait until the launch time
    now = datetime.now(timezone.utc)
    at = now if a.now else _launch_time(now, a.lead_min)
    if at > now:
        _say(f"waiting until {at.astimezone().strftime('%H:%M')} local ({a.lead_min} min before the start) to launch the team "
             "(Ctrl-C and re-run with --now to launch earlier)")
        while not dry and datetime.now(timezone.utc) < at:
            time.sleep(min(60, max(1, (at - datetime.now(timezone.utc)).total_seconds())))

    # 5. orchestrator (it runs doctor → ./ccc up → contest arm by itself); the login may be hours old by now
    if not dry:  # advisory: a slow login page at 15:20 must not stop the launch (the orchestrator's doctor re-checks)
        _say("login before launch: " + _last(_run([CCC, "browser", "login", "--auto", "--no-reload"], timeout=180)))
    if not dry and not a.skip_smoke and time.time() - smoked_at > 1800:  # hours-old check → again
        launcher = _pick_launcher(launcher, strict=False)
    alive, rec = _orch_alive()  # re-check after the wait: someone may have started one meanwhile
    if alive:
        _say(f"an orchestrator is already running (pane {rec.get('pane_id')}): not starting a second one")
        pane = rec.get("pane_id")
    else:
        for f in ([] if dry else _ensure_claude_trust()):
            _say(f"trusted {ROOT} in {f} (Claude's first-run folder dialog would block the orchestrator)")
        _say(f"starting the orchestrator ({launcher}) in herdr tab {TAB_LABEL} …")
        started = time.time()
        pane = _start_orchestrator(launcher, None, None, dry)
        if not dry and _await_orch_registered(pane, started):
            _say("orchestrator registered (cold-start step 0 done)")

    # 6. live view for the human
    if not a.no_view and not dry:
        lines = _run([CCC, "browser", "view"], timeout=120).stdout.strip().splitlines()
        _say(lines[0] if lines else "live view: see ./ccc browser view --status")

    _say(f"done. orchestrator pane: {pane}. It now runs doctor → ./ccc up (workers + pilot) → contest arm.")
    _say("watch: ./ccc status · ./ccc events --tail 20 · herdr tabs ccc-orch / ccc-workers · live view http://127.0.0.1:8765/")
    return 0


def register(sub) -> None:
    p = sub.add_parser("launch", help="start the whole contest system (safe to re-run: never archives a live contest)")
    p.add_argument("--now", action="store_true", help="launch the team now instead of start-40 min")
    p.add_argument("--lead-min", type=int, default=40, help="launch the team this many minutes before the start (default 40)")
    p.add_argument("--orch-launcher", help="default from contest.toml [orchestrator] launcher")
    p.add_argument("--skip-check", action="store_true", help="skip scripts/morning-check.sh")
    p.add_argument("--no-prepare", action="store_true", help="skip scripts/prepare-contest.sh (no archive)")
    p.add_argument("--no-view", action="store_true", help="do not start the live view")
    p.add_argument("--dry-run", action="store_true", help="show what would happen; change nothing")
    p.add_argument("--skip-smoke", action="store_true", help="skip the one-call check that Claude answers")
    p.add_argument("--prepare-only", action="store_true", help="browser, login, morning check, archive; then stop "
                   "(no wait, no agents)")
    p.set_defaults(func=_cmd_launch)
