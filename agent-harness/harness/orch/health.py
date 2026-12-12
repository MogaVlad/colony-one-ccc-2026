"""`doctor` (one-shot health table) and `supervise` (daemon: restart what died, emit health.* events).

Events (only on transitions):
  health.down      {component, detail}   a component stopped working
  health.restarted {component, detail}   supervise restarted it (workers: re-dispatch their task)
  health.ok        {component, detail}   back to normal (after down/restarted)
  health.failed    {component, detail}   restart limit reached; needs the orchestrator (or, last, the human)
  health.warn      {component, detail}   degraded but working (disk low, bridge detached, worker blocked)
Components: browser, bridge, auth, statusd, worker:<name>, disk.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from .. import events
from ..config import LEVELS, ROOT, RUN, cfg, current_level
from . import herdr, sysd, team
from .common import PY, fmt_dur, load_level, level_mode, members, now_iso, read_json, rel, write_json

PID = RUN / "supervise.pid"
SV_STATE = RUN / "supervise-state.json"
BROWSER_JSON = RUN / "browser.json"
BRIDGE_JSON = RUN / "bridge.json"
HB_STALE_S = 20
RESTART_WINDOW_S = 600
MAX_RESTARTS = {"browser": 3, "bridge": 5, "statusd": 5, "worker": 2}
LOGIN_EVERY_S = 180
AUTH_GRACE_S = 75
DISK_MIN_GB = 2.0
ORCH_IDLE_S = 180    # orchestrator idle, THE WAIT not running, its events pending this long → one nudge
ORCH_ALERT_S = 300   # still stuck this long after the nudge → HUMAN-ALERT
# the event types of the orchestrator's THE WAIT (prompts/roles/orchestrator.md cold start step 6)
ORCH_WAIT_TYPES = ["level.*", "submit.*", "worker.*", "game.*", "auth.*", "health.*", "capability.*", "pilot.done",
                   "play.done", "autopilot.*", "contest.*", "ui.tour", "human", "bridge.error", "bridge.detached"]
ORCH_IDLE_MSG = ("Supervise: you have {n} unhandled event(s) (oldest {age} s) and THE WAIT is not running (an API "
                 "error or network outage may have ended your turn). Do cold-start steps 5-6 now (catch up with "
                 "--cursor orch, start THE WAIT) and continue.")


def _ev_epoch(ev: dict) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(ev.get("ts", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def contest_live(ended_only: bool = False) -> bool:
    """The contest is running: contest.running or a level.ready seen, and the last contest.* event is not
    contest.ended. ended_only: just "not ended" (the orchestrator also has to survive the wait before T0)."""
    started, last = False, None
    for ev in events.read(types=["contest.", "level.ready"]):
        if ev["type"].startswith("contest."):
            last = ev["type"]
        started = started or ev["type"] in ("contest.running", "level.ready")
    return last != "contest.ended" and (ended_only or started)


def orch_pending() -> list[dict]:
    """Events THE WAIT would return that the orchestrator has not taken yet (after its cursor); [] before its first
    `./ccc wait --cursor orch` (no cursor file)."""
    if not events.cursor_path("orch").exists():
        return []
    return events.read(after=events.get_cursor("orch"), types=ORCH_WAIT_TYPES)


# ---------------------------------------------------------------- probes

def cdp_port() -> int:
    return int(os.environ.get("CCC_CDP_PORT") or cfg().get("browser", {}).get("cdp_port", 9222))


def browser_probe() -> tuple[bool, str]:
    port = cdp_port()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            v = json.loads(r.read().decode())
        return True, f"CDP {port} {v.get('Browser', '')}"
    except Exception as exc:  # noqa: BLE001
        return False, f"CDP {port} not answering ({type(exc).__name__})"


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def bridge_probe() -> tuple[bool, str, dict]:
    hb = read_json(BRIDGE_JSON, {}) or {}
    if not hb:
        return False, "no heartbeat (bridge never ran)", hb
    age = time.time() - float(hb.get("updated_epoch") or (BRIDGE_JSON.stat().st_mtime if BRIDGE_JSON.exists() else 0))
    if hb.get("stopping"):
        return False, "bridge stopped", hb
    if not _pid_alive(hb.get("pid")):
        return False, f"pid {hb.get('pid')} dead", hb
    if age > HB_STALE_S:
        return False, f"heartbeat stale ({age:.0f}s)", hb
    return True, (f"pid {hb.get('pid')} attached={hb.get('attached')} level={hb.get('level')} "
                  f"game={'yes' if hb.get('game_frame_url') else 'no'}"), hb


def auth_probe(hb: dict) -> tuple[str, str]:
    """('ok'|'lost'|'unknown', detail) from the latest auth.* event and the heartbeat."""
    last = None
    for ev in events.read(types=["auth."]):
        last = ev
    if last and last["type"] == "auth.lost":
        return "lost", f"since {last.get('ts')} ({last.get('detail', '')})"[:160]
    if hb.get("auth_captured"):
        return "ok", "game auth captured" + (f"; restored {last.get('ts')}" if last else "")
    return "unknown", "no game auth captured yet (game page not opened?)"


def creds_saved() -> bool:
    if (RUN / "login.json").exists():
        return True
    sec = read_json(RUN / "secrets.json", {}) or {}
    return bool(sec.get("username") or sec.get("login"))


def disk_free_gb() -> float:
    return min(shutil.disk_usage(ROOT).free, shutil.disk_usage(RUN if RUN.exists() else ROOT).free) / 1e9


def workers_probe() -> dict[str, tuple[str, str]]:
    """{name: (status, pane)}; status = herdr agent_status | absent | no-herdr."""
    panes = read_json(team.PANES, {}) or {}
    if not herdr.available():
        return {n: ("no-herdr", panes.get(n, "-")) for n, *_ in members()}
    live = herdr.agents_safe()
    bn, bp = herdr.by_name(live), herdr.by_pane(live)
    out = {}
    for name, *_ in members():
        a = bn.get(name)
        if a and a.get("pane_id") != panes.get(name) and team.foreign_cwd(a["pane_id"]):
            a = None  # the same name in another checkout's team (herdr names are global): not ours
        if not a and panes.get(name) in bp and bp[panes[name]].get("agent") in team.AGENT_KINDS:
            a = bp[panes[name]]
        out[name] = ((a.get("agent_status") or "unknown") if a else "absent", (a or {}).get("pane_id") or panes.get(name, "-"))
    return out


# ---------------------------------------------------------------- doctor

def doctor() -> int:
    rows: list[tuple[str, str, str, str]] = []  # component, status, detail, fix

    def add(c, ok, detail, fix=""):
        rows.append((c, ok, detail, fix if ok != "OK" else ""))

    mods = ["playwright", "fitz", "numpy", "pandas", "sklearn", "lightgbm", "ccckit"]
    miss = [m for m in mods if importlib.util.find_spec(m) is None]
    add("python", "FAIL" if miss else "OK", f"{sys.version.split()[0]} {sys.executable}" + (f"; missing {miss}" if miss else ""),
        "uv pip install --python .venv " + " ".join(miss))
    for tool in ("pdftotext", "pdftoppm"):
        add(tool, "OK" if shutil.which(tool) else "WARN", shutil.which(tool) or "not found", "sudo apt install poppler-utils")
    c = cfg()["contest"]
    pol = cfg().get("policy", {}).get("submit", "ask")
    add("config", "OK" if c.get("slug") else "FAIL", f"{c.get('name')} slug={c.get('slug')} start={c.get('start_utc')} "
        f"policy={pol}", "edit contest.toml [contest]")
    from datetime import datetime, timezone
    st = datetime.fromisoformat(c["start_utc"].replace("Z", "+00:00"))
    el = (datetime.now(timezone.utc) - st).total_seconds()
    add("clock", "OK", f"starts in {fmt_dur(-el)}" if el < 0 else
        f"elapsed {fmt_dur(el)}, remaining {fmt_dur(max(0, c['duration_min'] * 60 - el))}")
    ok, d = browser_probe()
    add("browser", "OK" if ok else "FAIL", d, "./ccc browser start   (then log in once, or ./ccc browser login)")
    bok, d, hb = bridge_probe()
    add("bridge", "OK" if bok else "FAIL", d, "./ccc bridge run")
    if bok and not hb.get("attached"):
        rows[-1] = ("bridge", "WARN", d, "browser up? ./ccc bridge status; ./ccc bridge stop && ./ccc bridge run")
    a, d = auth_probe(hb)
    add("auth", {"ok": "OK", "lost": "FAIL", "unknown": "WARN"}[a], d,
        "./ccc browser login" if a == "lost" else "open the contest game page (./ccc contest arm does it at T0)")
    add("credentials", "OK" if creds_saved() else "WARN", "saved for auto re-login" if creds_saved() else "none saved",
        "./ccc browser save-login")
    gi = None
    for ev in events.read(types=["game.info"]):
        gi = ev
    add("game-info", "OK" if gi else "WARN", f"{gi.get('game')} ({gi.get('count')} levels)" if gi else "not seen yet",
        "./ccc web game-info (needs the game page open)")
    caps = ", ".join(f"{k.removesuffix('_mem')} {sysd.limit(k)}" for k in ("worker_mem", "model_mem", "pilot_mem",
                                                                         "solver_mem", "swap_max"))
    add("memory caps", "OK" if sysd.scope_ok() else "FAIL",
        f"agents + solvers in their own systemd scopes ({caps}; OOMPolicy=continue)" if sysd.scope_ok() else
        "systemd-run --user --scope unavailable: no caps, one runaway solver can OOM-kill every pane",
        "systemctl --user status (user manager up?); unset CCC_NO_SYSTEMD")
    avail, floor = sysd.mem_available(), sysd.to_bytes(sysd.limit("guard_min_available"))
    add("memory", "OK" if avail >= floor else "WARN", f"{avail >> 20} MB available; supervise's guard kills the largest "
        f"solver/experiment in our scopes below {floor >> 20} MB", "free memory: stop a runaway solver")
    pid = team.read_pid()
    add("statusd", "OK" if pid else "WARN", f"pid {pid}, {team.daemon_where('ccc-statusd')}" if pid else "not running",
        "./ccc statusd")
    sp = read_pid()
    add("supervise", "OK" if sp else "WARN", f"pid {sp}, {team.daemon_where('ccc-supervise')}" if sp else "not running",
        "./ccc supervise   (./ccc up starts it)")
    from . import autopilot
    ap = autopilot.read_pid()
    add("autopilot", "OK" if ap else "WARN", f"pid {ap}, {team.daemon_where('ccc-autopilot')}" if ap else
        ("off (./ccc autopilot --stop)" if autopilot.OFF.exists() else "not running: the orchestrator submits by hand"),
        "./ccc autopilot   (./ccc up starts it)")
    orch = read_json(team.ORCH, {}) or {}
    add("orchestrator", "OK" if orch.get("session_id") else "WARN",
        f"registered: pane {orch.get('pane_id')}, session {orch.get('session_id')}" if orch.get("session_id") else
        "not registered: supervise cannot repair it after a herdr restore", "./ccc orch-register (cold start step 0)")
    if herdr.available():
        for name, pane in (read_json(team.PANES, {}) or {}).items():
            proc = team.agent_proc(pane)
            probs = team.launch_problems(name, proc) if proc else []
            if probs:
                add(f"launch {name}", "WARN", "; ".join(probs)[:160],
                    "supervise relaunches it with its flags (health.restarted restored-without-flags)")
    if not herdr.available():
        add("herdr", "WARN", "not inside herdr (HERDR_ENV != 1) or CCC_NO_HERDR set", "run the orchestrator inside herdr")
    else:
        ws = workers_probe()
        alive = [n for n, (s, _) in ws.items() if s != "absent"]
        add("workers", "OK" if len(alive) == len(ws) else ("WARN" if alive else "FAIL"),
            " ".join(f"{n}={s}" for n, (s, _) in ws.items()), "./ccc up" + ("" if not alive else " --only " + ",".join(n for n in ws if n not in alive)))
    miss = [str(p.relative_to(ROOT)) for p in [ROOT / "CLAUDE.md", ROOT / "prompts" / "roles" / "orchestrator.md"]
            + [ROOT / "prompts" / "roles" / f"{n}.md" for n, *_ in members()]
            + [ROOT / "prompts" / "pilot-mcp.json"] if not p.exists()]
    add("prompts", "FAIL" if miss else "OK", "role cards present" if not miss else f"missing {miss}")
    gb = disk_free_gb()
    add("disk", "OK" if gb >= DISK_MIN_GB else "WARN", f"{gb:.1f} GB free", "free disk space (run/capture grows)")
    cur = current_level()
    if cur is not None:
        lv = load_level(cur)
        add("level", "OK", f"L{cur} mode={level_mode(lv)} accepted={lv.get('accepted_cand')} dir={rel(LEVELS)}")
    else:
        add("level", "OK", f"no level yet ({rel(LEVELS)})")

    w = max(len(r[0]) for r in rows)
    print(f"{'component':{w}s}  status  detail")
    for comp, status, detail, fix in rows:
        print(f"{comp:{w}s}  {status:6s}  {detail}" + (f"\n{'':{w}s}          → {fix}" if fix else ""))
    fails = [r for r in rows if r[1] == "FAIL"]
    print(f"\ndoctor: {len(rows) - len(fails)} ok/warn, {len(fails)} FAIL")
    return 1 if fails else 0


def _bridge_doctor(args: list[str]) -> int:
    """Forward to the bridge's read-only capability probes: `./ccc bridge doctor …` (harness/bridge)."""
    probe = subprocess.run([str(ROOT / "ccc"), "bridge", "doctor", "--help"], capture_output=True, text=True, cwd=ROOT)
    if probe.returncode != 0:
        print("bridge probes: SKIP (`./ccc bridge doctor` not available yet)")
        return 0
    return subprocess.call([str(ROOT / "ccc"), "bridge", "doctor", *args], cwd=ROOT)


def doctor_web(caps: list[str] | None, level: int | None, port: int | None) -> int:
    args = ["--web"] + [x for c in caps or [] for x in ("--cap", c)]
    args += (["--level", str(level)] if level else []) + (["--port", str(port)] if port else [])
    rc = _bridge_doctor(args)
    if rc:
        print("→ failed capabilities emit capability.fail; fix with "
              "./ccc dispatch-pilot \"make <capability> work again\" --cap <capability>")
    return rc


def doctor_engine_diff(port: int | None) -> int:
    return _bridge_doctor(["--engine-diff"] + (["--port", str(port)] if port else []))


def cmd_doctor(a) -> int:
    if a.port:
        os.environ["CCC_CDP_PORT"] = str(a.port)
    rc = 0
    if not (a.web or a.engine_diff) or a.all:
        rc |= doctor()
    if a.web or a.cap or a.all:
        print()
        rc |= doctor_web(a.cap, a.level, a.port)
    if a.engine_diff:
        print()
        rc |= doctor_engine_diff(a.port)
    return rc


# ---------------------------------------------------------------- supervise

def read_pid() -> int | None:
    try:
        pid = int(PID.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def _ccc(*args: str, timeout: float = 120) -> tuple[int, str]:
    try:
        cp = subprocess.run([str(ROOT / "ccc"), *args], capture_output=True, text=True, timeout=timeout, cwd=ROOT)
        return cp.returncode, ((cp.stdout or "") + (cp.stderr or "")).strip()[-300:]
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s"


class Supervisor:
    def __init__(self, restart_browser: bool = True, restart_workers: bool = True):
        st = read_json(SV_STATE, {}) or {}
        self.status: dict[str, str] = st.get("status", {})      # component -> ok|down|failed
        self.restarts: dict[str, list[float]] = st.get("restarts", {})
        self.flags: dict[str, float] = st.get("flags", {})
        self.restart_browser = restart_browser
        self.restart_workers = restart_workers
        self.seen_browser = bool(BROWSER_JSON.exists()) or st.get("seen_browser", False)

    def save(self):
        write_json(SV_STATE, {"status": self.status, "restarts": self.restarts, "flags": self.flags,
                              "seen_browser": self.seen_browser, "at": now_iso()})

    def emit(self, kind: str, comp: str, detail: str):
        events.emit(f"health.{kind}", component=comp, detail=detail[:300])
        print(f"{now_iso()} health.{kind} {comp}: {detail[:200]}", flush=True)

    def can_restart(self, comp: str) -> bool:
        key = comp.split(":")[0]
        now = time.time()
        hist = [t for t in self.restarts.get(comp, []) if now - t < RESTART_WINDOW_S]
        self.restarts[comp] = hist
        return len(hist) < MAX_RESTARTS.get(key, 3)

    def handle(self, comp: str, ok: bool, detail: str, restart=None, warn_only: bool = False):
        prev = self.status.get(comp, "ok")
        if ok:
            if prev != "ok":
                self.emit("ok", comp, detail)
            self.status[comp] = "ok"
            return
        if warn_only:
            if prev != "warn":
                self.emit("warn", comp, detail)
            self.status[comp] = "warn"
            return
        if prev in ("ok", "warn"):
            self.emit("down", comp, detail)
            self.status[comp] = "down"
        if restart is None or self.status.get(comp) == "failed":
            return
        if not self.can_restart(comp):
            self.emit("failed", comp, f"{detail}; {MAX_RESTARTS.get(comp.split(':')[0], 3)} restarts in "
                                      f"{RESTART_WINDOW_S // 60} min, giving up until it recovers")
            self.status[comp] = "failed"
            return
        self.restarts.setdefault(comp, []).append(time.time())
        rc, out = restart()
        self.emit("restarted", comp, f"rc={rc} {out}" if rc else f"after: {detail}")

    def check_launch(self, name: str, pane: str):
        """A worker running with the wrong launch (herdr's session restore: bare `claude --resume <id>`,
        no role card / MCP / scope) → relaunch it in the same pane with its flags and the same session id."""
        proc = team.agent_proc(pane)
        probs = team.launch_problems(name, proc) if proc else []
        if not probs:
            return
        comp = f"worker:{name}"
        if not self.can_restart(comp):
            if self.status.get(comp) != "failed":
                self.emit("failed", comp, f"restored without its launch flags ({'; '.join(probs)}), restart limit "
                                          "reached: ./ccc up --only " + name)
                self.status[comp] = "failed"
            return
        self.restarts.setdefault(comp, []).append(time.time())
        ok, msg = team.relaunch_in_pane(name, pane, proc)
        detail = f"{'; '.join(probs)} → {msg}"
        events.emit("health.restarted" if ok else "health.failed", component=comp, reason="restored-without-flags",
                    detail=detail[:300], pane=pane)
        print(f"{now_iso()} health.{'restarted' if ok else 'failed'} {comp} (restored-without-flags): {detail[:200]}",
              flush=True)
        self.status[comp] = "ok" if ok else "failed"

    def check_usage(self, name: str, pane: str, status: str) -> bool:
        """An agent stuck on a usage limit → health.failed + one alert to the human. True while it is stuck."""
        if status == "working":
            return False
        comp = "orchestrator" if name == "orchestrator" else f"worker:{name}"
        ev = team.limit_evidence(pane)
        if not ev:
            if self.status.get(comp + ":usage") == "failed":
                self.status[comp + ":usage"] = "ok"  # the limit message is gone (reset, or someone fixed it)
            return False
        if self.status.get(comp + ":usage") != "failed":
            events.emit("health.failed", component=comp, reason="usage-limit", detail=ev)
            print(f"{now_iso()} health.failed {name} (usage limit): {ev}", flush=True)
            team.alert_human("CCC: an agent hit its usage limit", f"{name}: {ev}. It is stalled until the limit resets.")
            self.status[comp + ":usage"] = "failed"
        return True

    def check_orchestrator(self):
        orch = read_json(team.ORCH, {}) or {}
        if not orch.get("session_id"):
            return
        pane, proc = team.find_orch(orch)
        if not proc:
            self.check_orch_dead(orch)
            return
        self.flags.pop("orch:dead", None)
        probs = team.orch_problems(orch, proc)
        if not probs:
            a = herdr.by_pane().get(pane) or {}
            st = a.get("agent_status") or "unknown"
            if not self.check_usage("orchestrator", pane, st):
                self.check_orch_idle(pane, st)
            return
        if not self.can_restart("orchestrator"):
            if self.status.get("orchestrator") != "failed":
                self.emit("failed", "orchestrator", f"restored without its launch flags ({'; '.join(probs)}), restart "
                                                    f"limit reached: eval \"$(./ccc orch-cmd --resume {orch['session_id']})\"")
                self.status["orchestrator"] = "failed"
            return
        self.restarts.setdefault("orchestrator", []).append(time.time())
        ok, msg = team.relaunch_orchestrator(orch, pane, proc)
        detail = f"{'; '.join(probs)} → {msg}"
        events.emit("health.restarted" if ok else "health.failed", component="orchestrator",
                    reason="restored-without-flags", detail=detail[:300], pane=pane)
        print(f"{now_iso()} health.{'restarted' if ok else 'failed'} orchestrator (restored-without-flags): "
              f"{detail[:200]}", flush=True)
        self.status["orchestrator"] = "ok" if ok else "failed"

    def check_orch_dead(self, orch: dict):
        """The registered orchestrator runs nowhere: its pane is back at a shell prompt (claude crashed / was killed) or
        the pane is gone → after 2 ticks, restart it with --resume <its session> there (or in a new ccc-orch tab)."""
        if not contest_live(ended_only=True):
            return
        rp = orch.get("pane_id")
        exists = bool(rp) and herdr.pane_exists(rp)
        if (exists and not herdr.shell_idle(rp)) or team.any_orchestrator(orch):
            self.flags.pop("orch:dead", None)  # something else runs in its pane / a fresh orchestrator is up
            return
        n = self.flags["orch:dead"] = self.flags.get("orch:dead", 0) + 1
        if n < 2:
            return
        where = f"pane {rp} at its shell prompt" if exists else f"pane {rp} gone"
        if not self.can_restart("orchestrator"):
            if self.status.get("orchestrator") != "failed":
                self.emit("failed", "orchestrator", f"process dead ({where}), restart limit reached: "
                                                    f"eval \"$(./ccc orch-cmd --resume {orch['session_id']})\"")
                self.status["orchestrator"] = "failed"
                team.alert_human("CCC: the orchestrator is down", f"{where}; supervise gave up restarting it. "
                                 "Run ./ccc launch (it resumes the registered session).")
            return
        self.restarts.setdefault("orchestrator", []).append(time.time())
        self.flags.pop("orch:dead", None)
        ok, msg = team.revive_orchestrator(orch, rp if exists else None)
        events.emit("health.restarted" if ok else "health.failed", component="orchestrator", reason="process-died",
                    detail=f"{where} → {msg}"[:300])
        print(f"{now_iso()} health.{'restarted' if ok else 'failed'} orchestrator (process-died): {where} → {msg[:200]}",
              flush=True)
        self.status["orchestrator"] = "ok" if ok else "failed"
        if not ok:
            team.alert_human("CCC: the orchestrator is down", f"{where}; restart failed: {msg[:200]}. Run ./ccc launch.")

    def check_orch_idle(self, pane: str, status: str):
        """The orchestrator is alive but has stopped looping (an API error / network outage ended its turn, or it did
        not restart THE WAIT): idle, no `wait --cursor orch` running, events it waits for pending > ORCH_IDLE_S while
        the contest runs → nudge it once; still stuck ORCH_ALERT_S later → HUMAN-ALERT + herdr notification."""
        pend = orch_pending() if status in ("idle", "done") and contest_live() else []
        oldest = _ev_epoch(pend[0]) if pend else None
        stalled = oldest is not None and time.time() - oldest >= ORCH_IDLE_S and not team.orch_wait_running()
        if not stalled:
            if self.flags.pop("orch:idle_nudged", None) is not None:
                self.flags.pop("orch:idle_alerted", None)
                self.emit("ok", "orchestrator:idle", "orchestrator is handling its events again")
            return
        if team.limit_evidence(pane):
            return  # a usage limit: check_usage handles it
        now = time.time()
        nudged = self.flags.get("orch:idle_nudged")
        if nudged is None:
            self.flags["orch:idle_nudged"] = now
            told = team._tell(pane, ORCH_IDLE_MSG.format(n=len(pend), age=int(now - oldest)))
            self.emit("warn", "orchestrator:idle", f"idle with {len(pend)} unhandled event(s) (oldest "
                                                   f"{int(now - oldest)} s) and no THE WAIT running → nudged ({told})")
        elif now - nudged >= ORCH_ALERT_S and not self.flags.get("orch:idle_alerted"):
            self.flags["orch:idle_alerted"] = now
            detail = (f"still idle {int(now - nudged)} s after the nudge, {len(pend)} unhandled event(s), no THE WAIT: "
                      f"look at its pane {pane}")
            events.emit("health.failed", component="orchestrator:idle", reason="stalled", detail=detail[:300])
            print(f"{now_iso()} health.failed orchestrator:idle: {detail}", flush=True)
            team.alert_human("CCC: the orchestrator has stopped", detail)

    def tick(self):
        # browser
        bok, bd = browser_probe()
        if bok:
            self.seen_browser = True
        restart_b = None
        if self.restart_browser and self.seen_browser:
            def restart_b():
                bj = read_json(BROWSER_JSON, {}) or {}
                last = (read_json(BRIDGE_JSON, {}) or {}).get("main_url")  # reopen where we were (contest page)
                args = ["browser", "start", "--port", str(cdp_port())]
                if last and last.startswith("http"):
                    args += ["--url", last]
                if bj.get("profile"):
                    args += ["--profile", bj["profile"]]
                if bj.get("headless"):
                    args.append("--headless")
                return _ccc(*args, timeout=60)
        self.handle("browser", bok, bd, restart_b)
        # bridge (only once it has run: a heartbeat exists)
        hok, hd, hb = bridge_probe()
        if hb or self.status.get("bridge") not in (None, "ok"):
            self.handle("bridge", hok, hd, (lambda: _ccc("bridge", "run", "--port", str(cdp_port()), timeout=60)) if bok else None)
            if hok:
                att = bool(hb.get("attached"))
                self.handle("bridge-attach", att, "attached" if att else "bridge not attached to the browser", warn_only=True)
        # auth: bridge re-logs in by itself; we back it up after a grace period
        a, ad = auth_probe(hb)
        if a == "lost":
            since = self.flags.setdefault("auth_lost_at", time.time())
            if time.time() - since > AUTH_GRACE_S:
                if self.status.get("auth", "ok") == "ok":
                    self.emit("down", "auth", ad)
                    self.status["auth"] = "down"
                if time.time() - self.flags.get("login_at", 0) > LOGIN_EVERY_S and creds_saved() and hok:
                    self.flags["login_at"] = time.time()
                    rc, out = _ccc("browser", "login", "--port", str(cdp_port()), timeout=120)
                    self.emit("restarted", "auth", f"./ccc browser login rc={rc} {out[-120:]}")
        else:
            self.flags.pop("auth_lost_at", None)
            if self.status.get("auth", "ok") != "ok" and a == "ok":
                self.emit("ok", "auth", ad)
                self.status["auth"] = "ok"
        # statusd and autopilot (only when the team is up; autopilot unless switched off with ./ccc autopilot --stop)
        if (read_json(team.PANES, {}) or {}) or team.read_pid():
            self.handle("statusd", bool(team.read_pid()), "statusd not running",
                        lambda: (0, f"pid {team.start_statusd()}"))
            from . import autopilot
            if not autopilot.OFF.exists():
                self.handle("autopilot", bool(autopilot.read_pid()), "autopilot not running",
                            lambda: (0, f"pid {autopilot.start()}"))
        # workers: only the ones `up` created (run/panes.json)
        panes = read_json(team.PANES, {}) or {}
        if panes and herdr.available():
            ws = workers_probe()
            for name in panes:
                s, pane = ws.get(name, ("absent", "-"))
                comp = f"worker:{name}"
                if s == "absent":
                    miss = self.flags[comp + ":miss"] = self.flags.get(comp + ":miss", 0) + 1
                    if miss < 2:  # one more tick before acting (a /clear or restart in progress)
                        continue
                    restart = None
                    if self.restart_workers:
                        def restart(name=name):  # up() relaunches in the recorded pane when its shell is idle
                            os.environ["CCC_SUPERVISE_CHILD"] = "1"
                            try:
                                team.up([name], False, None, False)
                            except Exception as exc:  # noqa: BLE001
                                return 1, repr(exc)
                            return 0, f"relaunched {name}; {team.resend_task(name)}"
                    self.handle(comp, False, f"{name} not running in herdr (pane {pane})", restart)
                else:
                    self.flags[comp + ":miss"] = 0
                    self.handle(comp, True, f"{name} {s} in {pane}")
                    if self.restart_workers and pane != "-" and not self.check_usage(name, pane, s):
                        self.check_launch(name, pane)
                    blocked = s == "blocked"
                    since = self.flags.get(comp + ":blocked")
                    if blocked and not since:
                        self.flags[comp + ":blocked"] = time.time()
                    elif not blocked:
                        self.flags.pop(comp + ":blocked", None)
                    if blocked and since and time.time() - since > 120:
                        self.handle(comp + ":blocked", False, f"{name} blocked >2 min at a dialog (pane {pane})", warn_only=True)
                    elif not blocked and self.status.get(comp + ":blocked") == "warn":
                        self.handle(comp + ":blocked", True, f"{name} unblocked")
        # the orchestrator (run/orch.json from ./ccc orch-register): repair a bare restore, never touch a healthy one
        if self.restart_workers and team.ORCH.exists() and herdr.available():
            self.check_orchestrator()
        # disk
        gb = disk_free_gb()
        self.handle("disk", gb >= DISK_MIN_GB, f"{gb:.1f} GB free", warn_only=True)
        self.save()


# ---------------------------------------------------------------- machine-wide memory guard

PROTECTED_NAMES = {"claude", "codex", "node", "npx", "npm"}  # agents + their MCP servers: never killed
GUARD_EVERY_S = 2.0
GUARD_GAP_S = 5.0     # at most one kill per 5 s
GUARD_WARN_EVERY_S = 60.0
GUARD_MIN_RSS = 64 << 20  # smaller processes (shells, ./ccc itself) free nothing worth killing for: warn instead


class MemGuard:
    """The per-agent caps add up to more than the RAM, so several workers at their caps can still cause a GLOBAL OOM
    (and the kernel might pick the browser). Below [limits] guard_min_available MemAvailable: SIGKILL the largest
    process by RSS in a ccc-agent-* / ccc-solve-* scope that is not an agent (claude, node/npx MCP, a
    process started with --append-system-prompt-file), i.e. a solver or an experiment; tell its owner. Nothing outside
    those scopes is ever touched. Test hooks: CCC_MEMGUARD_AVAILABLE fakes MemAvailable, CCC_MEMGUARD_ONLY (regex)
    restricts the scopes considered."""

    def __init__(self):
        self.last_kill = -1e9
        self.last_warn = -1e9

    @staticmethod
    def protected(pid: int) -> bool:
        argv = team._proc_argv(pid)
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
        except OSError:
            return True  # gone or unreadable: leave it
        names = {comm, *(Path(a).name for a in argv[:2])}
        return bool(names & PROTECTED_NAMES) or "--append-system-prompt-file" in argv

    @staticmethod
    def owner(pid: int, unit: str) -> tuple[str | None, int | None]:
        """(agent name, the agent's claude pid) of the scope that owns pid: its own ccc-agent scope, or for a solver
        scope the nearest ancestor in one (./ccc run is started from the worker's shell)."""
        cur = pid
        while unit and not unit.startswith("ccc-agent-") and cur > 1:
            cur = team._parent(cur)
            unit = sysd.unit_of_pid(cur) or ""
        if not unit.startswith("ccc-agent-"):
            return None, None
        rest = unit[len("ccc-agent-"):]
        names = sorted([m[0] for m in members(True)] + ["orch"], key=len, reverse=True)
        name = next((n for n in names if rest.startswith(n + "-")), rest.rsplit("-", 1)[0])
        agent = next((q for q, u in sysd.scope_pids(rf"^{re.escape(unit)}$")
                      if "--append-system-prompt-file" in team._proc_argv(q)), None)
        return name, agent

    def candidates(self) -> list[tuple[int, int, str]]:
        only = os.environ.get("CCC_MEMGUARD_ONLY")
        out = []
        for pid, unit in sysd.scope_pids():
            if (only and not re.search(only, unit)) or pid == os.getpid() or self.protected(pid):
                continue
            rss = sysd.rss_bytes(pid)
            if rss >= GUARD_MIN_RSS:
                out.append((rss, pid, unit))
        return sorted(out, reverse=True)

    def check(self, now: float | None = None) -> dict | None:
        now = time.monotonic() if now is None else now
        avail, floor = sysd.mem_available(), sysd.to_bytes(sysd.limit("guard_min_available"))
        if avail >= floor or now - self.last_kill < GUARD_GAP_S:
            return None
        cands = self.candidates()
        if not cands:
            if now - self.last_warn >= GUARD_WARN_EVERY_S:
                self.last_warn = now
                events.emit("health.warn", component="memguard",
                            detail=f"MemAvailable {avail >> 20} MB < {floor >> 20} MB and nothing killable in our scopes")
            return None
        rss, pid, unit = cands[0]
        cmd = " ".join(team._proc_argv(pid))[:200] or "?"
        name, agent = self.owner(pid, unit)  # before the kill: a reaped solver has no /proc entry to walk up from
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError as exc:
            return {"pid": pid, "error": str(exc)}
        self.last_kill = now
        told = self.tell(name, agent, cmd)
        ev = {"pid": pid, "rss": rss, "rss_mb": rss >> 20, "scope": unit, "cmd": cmd, "owner": name,
              "available_mb": avail >> 20, "told": told}
        events.emit("health.memguard", **ev)
        print(f"{now_iso()} health.memguard killed pid {pid} ({rss >> 20} MB, {unit}, owner {name}): {cmd[:120]} "
              f"[MemAvailable {avail >> 20} MB]; {told}", flush=True)
        return ev

    @staticmethod
    def tell(name: str | None, agent: int | None, cmd: str) -> str:
        """Prompt the owning agent in its own pane (found by its claude pid, so a same-named agent of another team is
        never addressed); by name only when the pane cannot be found."""
        if not name or not herdr.available():
            return "owner not told (no owner / no herdr)"
        msg = (f"Your process {cmd[:120]} was killed by the memory guard (machine low on memory): use less memory.")
        target = None
        if agent:
            target = next((p for p in herdr.pane_ids()
                           if (herdr.process_info(p) or {}).get("foreground_process_group_id") == agent), None)
        try:
            herdr.prompt(target or name, msg)
            return f"told {name} ({target or 'by name'})"
        except herdr.HerdrError as exc:
            return f"owner {name} not told: {exc}"

    def loop(self, stop: dict) -> None:
        while not stop["flag"]:
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 — the guard must never die
                print(f"{now_iso()} memguard error: {exc!r}", file=sys.stderr, flush=True)
            for _ in range(int(GUARD_EVERY_S * 10)):
                if stop["flag"]:
                    break
                time.sleep(0.1)


def supervise_foreground(interval: float = 10.0, once: bool = False, restart_browser: bool = True,
                         restart_workers: bool = True) -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    sv = Supervisor(restart_browser, restart_workers)
    if once:
        sv.tick()
        return 0
    PID.write_text(str(os.getpid()))
    stop = {"flag": False}

    def _term(*_):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    threading.Thread(target=MemGuard().loop, args=(stop,), name="memguard", daemon=True).start()
    print(f"{now_iso()} supervise started pid {os.getpid()} (run {RUN}; memory guard every {GUARD_EVERY_S:g} s below "
          f"{sysd.limit('guard_min_available')} available)", flush=True)
    try:
        while not stop["flag"]:
            try:
                sv.tick()
            except Exception as exc:  # noqa: BLE001 — never die on one bad tick
                print(f"{now_iso()} tick error: {exc!r}", file=sys.stderr, flush=True)
            for _ in range(int(interval * 10)):
                if stop["flag"]:
                    break
                time.sleep(0.1)
    finally:
        if PID.exists() and PID.read_text().strip() == str(os.getpid()):
            PID.unlink(missing_ok=True)
        print(f"{now_iso()} supervise stopped", flush=True)
    return 0


def start_supervise() -> int | None:
    """A transient user service ccc-supervise (outside herdr: it outlives a herdr crash and can repair what follows)."""
    return read_pid() or team.start_daemon("ccc-supervise", [PY, "-m", "harness.cli", "supervise", "--foreground"],
                                           RUN / "supervise.log", read_pid)


def stop_supervise() -> bool:
    return team.stop_daemon("ccc-supervise", PID, read_pid)


def cmd_supervise(a) -> int:
    if a.stop:
        print("supervise stopped" if stop_supervise() else "supervise not running")
        return 0
    if a.status:
        pid = read_pid()
        st = read_json(SV_STATE, {}) or {}
        print(f"supervise {'running pid ' + str(pid) + ', ' + team.daemon_where('ccc-supervise') if pid else 'not running'}")
        for comp, s in sorted((st.get("status") or {}).items()):
            print(f"  {comp:24s} {s}")
        return 0 if pid else 1
    if a.foreground or a.once:
        return supervise_foreground(a.interval, a.once, not a.no_browser, not a.no_workers)
    pid = start_supervise()
    print(f"supervise pid {pid}, {team.daemon_where('ccc-supervise')} (log {rel(RUN / 'supervise.log')})")
    return 0
