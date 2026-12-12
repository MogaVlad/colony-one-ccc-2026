"""up/down/supervise pane handling against an in-memory fake herdr (no herdr, no claude, temp run dir).

    .venv/bin/python -m harness.orch.tests.test_team      (also step "team panes" of ./ccc selftest --offline)

Covers: a dead worker (shell back at its prompt) is relaunched in its OWN pane by supervise; a new pane only when the
old one is gone; a busy pane is replaced, not orphaned; `down` sends /exit and closes the whole workers tab, orphan
panes included; it never closes a tab holding the caller's pane or a tab id that now carries another label.
"""
from __future__ import annotations

import io
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from contextlib import redirect_stdout

if __name__ == "__main__" and not os.environ.get("CCC_TEST_TEAM_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-team-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_TEST_TEAM_TMP=tmp,
                      CCC_CDP_PORT="9399", HERDR_WORKSPACE_ID="wT", HERDR_PANE_ID="wT:pME", HERDR_TAB_ID="wT:tME")
    os.environ.pop("CCC_NO_HERDR", None)
    os.environ.pop("CCC_SUPERVISE_CHILD", None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_team"])

from harness import events  # noqa: E402
from harness.orch import health, herdr, sysd, team  # noqa: E402
from harness.orch.common import read_json, write_json  # noqa: E402

LABEL = "ccc-workers"


class FakeHerdr:
    """tabs {id: label}; panes {id: {tab, agent, name, busy}} — agent None + busy False = shell at its prompt."""

    def __init__(self):
        self.tabs: dict[str, str] = {}
        self.panes: dict[str, dict] = {}
        self.log: list[tuple] = []
        self.n = 0
        self.pids = 5000  # every agent process gets its own pid (a relaunch is a new process)

    def _new(self, tab: str) -> str:
        self.n += 1
        pid = f"wT:p{self.n}"
        self.panes[pid] = {"tab": tab, "agent": None, "name": None, "busy": False, "argv": [], "env": {}, "unit": None,
                           "screen": "", "status": "idle"}
        return pid

    # --- the herdr.py API team/health use
    def available(self):
        return True

    def agents(self):
        return [{"pane_id": p, "agent": d["agent"], "name": d["name"], "agent_status": d.get("status", "idle"),
                 "interactive_ready": True} for p, d in self.panes.items() if d["agent"]]

    def tab_create(self, ws, cwd, label):
        self.n += 1
        tab = f"wT:t{self.n}"
        self.tabs[tab] = label
        self.log.append(("tab_create", tab))
        return tab, self._new(tab)

    def tab_get(self, tab):
        return {"tab_id": tab, "label": self.tabs[tab]} if tab in self.tabs else None

    def tab_exists(self, tab):
        return tab in self.tabs

    def tab_close(self, tab):
        self.log.append(("tab_close", tab))
        self.tabs.pop(tab)
        for p in [p for p, d in self.panes.items() if d["tab"] == tab]:
            self.panes.pop(p)
        return {}

    def panes_in_tab(self, tab):
        return [p for p, d in self.panes.items() if d["tab"] == tab]

    def pane_split(self, pane, direction, cwd, ratio=None):
        p = self._new(self.panes[pane]["tab"])
        self.log.append(("split", pane, p))
        return p

    def pane_exists(self, pane):
        return pane in self.panes

    def shell_idle(self, pane):
        d = self.panes.get(pane)
        return None if d is None else (d["agent"] is None and not d["busy"])

    def pane_run(self, pane, cmd):
        """cmd = `cd ROOT && CCC_AGENT=<name> [systemd-run … --] <launcher> <args>` (team.launch_cmd)."""
        self.log.append(("run", pane, cmd))
        words = shlex.split(cmd.split(" && ", 1)[-1])
        env = dict(w.split("=", 1) for w in words if re.fullmatch(r"[A-Z_]+=\S*", w))
        argv = [w for w in words if not re.fullmatch(r"[A-Z_]+=\S*", w)]
        unit = None
        if argv and argv[0] == "systemd-run":
            unit = next(w[7:] for w in argv if w.startswith("--unit=")) + ".scope"
            argv = argv[argv.index("--") + 1:]
        self.pids += 1
        self.panes[pane].update(agent="claude", name=None, busy=False, argv=argv, env=env, unit=unit, screen="",
                                status="idle", pid=self.pids)
        return {}

    def pane_text(self, pane, source="visible"):
        return (self.panes.get(pane) or {}).get("screen", "")

    def process_info(self, pane):
        d = self.panes.get(pane)
        if d is None:
            return None
        pid = d.get("pid") or 1000 + list(self.panes).index(pane)
        if not d["agent"]:
            return {"foreground_process_group_id": 1, "shell_pid": 1, "foreground_processes": []}
        return {"foreground_process_group_id": pid, "shell_pid": 1,
                "foreground_processes": [{"pid": pid, "name": "claude", "argv": d["argv"],
                                          "cwd": d.get("cwd") or str(team.ROOT)}]}

    def pane_of_pid(self, pid):
        hit = next((p for p, d in self.panes.items() if d.get("pid") == pid), None)
        if hit is None and 1000 <= pid < 1000 + len(self.panes):  # a pane made an agent by hand (no pid of its own)
            hit = list(self.panes)[pid - 1000]
            hit = hit if not self.panes[hit].get("pid") else None
        return hit

    def send_keys(self, target, *keys):
        self.log.append(("keys", target, keys))
        return {}

    def pane_ids(self):
        return list(self.panes)

    def type_line(self, pane, text):
        self.log.append(("type", pane, text))

    def call(self, *args, **kw):  # only notification show reaches here in these tests
        self.log.append(("call", *args[:2]))
        return {}

    def pane_close(self, pane):
        self.log.append(("close", pane))
        self.panes.pop(pane)
        return {}

    def rename(self, pane, name):
        for d in self.panes.values():
            if d["name"] == name:
                d["name"] = None
        self.panes[pane]["name"] = name
        return {}

    def prompt(self, target, text):
        pane = target if target in self.panes else next(p for p, d in self.panes.items() if d["name"] == target)
        self.log.append(("prompt", pane, text))
        if text == "/exit":
            self.panes[pane].update(agent=None, name=None)
        return {}

    # --- test helpers
    def crash(self, pane):
        self.panes[pane].update(agent=None, name=None)

    def bare(self, pane, name, argv, env):
        """herdr's session restore: the agent back as a bare `claude --resume <id>` (no flags, no scope)."""
        self.pids += 1
        self.panes[pane].update(agent="claude", name=name, busy=False, argv=argv, env=env, unit="session-c1.scope",
                                pid=self.pids)

    def install(self):
        for nm in ("available", "agents", "tab_create", "tab_get", "tab_exists", "tab_close", "panes_in_tab",
                   "pane_split", "pane_exists", "shell_idle", "pane_run", "pane_close", "rename", "prompt",
                   "process_info", "send_keys", "pane_ids", "type_line", "pane_text", "call"):
            setattr(herdr, nm, getattr(self, nm))
        team._proc_env = lambda pid: (self.panes.get(self.pane_of_pid(pid)) or {}).get("env")
        sysd.unit_of_pid = lambda pid: (self.panes.get(self.pane_of_pid(pid)) or {}).get("unit")


FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def runs(fh: FakeHerdr) -> list[str]:
    return [e[1] for e in fh.log if e[0] == "run"]


def run_cmds(fh: FakeHerdr) -> list[str]:
    return [e[2] for e in fh.log if e[0] == "run"]


def main() -> int:
    # Pin a baseline config so the live contest.toml can't change expectations: 3-field
    # roster, every agent on the same launcher.
    from harness.orch import common as _common
    _live_cfg = _common.cfg
    def _baseline_cfg():
        c = _live_cfg()
        return {**c, "workers": {**c["workers"], "launcher": "claude", "roster": [list(r)[:3] for r in c["workers"]["roster"]]},
                "orchestrator": {**c.get("orchestrator", {}), "launcher": "claude"},
                "pilot": {**c.get("pilot", {}), "launcher": "claude"},
                "limits": {**c.get("limits", {}), "worker_mem": "4G", "model_mem": "6G", "pilot_mem": "3G",
                           "orch_mem": "3G", "solver_mem": "3G", "swap_max": "1G"}}
    _common.cfg = _baseline_cfg
    for _m in (sysd, team):  # modules that imported cfg() directly
        if hasattr(_m, "cfg"):
            _m.cfg = _baseline_cfg
    fh = FakeHerdr()
    fh.install()
    team.start_statusd = lambda: None
    team.stop_statusd = lambda: True
    team._wait_agent = lambda pane, timeout=90: herdr.by_pane().get(pane)
    team._wait_ready = lambda name, timeout=60: "idle"
    health.start_supervise = lambda *a, **k: None
    os.environ["CCC_SUPERVISE_CHILD"] = "1"  # up() must not spawn a real supervisor
    sysd.scope_ok = lambda: True

    team.up(["w2-fast", "w5-judge"], False, "fake-launcher", False, pilot=False)
    cmd = next(c for c in run_cmds(fh) if "CCC_AGENT=w2-fast" in c)
    check(all(x in cmd for x in ("systemd-run --user --scope", "--unit=ccc-agent-w2-fast-", "-p MemoryMax=4G",
                                 "-p MemorySwapMax=1G", "-p OOMPolicy=continue -- fake-launcher --disallowedTools AskUserQuestion,EnterPlanMode,ExitPlanMode,WebFetch,WebSearch,Agent,Task --model",
                                 "--append-system-prompt-file prompts/roles/w2-fast.md")),
          f"up: each agent in its own capped scope, marked CCC_AGENT ({cmd[cmd.index('CCC_AGENT'):][:110]}…)")
    panes = read_json(team.PANES, {})
    tab = (read_json(team.TEAM, {}) or {}).get("tab")
    check(set(panes) == {"w2-fast", "w5-judge"} and len(fh.tabs) == 1 and len(fh.panes) == 2,
          f"up: one tab ({tab}), two named panes {panes}")
    check((read_json(team.TEAM, {}) or {}).get("launcher") == "fake-launcher", "up: team.json remembers --launcher")
    p_w2 = panes["w2-fast"]

    # supervise: w2-fast dies, its pane is back at the shell prompt -> relaunched in the SAME pane
    fh.crash(p_w2)
    fh.log.clear()
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    sv.tick()
    check(runs(fh) == [], "supervise: no relaunch on the first missing tick")
    sv.tick()
    check(runs(fh) == [p_w2] and not [e for e in fh.log if e[0] in ("split", "tab_create")],
          f"supervise: relaunched w2-fast in its own pane {p_w2}, no new pane")
    check(read_json(team.PANES, {}).get("w2-fast") == p_w2 and fh.panes[p_w2]["name"] == "w2-fast",
          "supervise: panes.json unchanged, agent renamed w2-fast")
    check(any(e[0] == "run" and e[1] == p_w2 and "-- fake-launcher " in e[2] for e in fh.log),
          "supervise: relaunch uses the launcher `up` was given")

    # the old pane is gone -> a new pane split from the team tab
    fh.pane_close(p_w2)
    fh.log.clear()
    team.up(["w2-fast"], False, None, False, pilot=False)
    new = read_json(team.PANES, {}).get("w2-fast")
    check(new != p_w2 and new in fh.panes and fh.panes[new]["tab"] == tab
          and any(e[0] == "split" for e in fh.log), f"up: old pane gone -> new pane {new} in the same tab")

    # a busy pane (something else in the foreground, no agent) is replaced, not orphaned
    fh.crash(new)
    fh.panes[new]["busy"] = True
    fh.log.clear()
    team.up(["w2-fast"], False, None, False, pilot=False)
    newer = read_json(team.PANES, {}).get("w2-fast")
    check(("close", new) in fh.log and newer != new and len(fh.panes) == 2,
          f"up: busy pane {new} closed and replaced by {newer} (no orphan)")

    # a live agent that only lost its name (/clear) is re-named, not relaunched
    fh.panes[newer]["name"] = None
    fh.log.clear()
    team.up(["w2-fast"], False, None, False, pilot=False)
    check(runs(fh) == [] and fh.panes[newer]["name"] == "w2-fast", "up: running agent without a name is re-named only")

    # herdr's session restore brought w2-fast back as a bare `claude --resume <id>`: relaunch in the same pane
    fh.log.clear()
    sv.tick()
    check(runs(fh) == [], "supervise: a correctly launched team is left alone")
    fh.bare(newer, "w2-fast", ["claude", "--resume", "sess-1"], {})
    seq = events.last_seq()
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    sv.tick()
    rc = run_cmds(fh)
    check(("keys", newer, ("esc",)) in fh.log and ("prompt", newer, "/exit") in fh.log and runs(fh) == [newer]
          and all(x in rc[0] for x in ("CCC_AGENT=w2-fast", "systemd-run", "prompts/roles/w2-fast.md",
                                       "--resume sess-1")),
          "restored-without-flags: Esc, /exit, then the proper launch in the SAME pane with --resume <same id>")
    ev = [e for e in events.read(after=seq, types=["health.restarted"]) if e.get("component") == "worker:w2-fast"]
    check(ev and ev[-1].get("reason") == "restored-without-flags" and "no role card" in ev[-1].get("detail", ""),
          f"restored-without-flags: health.restarted {{reason: restored-without-flags}} ({(ev or [{}])[-1].get('detail', '')[:70]})")
    check(read_json(team.PANES, {}).get("w2-fast") == newer and fh.panes[newer]["name"] == "w2-fast",
          "restored-without-flags: panes.json keeps the pane, agent renamed")
    t = read_json(team.TEAM, {})
    team.TEAM.write_text(__import__("json").dumps({**t, "launcher": "claude"}))
    good = {"argv": ["claude", "--model", "opus", "--append-system-prompt-file", "prompts/roles/w5-judge.md"],
            "env": {"CCC_AGENT": "w5-judge"},
            "unit": "ccc-agent-w5-judge-1.scope"}
    pil = {**good, "argv": ["claude", "--append-system-prompt-file", "prompts/roles/pilot.md"],
           "env": {"CCC_AGENT": "pilot"},
           "unit": "ccc-agent-pilot-1.scope"}
    check(team.launch_problems("w5-judge", good) == []
          and any("--mcp-config" in x for x in team.launch_problems("pilot", pil))
          and team.launch_problems("w5-judge", {**good, "env": None}) == []
          and team.launch_problems("w5-judge", {"argv": [], "env": {}}) == [],
          "launch check: role card, pilot --mcp-config; no action without evidence")
    team.TEAM.write_text(__import__("json").dumps(t))
    check(all(x in team.launch_cmd("w3-model", "opus", "medium", "claude", scoped=True)
              for x in ("MemoryMax=6G", "-- claude --disallowedTools AskUserQuestion,EnterPlanMode,ExitPlanMode,WebFetch,WebSearch,Agent,Task --model opus"))
          and "MemoryMax=3G" in team.launch_cmd("pilot", "sonnet", "high", None, scoped=True)
          and "systemd-run" not in team.launch_cmd("w2-fast", "opus", "medium", "claude", scoped=False),
          "launch: w3-model model_mem 6G, pilot pilot_mem, plain without scopes")
    os.environ["CCC_LIMIT_WORKER_MEM"] = "512M"
    check("MemoryMax=512M" in team.launch_cmd("w2-fast", "opus", "medium", "x", scoped=True),
          "limits: CCC_LIMIT_WORKER_MEM overrides contest.toml [limits]")
    del os.environ["CCC_LIMIT_WORKER_MEM"]
    sysd.scope_ok = lambda: False
    fh.crash(panes["w5-judge"])
    buf = io.StringIO()
    with redirect_stdout(buf):
        team.up(["w5-judge"], False, None, False, pilot=False)
    check("WARN: systemd-run --user --scope is not available" in buf.getvalue()
          and "systemd-run" not in run_cmds(fh)[-1], "up: no systemd scopes → plain launch with a WARN")
    sysd.scope_ok = lambda: True

    # the orchestrator (run/orch.json): repaired after a bare restore, never touched while healthy
    saved = team._claude_pid, team._proc_argv, team._proc_env
    os.environ["CLAUDE_CODE_SESSION_ID"] = "sess-reg"
    team._claude_pid = lambda: 4242
    team._proc_argv = lambda pid: ["claude", "--dangerously-skip-permissions", "--model", "opus", "--effort", "high",
                                   "-n", "ccc-orch-x", "--append-system-prompt-file", "prompts/roles/orchestrator.md"]
    team._proc_env = lambda pid: {}
    rec = team.orch_register()
    on_disk = read_json(team.ORCH, {})
    del os.environ["CLAUDE_CODE_SESSION_ID"]
    team._proc_argv = lambda pid: ["claude", "--resume", "sess-arg"]
    check(on_disk.get("pane_id") == "wT:pME" and on_disk.get("session_id") == "sess-reg" and rec["pid"] == 4242
          and rec["launcher"] == "claude" and rec["name"] == "ccc-orch-x" and rec["role_card"]
          and "--resume sess-reg" in rec["launch_cmd"] and "-n ccc-orch-x" in rec["launch_cmd"]
          and team.orch_register(dry_run=True)["session_id"] == "sess-arg",
          "orch-register: pane, session id (env, else --resume), claude pid, launcher, launch cmd")
    team._claude_pid, team._proc_argv, team._proc_env = saved
    otab, opane = fh.tab_create("wT", "/", "orch-tab")
    fh.pane_run(opane, team.orchestrator_cmd("fake-orch", "ccc-orch", prompt="", model="opus", effort="high"))
    orch = {"pane_id": opane, "session_id": "orch-sess", "pid": fh.process_info(opane)["foreground_process_group_id"],
            "launcher": "fake-orch", "name": "ccc-orch", "model": "opus", "effort": "high", "role_card": True}
    write_json(team.ORCH, orch)
    fh.log.clear()
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    sv.tick()
    write_json(team.ORCH, {**orch, "pid": 1})  # the session in the pane is not the registered pid, but has its role card
    sv.tick()
    fh.bare(opane, None, ["claude", "--resume", "someone-else"], {})
    sv.tick()
    check(not [e for e in fh.log if len(e) > 1 and e[1] == opane],
          "orchestrator: never touched while healthy (registered pid / role card), nor another session in its pane")
    fh.bare(opane, None, ["claude", "--resume", "orch-sess"], {})
    seq = events.last_seq()
    fh.log.clear()
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    sv.tick()
    cmd = next((e[2] for e in fh.log if e[0] == "run" and e[1] == opane), "")
    check(("keys", opane, ("esc",)) in fh.log and ("prompt", opane, "/exit") in fh.log
          and all(x in cmd for x in ("CCC_AGENT=orchestrator", "-- fake-orch --disallowedTools AskUserQuestion --model opus --effort high", "-n ccc-orch",
                                     "prompts/roles/orchestrator.md", "--resume orch-sess"))
          and ("prompt", opane, team.ORCH_RESTART_MSG) in fh.log,
          "orchestrator: bare restore → Esc, /exit, recorded launch + --resume <session_id> in the same pane, restart message")
    ev = [e for e in events.read(after=seq, types=["health.restarted"]) if e.get("component") == "orchestrator"]
    check(ev and ev[-1].get("reason") == "restored-without-flags", "orchestrator: health.restarted {reason: restored-without-flags}")
    fh.log.clear()
    sv.tick()
    check(not [e for e in fh.log if e[0] in ("run", "keys")], "orchestrator: left alone once repaired")
    fh.pane_close(opane)  # herdr renumbered the panes on restore: the bare session sits in another pane
    _, npane = fh.tab_create("wT", "/", "orch-tab-2")
    fh.bare(npane, None, ["claude", "--resume", "orch-sess"], {})
    fh.log.clear()
    health.Supervisor(restart_browser=False, restart_workers=True).tick()
    check(any(e[0] == "run" and e[1] == npane and "--resume orch-sess" in e[2] for e in fh.log)
          and read_json(team.ORCH, {}).get("pane_id") == npane,
          f"orchestrator: found by its session id in a renumbered pane {npane}, repaired there, orch.json updated")
    for t in [t for t, lab in fh.tabs.items() if lab.startswith("orch-tab")]:
        fh.tab_close(t)
    team.ORCH.unlink()
    fh.log.clear()

    # a usage limit: health.failed + one alert, no relaunch; cleared when the line is gone
    t = read_json(team.TEAM, {})
    p2 = read_json(team.PANES, {})["w2-fast"]
    for txt in ("You've used 70% of your weekly limit · resets Oct 28, 9pm · /usage-credits to keep going",
                '741 +LIMIT_RE = re.compile(r"You\'ve hit your|Usage limit reached|limit resets|/usage-credits")'):
        fh.panes[p2]["screen"] = txt
        check(team.limit_evidence(p2) is None, f"usage: not a limit (warning / code on screen): {txt[:40]}")
    fh.panes[p2]["screen"] = "some output\nYou've hit your limit · resets 3pm"
    fh.panes[p2]["status"] = "working"
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    seq = events.last_seq()
    fh.log.clear()
    sv.tick()
    check(not events.read(after=seq, types=["health.failed"]), "usage: a WORKING agent with limit text on screen is left alone")
    fh.panes[p2]["status"] = "idle"
    sv.tick()
    sv.tick()
    failed = [e for e in events.read(after=seq, types=["health.failed"]) if e.get("component") == "worker:w2-fast"]
    check(len(failed) == 1 and failed[0].get("reason") == "usage-limit" and runs(fh) == []
          and (team.RUN / "HUMAN-ALERT.txt").exists(), "usage: stuck on a limit → one health.failed + human alert, no relaunch")
    fh.panes[p2]["screen"] = ""
    sv.tick()
    check(sv.status.get("worker:w2-fast:usage") == "ok", "usage: limit line gone → ok again")
    tf = team.LEVELS / "l1" / "tasks" / "w2-fast.md"
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.write_text("task")
    check("--model fable" in team.launch_cmd("w2-fast", "fable", "high", "claude", scoped=True),
          "model names pass through (--model fable)")
    from harness.orch import common
    real = common.cfg
    common.cfg = lambda: {**real(), "workers": {**real()["workers"], "roster": [list(r) + (["other-cli 1"] if r[0] == "w1-forensics" else [])
                                                                              for r in real()["workers"]["roster"]]}}
    write_json(team.TEAM, {k: v for k, v in t.items() if k != "launcher"})
    check(team.effective_launcher("w1-forensics") == "other-cli 1" and team.effective_launcher("w4-detective") is None
          and "other-cli 1" in team.launch_cmd("w1-forensics", "sonnet", "high", team.effective_launcher("w1-forensics"),
                                                 scoped=True) and len(common.roster()[0]) == 3,
          "roster 4th field = that agent's launcher (w1-forensics); roster() stays 3 fields")
    common.cfg = real
    write_json(team.TEAM, t)
    # agent environment: no Claude Code self-update, thread caps, offline model hub (workers, pilot, orchestrator)
    for c in (team.launch_cmd("w3-model", "fable", "high", "claude", scoped=True),
              team.launch_cmd("pilot", "opus", "high", None, scoped=False), team.orchestrator_cmd("claude", scoped=True)):
        words = shlex.split(c.split(" && ", 1)[1])
        envw = words[:next(i for i, w in enumerate(words) if not re.fullmatch(r"[A-Z_]+=\S*", w))]
        from harness.orch import verify as _v
        cap = _v.thread_cap(_v.PANE_SHARE)
        check(all(x in envw for x in ("DISABLE_AUTOUPDATER=1", f"OMP_NUM_THREADS={cap}", f"MKL_NUM_THREADS={cap}",
                                      "HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1")),
              f"agent env before the command: DISABLE_AUTOUPDATER=1, thread caps, HF offline ({envw[0]})")

    # the orchestrator's process died (pane back at its shell / pane gone) → restarted with --resume, new pid recorded
    write_json(health.SV_STATE, {})
    dtab, dp = fh.tab_create("wT", "/", "orch-tab-d")
    fh.pane_run(dp, team.orchestrator_cmd("fake-orch", "ccc-orch", prompt="", model="opus", effort="high"))
    od = {"pane_id": dp, "session_id": "orch-d", "pid": fh.process_info(dp)["foreground_process_group_id"],
          "launcher": "fake-orch", "name": "ccc-orch", "model": "opus", "effort": "high", "role_card": True}
    write_json(team.ORCH, od)
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    fh.crash(dp)
    fh.log.clear()
    seq = events.last_seq()
    sv.tick()
    first = runs(fh)
    sv.tick()
    cmd = next((e[2] for e in fh.log if e[0] == "run" and e[1] == dp), "")
    rec = read_json(team.ORCH, {})
    ev = [e for e in events.read(after=seq, types=["health.restarted"]) if e.get("component") == "orchestrator"]
    check(first == [] and "--resume orch-d" in cmd and "prompts/roles/orchestrator.md" in cmd
          and ("prompt", dp, team.ORCH_RESTART_MSG) in fh.log and ev and ev[-1].get("reason") == "process-died"
          and rec.get("pane_id") == dp and rec.get("pid") == fh.panes[dp]["pid"],
          "orchestrator: process died → (2nd tick) recorded launch + --resume in the same pane, health.restarted "
          "process-died, orch.json pid = the new process")
    fh.log.clear()
    sv.tick()
    check(runs(fh) == [], "orchestrator: the restarted one is left alone")
    fh.tab_close(dtab)
    fh.log.clear()
    sv.tick()
    sv.tick()
    newtab = next((e[1] for e in fh.log if e[0] == "tab_create"), None)
    rec = read_json(team.ORCH, {})
    check(newtab and fh.tabs.get(newtab) == team.ORCH_TAB and rec.get("pane_id") in fh.panes_in_tab(newtab)
          and any(e[0] == "run" and "--resume orch-d" in e[2] for e in fh.log),
          "orchestrator: its pane is gone → restarted in a new ccc-orch tab, orch.json follows")
    ntab_pane = rec["pane_id"]
    otab3, other = fh.tab_create("wT", "/", "orch-tab-h")
    fh.pane_run(other, team.orchestrator_cmd("fake-orch", "ccc-orch", model="opus", effort="high"))  # started by hand
    fh.crash(ntab_pane)
    fh.log.clear()
    for _ in range(3):
        sv.tick()
    check(runs(fh) == [], "orchestrator: never a second one while another orchestrator session runs (by hand)")
    fh.tab_close(otab3)
    events.emit("contest.ended", slug="t")
    fh.log.clear()
    for _ in range(3):
        sv.tick()
    check(runs(fh) == [], "orchestrator: not restarted after contest.ended")
    fh.tab_close(newtab)
    team.ORCH.unlink(missing_ok=True)

    # the orchestrator stopped looping (idle, no THE WAIT, events pending) → one nudge, then HUMAN-ALERT
    write_json(health.SV_STATE, {})
    itab, ip = fh.tab_create("wT", "/", "orch-tab-i")
    fh.pane_run(ip, team.orchestrator_cmd("fake-orch", "ccc-orch", prompt="", model="opus", effort="high"))
    write_json(team.ORCH, {**od, "pane_id": ip, "pid": fh.panes[ip]["pid"]})
    saved_wait, saved_idle, saved_alert = team.orch_wait_running, health.ORCH_IDLE_S, health.ORCH_ALERT_S
    health.ORCH_IDLE_S, health.ORCH_ALERT_S = 0, 0
    events.emit("contest.running", slug="t")
    events.set_cursor("orch", events.last_seq())
    events.emit("worker.status", worker="w2-fast", level=1, state="candidate", summary="v1")
    (team.RUN / "HUMAN-ALERT.txt").unlink(missing_ok=True)
    sv = health.Supervisor(restart_browser=False, restart_workers=True)
    team.orch_wait_running = lambda: True
    fh.log.clear()
    sv.tick()
    check(not [e for e in fh.log if e[0] == "prompt" and e[1] == ip], "orchestrator idle: THE WAIT runs → left alone")
    team.orch_wait_running = lambda: False
    seq = events.last_seq()
    sv.tick()
    nud = [e for e in fh.log if e[0] == "prompt" and e[1] == ip and "THE WAIT is not running" in e[2]]
    warn = [e for e in events.read(after=seq, types=["health.warn"]) if e.get("component") == "orchestrator:idle"]
    check(len(nud) == 1 and warn and not (team.RUN / "HUMAN-ALERT.txt").exists(),
          "orchestrator idle: events pending, no THE WAIT → nudged once (health.warn orchestrator:idle)")
    sv.tick()
    sv.tick()
    nud = [e for e in fh.log if e[0] == "prompt" and e[1] == ip and "THE WAIT is not running" in e[2]]
    failed = [e for e in events.read(after=seq, types=["health.failed"]) if e.get("component") == "orchestrator:idle"]
    check(len(nud) == 1 and len(failed) == 1 and (team.RUN / "HUMAN-ALERT.txt").exists()
          and ("call", "notification", "show") in fh.log,
          "orchestrator idle: still stuck after the nudge → ONE HUMAN-ALERT + notification, no nudge loop")
    events.set_cursor("orch", events.last_seq())
    health.ORCH_IDLE_S = 60  # events this tick emits itself are fresh, not "pending for long"
    seq = events.last_seq()
    sv.tick()
    okev = [e for e in events.read(after=seq, types=["health.ok"]) if e.get("component") == "orchestrator:idle"]
    check(okev and "orch:idle_nudged" not in sv.flags, "orchestrator idle: cursor caught up → health.ok, state cleared")
    events.set_cursor("orch", events.last_seq())
    health.ORCH_IDLE_S = 0
    events.emit("contest.ended", slug="t")
    events.emit("worker.status", worker="w2-fast", level=1, state="idle", summary="x")
    fh.log.clear()
    sv.tick()
    check(not [e for e in fh.log if e[0] == "prompt" and e[1] == ip], "orchestrator idle: no nudge after contest.ended")
    team.orch_wait_running, health.ORCH_IDLE_S, health.ORCH_ALERT_S = saved_wait, saved_idle, saved_alert
    fh.tab_close(itab)
    team.ORCH.unlink(missing_ok=True)
    events.cursor_path("orch").unlink(missing_ok=True)
    write_json(health.SV_STATE, {})
    fh.log.clear()

    import shlex as _sh
    oc = _sh.split(team.orchestrator_cmd("claude", "ccc-orch", scoped=True).split(" && ", 1)[1])
    check("--disallowedTools AskUserQuestion,EnterPlanMode,ExitPlanMode,WebFetch,WebSearch,Agent,Task --model" in team.launch_cmd("w2-fast", "opus", "medium", "claude", scoped=True)
          and "--disallowedTools AskUserQuestion,EnterPlanMode,ExitPlanMode,WebFetch,WebSearch,Agent,Task" in team.launch_cmd("pilot", "sonnet", "high", None, scoped=True)
          and shlex.split(team.launch_cmd("w2-fast", "opus", "medium", "claude", scoped=True)).count("--strict-mcp-config") == 1
          and "--mcp-config" not in team.launch_cmd("w2-fast", "opus", "medium", "claude", scoped=True)
          and re.search(r"--mcp-config \S*pilot-mcp\.json --strict-mcp-config$", team.launch_cmd("pilot", "sonnet", "high", None, scoped=True))
          and oc[oc.index("--disallowedTools") + 1] == "AskUserQuestion" and oc[oc.index("--disallowedTools") + 2] == "--model"
          and oc[-1] == "Begin: cold start per your role card.",
          "no question dialogs: workers + pilot deny AskUserQuestion/EnterPlanMode/ExitPlanMode, the orchestrator "
          "AskUserQuestion (one value, before --model: the prompt stays the last argument)")

    # ./ccc relaunch w2-fast --model fable --effort max: same pane, same session, new model, task re-sent
    p2 = read_json(team.PANES, {})["w2-fast"]
    a2 = [x for x in fh.panes[p2]["argv"] if True]
    fh.panes[p2]["argv"] = [x for i, x in enumerate(a2) if x != "--resume" and (i == 0 or a2[i - 1] != "--resume")] + ["--resume", "sess-r"]
    fh.log.clear()
    out = team.relaunch("w2-fast", "fable", "max")
    cmd = next((e[2] for e in fh.log if e[0] == "run" and e[1] == p2), "")
    check(("prompt", p2, "/exit") in fh.log and "--model fable --effort max" in cmd and "--resume sess-r" in cmd
          and any(e[0] == "prompt" and "you were restarted; read" in str(e[2]) for e in fh.log)
          and read_json(team.PANES, {})["w2-fast"] == p2,
          f"relaunch: same pane, --resume sess-r, --model fable --effort max, task re-sent ({out[:60]}…)")
    check("--model fable --effort max" in team.launch_cmd("w2-fast", "opus", "medium", "claude", scoped=True),
          "relaunch: the override sticks for later restarts (run/overrides.json)")
    team.OVERRIDES.unlink(missing_ok=True)

    # herdr names are global: an agent with our name in another checkout (a rehearsal worktree) is never ours
    ftab, fpane = fh.tab_create("wT", "/", "other-team")
    fh.pane_run(fpane, "claude")
    fh.panes[fpane].update(name="w1-forensics", cwd="/srv/other/checkout")
    try:
        team.up(["w1-forensics"], False, None, False, pilot=False)
        refused = False
    except team.OrchError as exc:
        refused = "taken by another team running in /srv/other/checkout" in str(exc)
    check(refused and fh.panes[fpane]["name"] == "w1-forensics" and "w1-forensics" not in read_json(team.PANES, {}),
          "up: refuses an agent name held by another checkout's team (never adopts or renames it)")
    check(health.workers_probe()["w1-forensics"][0] == "absent", "supervise: another checkout's same-named agent is not ours")
    fh.tab_close(ftab)

    # down: /exit to every agent, then the whole tab closes, orphan panes included
    orphan = fh.pane_split(newer, "down", "/")
    fh.log.clear()
    team.down(None)
    exits = [e[1] for e in fh.log if e[0] == "prompt" and e[2] == "/exit"]
    check(sorted(exits) == sorted([newer, panes["w5-judge"]]), f"down: /exit sent to both agents {exits}")
    check(("tab_close", tab) in fh.log and not fh.tabs and not fh.panes,
          f"down: tab {tab} closed with the orphan {orphan}; nothing left")
    check(not team.PANES.exists() and not team.TEAM.exists(), "down: panes.json and team.json removed")

    # safety: never close the tab holding the caller's pane, or a tab id that now carries another label
    for case in ("own", "label"):
        fh2 = FakeHerdr()
        fh2.install()
        team.up(["w5-judge"], False, "fake-launcher", False, pilot=False)
        t2 = read_json(team.TEAM, {})["tab"]
        if case == "own":
            fh2.panes["wT:pME"] = {"tab": t2, "agent": None, "name": None, "busy": False}
        else:
            fh2.tabs[t2] = "someone-elses-tab"
        fh2.log.clear()
        team.down(None)
        check(("tab_close", t2) not in fh2.log and ("close", "wT:pME") not in fh2.log,
              f"down: tab kept when it {'holds the caller pane' if case == 'own' else 'has another label'}")
        team.PANES.unlink(missing_ok=True)
        team.TEAM.unlink(missing_ok=True)

    print(f"\nteam panes: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_TEAM_TMP"], ignore_errors=True)
    sys.exit(rc)
