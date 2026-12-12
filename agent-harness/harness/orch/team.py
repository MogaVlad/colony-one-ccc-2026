"""`up`, `down`, `statusd`, `say`: the herdr worker team.

run/panes.json  {name: pane_id}            panes this harness created; a dead worker is relaunched in its own pane
run/team.json   {tab, workspace, label, started, launcher}  the workers tab (down closes it, orphan panes included)
run/statusd.pid / statusd.log / statusd-state.json
"""
from __future__ import annotations

import fcntl
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from .. import events
from ..config import LEVELS, ROOT, RUN, cfg, current_level
from . import herdr, sysd
from .common import PILOT, OrchError, PY, members, now_iso, read_json, rel, roster_launcher, write_json

PANES = RUN / "panes.json"
TEAM = RUN / "team.json"
PID = RUN / "statusd.pid"
SD_STATE = RUN / "statusd-state.json"
SD_LOCK = RUN / "statusd.lock"
WORKING_SUMMARY_EVERY_S = 180  # summary-only changes while "working" are rate-limited per worker
# no question dialogs (a worker blocked at AskUserQuestion stalls; supervise's "blocked" handling is the backup). One
# comma-separated value right after the launcher: the flag is variadic and must not swallow a trailing prompt.
# + no web tools / subagents for workers, pilot and explorers (CLAUDE.md forbids them; this enforces it)
AGENT_DENY = "AskUserQuestion,EnterPlanMode,ExitPlanMode,WebFetch,WebSearch,Agent,Task"
ORCH_DENY = "AskUserQuestion"
AGENT_KINDS = ("claude", "codex")  # herdr agent kinds this harness launches (w6-codex runs the codex CLI)
PASSTHROUGH_ENV = ("CCC_RUN_DIR", "CCC_LEVELS_DIR", "CCC_STATE_FILE")  # a test/rehearsal team works in its own dirs
# every agent session we launch (and what it starts: solvers, experiments): no Claude Code self-update mid-contest (a new
# release only reaches sessions started after it, i.e. repairs/explorers: one CLI version all day), plus
# verify.pane_env(): BLAS/OpenMP thread caps (12 agents on 16 cores) and pretrained models from the local cache only


def agent_env() -> list[str]:
    from .verify import pane_env
    return ["DISABLE_AUTOUPDATER=1", *(f"{k}={v}" for k, v in pane_env().items())]


def pilot_mcp_config() -> str:
    """prompts/pilot-mcp.json targets CDP 9222; for any other port (tests) write run/pilot-mcp.json with that port."""
    port = int(os.environ.get("CCC_CDP_PORT") or cfg().get("browser", {}).get("cdp_port", 9222))
    src = ROOT / "prompts" / "pilot-mcp.json"
    if port == 9222 and RUN.resolve() == (ROOT / "run").resolve():
        return "prompts/pilot-mcp.json"
    text = src.read_text(encoding="utf-8").replace("127.0.0.1:9222", f"127.0.0.1:{port}")
    text = text.replace('"run/pilot"', f'"{RUN / "pilot"}"')
    dst = RUN / "pilot-mcp.json"
    RUN.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    return str(dst)


def launcher_argv(launcher: str | None) -> list[str]:
    """The launcher as program + args (shell aliases cannot run under systemd-run), default [workers] launcher."""
    return shlex.split(launcher or cfg()["workers"].get("launcher", "claude"))


def effective_launcher(name: str) -> str | None:
    """Which launcher this agent runs with: `up --launcher` (team.json) > the roster's 4th field > [pilot] launcher >
    None (= [workers] launcher)."""
    t = (read_json(TEAM, {}) or {}).get("launcher")
    return t or roster_launcher(name) or (cfg().get("pilot", {}).get("launcher") if name == PILOT else None)


OVERRIDES = RUN / "overrides.json"  # {name: {model, effort}} from `./ccc relaunch`: later restarts keep them


def effective_model(name: str, model: str, effort: str) -> tuple[str, str]:
    o = (read_json(OVERRIDES, {}) or {}).get(name) or {}
    return o.get("model") or model, o.get("effort") or effort


def role_mem(name: str) -> str:
    return sysd.limit("model_mem" if name == "w3-model" else "pilot_mem" if name == PILOT else "worker_mem")


def codex_home() -> Path | None:
    """~/.codex-ccc when it holds an API-key login (auth.json): then CODEX_HOME points there."""
    p = Path.home() / ".codex-ccc"
    return p if (p / "auth.json").exists() else None


def codex_model(model: str) -> str:
    """"auto": gpt-6-astra with the API-key login (rejected on a ChatGPT login), else gpt-6-luna."""
    return ("gpt-6-astra" if codex_home() else "gpt-6-luna") if model == "auto" else model


def ensure_codex_trust() -> str | None:
    """Codex asks "Trust this folder?" on its first run in a repo and the pane blocks (herdr then refuses prompts):
    add the entry its own dialog writes, [projects."<repo>"] trust_level = "trusted", to $CODEX_HOME/config.toml."""
    cfgp = (codex_home() or Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")) / "config.toml"
    key = f'[projects."{ROOT.resolve()}"]'
    text = cfgp.read_text(encoding="utf-8") if cfgp.exists() else ""
    if key in text:
        return None
    cfgp.parent.mkdir(parents=True, exist_ok=True)
    with open(cfgp, "a", encoding="utf-8") as f:
        f.write(("\n" if text and not text.endswith("\n") else "") + f'\n{key}\ntrust_level = "trusted"\n')
    return str(cfgp)


def is_codex(name: str, launcher: str | None = None) -> bool:
    return (launcher or effective_launcher(name)) == "codex"


def codex_argv(model: str, effort: str, resume: str | None = None) -> list[str]:
    flags = ["--dangerously-bypass-approvals-and-sandbox", "-m", codex_model(model), "-c",
             f"model_reasoning_effort={effort}"]
    exe = shutil.which("codex") or "codex"
    return [exe, "resume", resume, *flags] if resume else [exe, *flags]


def agent_argv(name: str, model: str, effort: str, launcher: str | None = None, resume: str | None = None) -> list[str]:
    if launcher == "codex":  # no system-prompt flag: dispatch puts the role card at the top of every task file
        return codex_argv(model, effort, resume)
    if name == PILOT:
        launcher = launcher or cfg().get("pilot", {}).get("launcher")
    argv = launcher_argv(launcher) + ["--disallowedTools", AGENT_DENY, "--model", model, "--effort", effort,
                                      "-n", f"ccc-{name}", "--append-system-prompt-file", f"prompts/roles/{name}.md"]
    if name == PILOT:
        argv += ["--mcp-config", pilot_mcp_config(), "--strict-mcp-config"]
    else:  # no MCP servers at all (claude.ai connectors included): only the pilot drives a browser
        argv += ["--strict-mcp-config"]
    return argv + (["--resume", resume] if resume else [])


def launch_cmd(name: str, model: str, effort: str, launcher: str | None = None, resume: str | None = None,
               scoped: bool | None = None) -> str:
    """The line typed into an agent's pane: cd to the repo, CCC_AGENT=<name> (marks a session ./ccc up started;
    supervise tells it from a bare `claude --resume` brought back by herdr's session restore), and the agent in its
    own memory-capped scope ccc-agent-<name>-<ms> (OOMPolicy=continue: a runaway process is killed alone)."""
    scoped = sysd.scope_ok() if scoped is None else scoped
    model, effort = effective_model(name, model, effort)
    pre = sysd.scope_argv(f"ccc-agent-{name}-{sysd.unit_stamp()}", role_mem(name)) if scoped else []
    env = ([f"CCC_AGENT={name}", *agent_env()]
           + [f"{k}={shlex.quote(os.environ[k])}" for k in PASSTHROUGH_ENV if os.environ.get(k)])
    if launcher == "codex" and codex_home():
        env.append(f"CODEX_HOME={shlex.quote(str(codex_home()))}")
    return (f"cd {shlex.quote(str(ROOT))} && {' '.join(env)} "
            + shlex.join(pre + agent_argv(name, model, effort, launcher, resume)))


RESUME_PROMPT = ("You were restarted (session resumed). Do cold-start steps 5-6 of your role card (catch up with the "
                 "--cursor orch wait, then start THE WAIT) and continue where you were.")


def orchestrator_cmd(launcher: str | None = None, name: str = "ccc-orch", prompt: str | None = None,
                     scoped: bool | None = None, resume: str | None = None, model: str | None = None,
                     effort: str | None = None) -> str:
    """The orchestrator's launch line (`./ccc orch-cmd`): its own scope (orch_mem).
    resume: the session id after a restart (herdr's restore brings it back without its flags). prompt "" = none."""
    o = cfg().get("orchestrator", {})
    scoped = sysd.scope_ok() if scoped is None else scoped
    pre = sysd.scope_argv(f"ccc-agent-orch-{sysd.unit_stamp()}", sysd.limit("orch_mem")) if scoped else []
    argv = launcher_argv(launcher or o.get("launcher", "claude")) + [
        "--disallowedTools", ORCH_DENY, "--model", model or o.get("model", "opus"), "--effort", effort or o.get("effort", "high"), "-n", name,
        "--append-system-prompt-file", "prompts/roles/orchestrator.md"] + (["--resume", resume] if resume else [])
    if prompt != "":
        argv.append(prompt or (RESUME_PROMPT if resume else "Begin: cold start per your role card."))
    return f"cd {shlex.quote(str(ROOT))} && CCC_AGENT=orchestrator {' '.join(agent_env())} " + shlex.join(pre + argv)


# ---------------------------------------------------------------- up

def _layout(count: int, tab_pane: str | None, ws: str, label: str) -> tuple[str | None, list[str]]:
    """Create panes: a new tab split into two columns (left gets ceil(n/2)), or splits of an existing pane."""
    cwd = str(ROOT)
    if tab_pane is None:
        tab, root = herdr.tab_create(ws, cwd, label)
        panes, left, right = [root], [root], []
        for i in range(1, count):
            if i == 1:
                p = herdr.pane_split(root, "right", cwd)
                right.append(p)
            elif i % 2 == 0:
                p = herdr.pane_split(left[-1], "down", cwd)
                left.append(p)
            else:
                p = herdr.pane_split(right[-1], "down", cwd)
                right.append(p)
            panes.append(p)
        return tab, panes
    panes, last = [], tab_pane
    for _ in range(count):
        last = herdr.pane_split(last, "down", cwd)
        panes.append(last)
    return None, panes


def foreign_cwd(pane: str) -> str | None:
    """The agent's cwd when it runs outside this checkout (another worktree's team), else None (ours, or unknown)."""
    procs = (herdr.process_info(pane) or {}).get("foreground_processes") or []
    cwd = next((p.get("cwd") for p in procs if p.get("cwd")), None)
    if not cwd:
        return None
    root = ROOT.resolve()
    try:
        Path(cwd).resolve().relative_to(root)
        return None
    except ValueError:
        return cwd


def _wait_agent(pane: str, timeout: float = 90) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        a = herdr.by_pane().get(pane)
        if a and a.get("agent") in AGENT_KINDS:
            return a
        time.sleep(1)
    return None


def _wait_ready(name: str, timeout: float = 60) -> str | None:
    deadline = time.monotonic() + timeout
    st = None
    while time.monotonic() < deadline:
        a = herdr.by_name().get(name)
        st = a.get("agent_status") if a else None
        if a and (a.get("interactive_ready") or st in ("idle", "done")):
            return st or "ready"
        if st == "blocked":
            return st
        time.sleep(1)
    return st


def up(only: list[str] | None, dry_run: bool, launcher: str | None, warmup: bool, pilot: bool = True) -> int:
    ros = [r for r in members(pilot) if not only or r[0] in only]
    label = cfg()["workers"].get("tab_label", "ccc-workers")
    if dry_run:
        print(f"herdr tab create --workspace $HERDR_WORKSPACE_ID --cwd {ROOT} --label {label} --no-focus")
        print(f"herdr pane split … ({len(ros)} panes, two columns, --cwd {ROOT} --no-focus)")
        for name, model, effort in ros:
            print(f"herdr pane run <pane-{name}> \"{launch_cmd(name, model, effort, launcher or effective_launcher(name))}\"")
            print(f"  wait for a claude agent in that pane (interactive_ready / idle), then: herdr agent rename <pane-{name}> {name}")
        print(f"write {rel(PANES)}; start statusd ({rel(PID)})")
        return 0
    if not herdr.available():
        raise OrchError("not inside herdr (HERDR_ENV != 1) or CCC_NO_HERDR is set")
    ws = os.environ.get("HERDR_WORKSPACE_ID")
    if not ws:
        raise OrchError("HERDR_WORKSPACE_ID is not set")
    for name, *_ in ros:
        if not (ROOT / "prompts" / "roles" / f"{name}.md").exists():
            raise OrchError(f"missing role card prompts/roles/{name}.md")
    if any(is_codex(r[0], launcher) for r in ros) and not shutil.which("codex"):
        print("  WARN: the codex CLI is not installed: skipping " + ", ".join(r[0] for r in ros if is_codex(r[0], launcher)))
        ros = [r for r in ros if not is_codex(r[0], launcher)]
    if any(is_codex(r[0], launcher) for r in ros):
        added = ensure_codex_trust()
        if added:
            print(f"  codex: trusted {ROOT} in {added} (else its first-run dialog blocks the pane)")
    panes = read_json(PANES, {}) or {}
    team = read_json(TEAM, {}) or {}
    # launcher: only an explicit `up --launcher` applies to all; otherwise each agent's own (effective_launcher)
    scoped = sysd.scope_ok()
    if not scoped:
        print("  WARN: systemd-run --user --scope is not available" + (" (CCC_NO_SYSTEMD)" if sysd.disabled() else "")
              + ": agents start WITHOUT memory caps; one runaway process can take every pane down")
    live = herdr.by_name()
    todo = []
    for name, model, effort in ros:
        other = foreign_cwd(live[name]["pane_id"]) if name in live else None
        if other:  # herdr agent names are global: never adopt (or steal the name of) another checkout's agent
            raise OrchError(f"herdr agent name {name} is taken by another team running in {other} (pane "
                            f"{live[name]['pane_id']}); stop that team first (herdr names are global)")
        if name in live:
            print(f"  {name}: already running in {live[name]['pane_id']} ({live[name].get('agent_status')})")
            panes[name] = live[name]["pane_id"]
        elif ensure_named(name, live):  # claude still runs in its recorded pane, only the name was dropped
            print(f"  {name}: already running in {panes[name]} (name re-applied)")
        else:
            todo.append((name, model, effort))
    # a worker whose claude died leaves its pane at a shell prompt: relaunch there, a new pane only if it is gone
    launch, fresh = [], []
    for item in todo:
        old = panes.get(item[0])
        if old and herdr.pane_exists(old):
            if herdr.shell_idle(old):
                launch.append((item, old, "relaunching in its pane"))
                continue
            try:  # something else holds the pane (hung process): replace it rather than leave an orphan
                herdr.pane_close(old)
                print(f"  {item[0]}: closed busy pane {old}")
            except herdr.HerdrError as exc:
                print(f"  {item[0]}: close busy pane {old}: {exc}")
        fresh.append(item)
    if fresh:
        anchor = None
        if team.get("tab") and herdr.tab_exists(team["tab"]):
            anchor = next((p for p in reversed(list(panes.values())) if herdr.pane_exists(p)), None)
        tab, new_panes = _layout(len(fresh), anchor, ws, label)
        if tab:
            team = {"tab": tab, "workspace": ws, "label": label, "started": now_iso()}
        launch += [(item, pane, "launching in") for item, pane in zip(fresh, new_panes)]
    if launcher and team.get("launcher") != launcher:
        team["launcher"] = launcher
    if team and launch:
        team.update(scoped=scoped, agent_marker=True)  # supervise checks launched sessions against these
    if team:
        write_json(TEAM, team)
    if launch:
        for (name, model, effort), pane, how in launch:
            panes[name] = pane
            write_json(PANES, panes)
            herdr.pane_run(pane, launch_cmd(name, model, effort, launcher or effective_launcher(name), scoped=scoped))
            print(f"  {name}: {how} {pane} ({model}/{effort}"
                  + (f", MemoryMax {role_mem(name)}" if scoped else ", no memory cap") + ") …", flush=True)
        for (name, model, effort), pane, _ in launch:
            a = _wait_agent(pane)
            if not a:
                print(f"  {name}: NO claude agent detected in {pane} after 90 s — check the pane (herdr pane read {pane})")
                continue
            try:
                herdr.rename(pane, name)
            except herdr.HerdrError as exc:
                print(f"  {name}: rename failed: {exc}")
                continue
            st = _wait_ready(name)
            print(f"  {name}: {pane} {st}" + ("  ← BLOCKED at startup: look at the pane" if st == "blocked" else ""))
    write_json(PANES, panes)
    start_statusd()
    from . import autopilot
    if not autopilot.OFF.exists():
        autopilot.start()
    if not os.environ.get("CCC_SUPERVISE_CHILD"):  # supervise relaunching one worker must not start a 2nd supervisor
        from .health import start_supervise
        start_supervise()
    if warmup:
        for name, *_ in ros:
            try:
                herdr.prompt(name, f"Read CLAUDE.md and STATE.md, then reply with exactly: READY {name}")
            except herdr.HerdrError as exc:
                print(f"  warmup {name}: {exc}")
    from .health import read_pid as sv_pid
    print(f"panes: {rel(PANES)}  ·  statusd pid {read_pid()}  ·  supervise pid {sv_pid()}")
    if not os.environ.get("CCC_SUPERVISE_CHILD"):
        print(f"orchestrator (if not running yet): {orchestrator_cmd()}")
    return 0


def _our_tab() -> str | None:
    """The workers tab `up` created (run/team.json) if it still exists under our label and does not hold the
    caller's own pane (never close the orchestrator's tab)."""
    team = read_json(TEAM, {}) or {}
    tab = team.get("tab")
    info = herdr.tab_get(tab) if tab else None
    if info is None:
        return None
    label = team.get("label") or cfg()["workers"].get("tab_label", "ccc-workers")
    if info.get("label") not in (None, label):  # the id now belongs to some other tab
        return None
    if tab == os.environ.get("HERDR_TAB_ID") or os.environ.get("HERDR_PANE_ID") in herdr.panes_in_tab(tab):
        return None
    return tab


def down(only: list[str] | None) -> int:
    from .health import stop_supervise
    panes = read_json(PANES, {}) or {}
    sel = {k: v for k, v in panes.items() if not only or k in only}
    if not only:
        print("supervise stopped" if stop_supervise() else "supervise not running")
    else:  # keep supervising the rest, but forget these panes first so it does not relaunch them
        write_json(PANES, {k: v for k, v in panes.items() if k not in sel})
    if not sel:
        print("no panes recorded in run/panes.json")
    if herdr.available():
        tab = _our_tab() if not only else None
        tab_panes = herdr.panes_in_tab(tab) if tab else []
        targets = dict(sel) | {f"(orphan {p})": p for p in tab_panes if p not in sel.values()}
        bp = herdr.by_pane()
        for name, pane in targets.items():
            if pane in bp and bp[pane].get("agent") in AGENT_KINDS:
                quit_cmd = "/quit" if bp[pane].get("agent") == "codex" else "/exit"
                try:
                    herdr.prompt(pane, quit_cmd)
                    print(f"  {name}: {quit_cmd} sent")
                except herdr.HerdrError as exc:
                    print(f"  {name}: {quit_cmd} failed: {exc}")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and any(p in herdr.by_pane() for p in targets.values()):
            time.sleep(1)
        if tab:  # the whole tab `up` created, orphan panes included
            try:
                herdr.tab_close(tab)
                print(f"  closed tab {tab} ({len(tab_panes)} pane(s): {', '.join(targets)})")
            except herdr.HerdrError as exc:
                print(f"  close tab {tab}: {exc}")
                tab = None
        for name, pane in sel.items():
            if (tab and pane in tab_panes) or pane == os.environ.get("HERDR_PANE_ID") or not herdr.pane_exists(pane):
                continue
            try:
                herdr.pane_close(pane)
                print(f"  {name}: closed {pane}")
            except herdr.HerdrError as exc:
                print(f"  {name}: close {pane}: {exc}")
    rest = {k: v for k, v in panes.items() if k not in sel}
    if rest:
        write_json(PANES, rest)
    else:
        PANES.unlink(missing_ok=True)
        TEAM.unlink(missing_ok=True)
        stop_statusd()
        from . import autopilot
        stop_daemon("ccc-autopilot", autopilot.PID, autopilot.read_pid)  # not autopilot.stop(): the next up restarts it
    return 0


def ensure_named(name: str, live: dict | None = None) -> str | None:
    """Return a target for worker `name`. `/clear` or a restart makes herdr drop the agent name: re-apply it to the pane
    recorded in run/panes.json when that pane still hosts a claude agent."""
    live = live if live is not None else herdr.by_name()
    if name in live:
        return name
    pane = (read_json(PANES, {}) or {}).get(name)
    if not pane:
        return None
    a = herdr.by_pane().get(pane)
    if not a or a.get("agent") not in AGENT_KINDS:
        return None
    try:
        herdr.rename(pane, name)
        return name
    except herdr.HerdrError:
        return pane


# ---------------------------------------------------------------- sessions restored without their launch flags

def _proc_env(pid: int) -> dict | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    return dict(x.split("=", 1) for x in raw.decode("utf-8", "replace").split("\0") if "=" in x)


def agent_proc(pane: str) -> dict | None:
    """The agent process in a pane: {pid, pgid, shell, argv, env (None if unreadable), unit}; None at a shell prompt."""
    info = herdr.process_info(pane)
    procs = (info or {}).get("foreground_processes") or []
    pgid = (info or {}).get("foreground_process_group_id")
    if not procs or pgid == info.get("shell_pid"):
        return None
    p = (next((x for x in procs if x.get("name") in AGENT_KINDS), None)
         or next((x for x in procs if x.get("pid") == pgid), procs[0]))
    pid = p.get("pid")
    return {"pid": pid, "pgid": pgid, "shell": info.get("shell_pid"), "argv": list(p.get("argv") or []),
            "env": _proc_env(pid) if pid else None, "unit": sysd.unit_of_pid(pid)}


def launch_problems(name: str, proc: dict) -> list[str]:
    """What is wrong with a running agent's launch, e.g. after herdr's session restore relaunched it as a bare
    `claude --resume <id>`: no role card, pilot without its browser MCP, no
    CCC_AGENT marker, not in its memory scope. [] = fine or unknown (never act on missing evidence)."""
    argv, env = proc.get("argv") or [], proc.get("env")
    if not argv:
        return []
    team = read_json(TEAM, {}) or {}
    out = []
    if is_codex(name):
        if "--dangerously-bypass-approvals-and-sandbox" not in argv or "-m" not in argv:
            out.append("codex without its launch flags (bypass / model)")
    elif f"prompts/roles/{name}.md" not in argv:
        out.append("no role card (--append-system-prompt-file)")
    if name == PILOT and "--mcp-config" not in argv:
        out.append("no --mcp-config (browser tools)")
    if env is not None:
        if team.get("agent_marker") and env.get("CCC_AGENT") != name:
            out.append("not started by ./ccc up (no CCC_AGENT)")
    if team.get("scoped") and proc.get("unit") is not None and not str(proc["unit"]).startswith(f"ccc-agent-{name}-"):
        out.append(f"not in its memory scope (in {proc['unit']})")
    return out


def codex_session(pid: int | None) -> str | None:
    """The session id of a running codex: the rollout-…-<uuid>.jsonl it has open (under $CODEX_HOME/sessions)."""
    try:
        fds = list(Path(f"/proc/{pid}/fd").iterdir())
    except (OSError, TypeError):
        return None
    for fd in fds:
        try:
            m = re.search(r"rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$",
                          os.readlink(fd))
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def resume_id(argv: list[str]) -> str | None:
    if len(argv) > 2 and Path(argv[0]).name == "codex" and argv[1] == "resume" and not argv[2].startswith("-"):
        return argv[2]
    for i, a in enumerate(argv):
        if a in ("--resume", "-r") and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
            return argv[i + 1]
        if a.startswith("--resume="):
            return a.split("=", 1)[1]
    return None


def _wait_shell(pane: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if herdr.shell_idle(pane):
            return True
        time.sleep(0.5)
    return bool(herdr.shell_idle(pane))


def exit_agent(pane: str, proc: dict) -> bool:
    """Esc, /exit, wait for the pane's shell prompt; SIGTERM then SIGKILL the agent's process group as a fallback."""
    quit_cmd = "/quit" if Path((proc.get("argv") or [""])[0]).name == "codex" else "/exit"
    for send in (lambda: herdr.send_keys(pane, "esc"), lambda: herdr.prompt(pane, quit_cmd)):
        try:
            send()
        except herdr.HerdrError:  # herdr refuses a self-reported (fake) agent: the signal fallback below handles it
            pass
        time.sleep(0.5)
    if _wait_shell(pane, 20):
        return True
    pg = proc.get("pgid") or proc.get("pid")
    if not pg or pg in (os.getpgid(0), proc.get("shell")):
        return False
    for sig, wait in ((signal.SIGTERM, 8), (signal.SIGKILL, 5)):
        try:
            os.killpg(pg, sig)
        except OSError:
            pass
        if _wait_shell(pane, wait):
            return True
    return False


def relaunch_in_pane(name: str, pane: str, proc: dict) -> tuple[bool, str]:
    """Exit a wrongly launched session (Esc, /exit, wait for the shell prompt; SIGTERM/SIGKILL its process group as a
    fallback) and start it again in the SAME pane with its proper flags and --resume <same session id>."""
    roster = {r[0]: r for r in members(True)}
    if name not in roster:
        return False, f"{name} is not in the roster"
    _, model, effort = roster[name]
    rid = resume_id(proc.get("argv") or []) or (codex_session(proc.get("pid")) if is_codex(name) else None)
    if not exit_agent(pane, proc):
        return False, f"{name}: pane {pane} did not return to its shell prompt"
    team = read_json(TEAM, {}) or {}
    herdr.pane_run(pane, launch_cmd(name, model, effort, effective_launcher(name), resume=rid,
                                    scoped=team.get("scoped", sysd.scope_ok())))
    panes = read_json(PANES, {}) or {}
    panes[name] = pane
    write_json(PANES, panes)
    if not _wait_agent(pane):
        return False, f"{name}: no claude agent in {pane} after the relaunch"
    try:
        herdr.rename(pane, name)
    except herdr.HerdrError as exc:
        return False, f"{name}: relaunched in {pane}, rename failed: {exc}"
    return True, f"{name} relaunched in {pane} with its launch flags" + (f", --resume {rid}" if rid else
                                                                        " (no session id: fresh session)")


# ---------------------------------------------------------------- the orchestrator (single point of failure)

ORCH = RUN / "orch.json"
ORCH_RESTART_MSG = ("You were restarted: re-read your role card cold-start step 5-6 (catch up on events with --cursor "
                    "orch) and continue.")


def _proc_argv(pid: int) -> list[str]:
    try:
        return [x for x in Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", "replace").split("\0") if x]
    except OSError:
        return []


def _parent(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _claude_pid() -> int | None:
    """The claude process this command runs under: $CLAUDE_PID (set for its tools), else the nearest ancestor named claude."""
    env = os.environ.get("CLAUDE_PID")
    if env and env.isdigit() and _proc_argv(int(env)):
        return int(env)
    pid = os.getppid()
    while pid > 1:
        argv = _proc_argv(pid)
        if argv and Path(argv[0]).name == "claude":
            return pid
        pid = _parent(pid)
    return None


def _flag(argv: list[str], *names: str) -> str | None:
    for i, a in enumerate(argv[:-1]):
        if a in names:
            return argv[i + 1]
    return None


def orch_register(launcher: str | None = None, dry_run: bool = False) -> dict:
    """Record the running orchestrator in run/orch.json {pane_id, session_id, launch_cmd, …} so supervise can repair its
    pane after a herdr restore. Run by the orchestrator itself (cold start step 0): it reads its own claude process."""
    pane = os.environ.get("HERDR_PANE_ID")
    if not pane:
        raise OrchError("not inside a herdr pane (HERDR_PANE_ID unset)")
    pid = _claude_pid()
    if not pid:
        raise OrchError("no claude process above this command (run it from the orchestrator's Bash tool)")
    argv = _proc_argv(pid)
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or resume_id(argv)
    if not sid:
        sid = (read_json(Path.home() / ".claude" / "sessions" / f"{pid}.json", {}) or {}).get("sessionId")
    if not sid:
        raise OrchError(f"cannot tell the session id of claude pid {pid} (no CLAUDE_CODE_SESSION_ID, no --resume)")
    launcher = launcher or "claude"
    rec = {"pane_id": pane, "session_id": sid, "pid": pid, "launcher": launcher,
           "name": _flag(argv, "-n", "--name") or "ccc-orch", "model": _flag(argv, "--model"),
           "effort": _flag(argv, "--effort"), "role_card": "prompts/roles/orchestrator.md" in argv, "registered_at": now_iso()}
    rec["launch_cmd"] = orchestrator_cmd(launcher, rec["name"], prompt="", resume=sid, model=rec["model"],
                                         effort=rec["effort"])
    if not dry_run:
        write_json(ORCH, rec)
    return rec


def _is_orch(orch: dict, proc: dict | None) -> bool:
    """Only a process that is demonstrably the orchestrator: the registered pid, its role card, or a session that
    resumes the registered session id (what herdr's restore runs). Anything else in that pane is not ours."""
    argv = (proc or {}).get("argv") or []
    return bool(proc) and (proc.get("pid") == orch.get("pid") or "prompts/roles/orchestrator.md" in argv
                           or resume_id(argv) == orch.get("session_id"))


def find_orch(orch: dict) -> tuple[str | None, dict | None]:
    """(pane, agent process) of the registered orchestrator: its recorded pane, else any pane whose agent resumes its
    session id (herdr's restore may renumber panes)."""
    pane = orch.get("pane_id")
    proc = agent_proc(pane) if pane else None
    if _is_orch(orch, proc):
        return pane, proc
    for p in herdr.pane_ids():
        pr = agent_proc(p)
        if pr and resume_id(pr.get("argv") or []) == orch.get("session_id"):
            return p, pr
    return None, None


def orch_problems(orch: dict, proc: dict) -> list[str]:
    """[] for a healthy orchestrator (the registered process itself, or a session with the role card); a
    bare restored one: no role card. Unknown → [] (never touch it)."""
    if proc.get("pid") == orch.get("pid") or not proc.get("argv"):
        return []
    out = []
    if "prompts/roles/orchestrator.md" not in proc["argv"]:
        out.append("no role card (--append-system-prompt-file)")
    return out


def _wait_pane_ready(pane: str, timeout: float = 60) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        a = herdr.by_pane().get(pane)
        if a and (a.get("interactive_ready") or a.get("agent_status") in ("idle", "done")):
            return True
        time.sleep(1)
    return False


def relaunch_orchestrator(orch: dict, pane: str, proc: dict) -> tuple[bool, str]:
    """Exit the bare session, relaunch with the recorded launch (+ --resume <session_id>) in the same pane, then tell
    it what happened."""
    if not exit_agent(pane, proc):
        return False, f"orchestrator pane {pane} did not return to its shell prompt"
    sid = orch["session_id"]
    herdr.pane_run(pane, orchestrator_cmd(orch.get("launcher"), orch.get("name") or "ccc-orch", prompt="", resume=sid,
                                          model=orch.get("model"), effort=orch.get("effort")))
    if not _wait_agent(pane):
        return False, f"no claude agent in {pane} after relaunching the orchestrator"
    ready = _wait_pane_ready(pane)
    try:
        herdr.prompt(pane, ORCH_RESTART_MSG)
        told = "told to catch up"
    except herdr.HerdrError:  # a self-reported (fake) agent: type it instead
        try:
            herdr.type_line(pane, ORCH_RESTART_MSG)
            told = "told to catch up (typed)"
        except herdr.HerdrError as exc:
            told = f"restart message NOT delivered: {exc}"
    # the new pid: `./ccc launch` judges "orchestrator alive" by it (None read as dead → it typed a launch line in here)
    write_json(ORCH, {**orch, "pane_id": pane, "pid": (agent_proc(pane) or {}).get("pid"), "relaunched_at": now_iso()})
    return True, f"orchestrator relaunched in {pane} with --resume {sid}{'' if ready else ' (not ready after 60 s)'}; {told}"


ORCH_TAB = "ccc-orch"


def any_orchestrator(orch: dict) -> str | None:
    """The pane of any running orchestrator session (role card, or resuming the registered session), e.g. one started
    by hand that has not registered yet: never start a second one next to it."""
    for p in herdr.pane_ids():
        pr = agent_proc(p)
        argv = (pr or {}).get("argv") or []
        if pr and ("prompts/roles/orchestrator.md" in argv or resume_id(argv) == orch.get("session_id")):
            return p
    return None


def revive_orchestrator(orch: dict, pane: str | None) -> tuple[bool, str]:
    """The orchestrator's claude process died: start it again with its recorded launch + --resume <session_id> in its
    pane (back at the shell prompt), or in a new ccc-orch tab when that pane is gone; record the new pane and pid."""
    sid = orch["session_id"]
    if pane is None:
        ws = os.environ.get("HERDR_WORKSPACE_ID")
        if not ws:
            return False, "its pane is gone and HERDR_WORKSPACE_ID is unset (no workspace for a new ccc-orch tab)"
        _, pane = herdr.tab_create(ws, str(ROOT), ORCH_TAB)
    herdr.pane_run(pane, orchestrator_cmd(orch.get("launcher"), orch.get("name") or "ccc-orch", prompt="", resume=sid,
                                          model=orch.get("model"), effort=orch.get("effort")))
    if not _wait_agent(pane):
        return False, f"no claude agent in {pane} after restarting the orchestrator"
    try:
        herdr.rename(pane, "orch")
    except herdr.HerdrError:
        pass
    ready = _wait_pane_ready(pane)
    told = _tell(pane, ORCH_RESTART_MSG)
    write_json(ORCH, {**orch, "pane_id": pane, "pid": (agent_proc(pane) or {}).get("pid"), "revived_at": now_iso()})
    return True, (f"orchestrator restarted in {pane} with --resume {sid}{'' if ready else ' (not ready after 60 s)'}; "
                  f"restart message {told}")


def orch_wait_running() -> bool:
    """Is THE WAIT (`./ccc wait --cursor orch …`, this checkout) running? While it runs, an idle orchestrator is fine."""
    root = ROOT.resolve()
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        argv = _proc_argv(int(d.name))
        if "wait" not in argv or _flag(argv, "--cursor") != "orch" or "harness.cli" not in argv:
            continue
        try:
            if Path(os.readlink(d / "cwd")).resolve() == root:
                return True
        except OSError:
            continue
    return False


def cmd_orch_register(launcher: str | None, dry_run: bool) -> int:
    rec = orch_register(launcher, dry_run)
    print(f"orchestrator {'(dry run) ' if dry_run else ''}registered: pane {rec['pane_id']}, session {rec['session_id']}, "
          f"claude pid {rec['pid']}, launcher {rec['launcher']}, role card {'yes' if rec['role_card'] else 'NO'}"
          + ("" if dry_run else f" → {rel(ORCH)}"))
    print(f"  relaunch after a bare restore: {rec['launch_cmd']}")
    return 0


# ---------------------------------------------------------------- usage limits

# Claude Code's own limit lines only: "You've hit your [weekly|session] limit · resets …", "Usage limit reached …", or the
# status line at 100 %. Never the "You've used 70% of your weekly limit" warning, and never code/diff lines that merely
# contain these words.
LIMIT_RE = re.compile(r"^[^\w\"'`]*(?:You've hit your (?:\w+ )?limit|Usage limit reached)|\b(?:5h|7d)\s*:\s*100\s*%",
                      re.I | re.M)
NOT_LIMIT_RE = re.compile(r"""You've used \d+\s*% of|re\.compile|["`]|^\s*\d+\s*[+\-]""")


def _tell(pane: str, msg: str) -> str:
    try:
        herdr.prompt(pane, msg)
        return "told"
    except herdr.HerdrError:  # a self-reported (fake) agent: type it instead
        try:
            herdr.type_line(pane, msg)
            return "told (typed)"
        except herdr.HerdrError as exc:
            return f"NOT told: {exc}"


def limit_evidence(pane: str) -> str | None:
    """The line of the pane's visible screen that says the session is stuck on a usage limit, or None."""
    lines = [ln.strip() for ln in herdr.pane_text(pane).splitlines() if ln.strip()]
    return next((ln[:160] for ln in reversed(lines[-30:]) if LIMIT_RE.search(ln) and not NOT_LIMIT_RE.search(ln)),
                None)


def session_of(proc: dict) -> str | None:
    """The claude session id: --resume <id>, else Claude Code's sessions/<pid>.json registry."""
    rid = resume_id(proc.get("argv") or [])
    if rid:
        return rid
    return (read_json(Path.home() / ".claude" / "sessions" / f"{proc.get('pid')}.json", {}) or {}).get("sessionId")


def current_task(name: str) -> Path | None:
    files = [p for p in LEVELS.glob(f"l*/tasks/{name}*.md")]
    return max(files, key=lambda p: p.stat().st_mtime) if files else None


def relaunch(name: str, model: str | None = None, effort: str | None = None, fresh: bool = False) -> str:
    """`./ccc relaunch <worker> --model fable --effort max`: same pane, same session (--resume), new model/effort
    (remembered in run/overrides.json for later restarts), then its task re-sent."""
    roster = {r[0]: r for r in members(True)}
    if name not in roster:
        raise OrchError(f"unknown agent {name}")
    pane = (herdr.by_name().get(name) or {}).get("pane_id") or (read_json(PANES, {}) or {}).get(name)
    proc = agent_proc(pane) if pane else None
    if not proc:
        raise OrchError(f"{name} is not running in a pane (pane {pane}); ./ccc up --only {name}")
    o = read_json(OVERRIDES, {}) or {}
    o[name] = {**(o.get(name) or {}), **({"model": model} if model else {}), **({"effort": effort} if effort else {})}
    write_json(OVERRIDES, o)
    sid = None if fresh else (session_of(proc) or (codex_session(proc.get("pid")) if is_codex(name) else None))
    if not exit_agent(pane, proc):
        raise OrchError(f"{name}: pane {pane} did not return to its shell prompt")
    _, m0, e0 = roster[name]
    team = read_json(TEAM, {}) or {}
    herdr.pane_run(pane, launch_cmd(name, m0, e0, effective_launcher(name), resume=sid,
                                    scoped=team.get("scoped", sysd.scope_ok())))
    if not _wait_agent(pane):
        raise OrchError(f"{name}: no agent in {pane} after the relaunch")
    try:
        herdr.rename(pane, name)
    except herdr.HerdrError:
        pass
    _wait_pane_ready(pane)
    m, e = effective_model(name, m0, e0)
    told = resend_task(name)
    events.emit("agent.relaunched", agent=name, model=m, effort=e, session=sid, pane=pane)
    return f"{name} relaunched in {pane} on {m}/{e}" + (f" (--resume {sid})" if sid else " (fresh session)") + f"; {told}"


def resend_task(name: str) -> str:
    """After a relaunch: nudge the agent with its latest task file (a fresh session has no context of it)."""
    task = current_task(name)
    if not task:
        return "no task to re-send"
    lvl = task.parent.parent.name[1:]
    try:
        herdr.prompt(ensure_named(name) or name, f"Level {lvl}: you were restarted; read {rel(task)} and continue "
                                                 "(check your status file and cand/ for what you already did).")
        return f"task re-sent ({task.name})"
    except herdr.HerdrError as exc:
        return f"task NOT re-sent: {exc}"


def alert_human(title: str, body: str) -> None:
    """A herdr notification, run/HUMAN-ALERT.txt and the supervise log."""
    (RUN / "HUMAN-ALERT.txt").write_text(f"{now_iso()} {title}: {body}\n")
    if os.environ.get("CCC_TEST_NO_NOTIFY"):  # live tests: never pop a notification at the human
        return
    try:
        herdr.call("notification", "show", title, "--body", body[:300], "--sound", "request")
    except herdr.HerdrError:
        pass


def say(only: list[str] | None, text: str) -> int:
    for name, *_ in members():
        if only and name not in only:
            continue
        try:
            herdr.prompt(ensure_named(name) or name, text)
            print(f"  {name}: sent")
        except herdr.HerdrError as exc:
            print(f"  {name}: {exc}")
    return 0


# ---------------------------------------------------------------- statusd

def read_pid() -> int | None:
    try:
        pid = int(PID.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start_daemon(base: str, argv: list[str], log, read) -> int | None:
    """Start statusd / supervise as a transient user service `base` (app.slice, outside herdr: it survives a herdr
    crash); a plain detached process (WARN) when systemd --user is unavailable. Returns its pid."""
    RUN.mkdir(parents=True, exist_ok=True)
    if sysd.services_ok():
        unit = sysd.service_name(base)
        if not sysd.is_active(unit):
            ok, msg = sysd.service_start(unit, argv, log)
            if not ok:
                print(f"  WARN {base}: systemd-run failed ({msg[:160]}); starting a plain process (dies with herdr)")
        if sysd.is_active(unit):
            for _ in range(50):
                if read():
                    return read()
                time.sleep(0.1)
            return sysd.main_pid(unit)
    elif not sysd.disabled():
        print(f"  WARN {base}: no systemd --user manager; plain process (dies with herdr)")
    with open(log, "ab") as out:
        p = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    for _ in range(20):
        if read():
            break
        time.sleep(0.1)
    return p.pid


def stop_daemon(base: str, pid_file, read) -> bool:
    unit = sysd.service_name(base)
    if sysd.services_ok() and sysd.is_active(unit):
        ok = sysd.service_stop(unit)
        pid_file.unlink(missing_ok=True)
        return ok
    pid = read()
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.1)
    pid_file.unlink(missing_ok=True)
    return True


def daemon_where(base: str) -> str:
    unit = sysd.service_name(base)
    return f"unit {unit}" if sysd.services_ok() and sysd.is_active(unit) else "no systemd unit (plain process)"


def start_statusd() -> int | None:
    return read_pid() or start_daemon("ccc-statusd", [PY, "-m", "harness.cli", "statusd", "--foreground"],
                                      RUN / "statusd.log", read_pid)


def stop_statusd() -> bool:
    return stop_daemon("ccc-statusd", PID, read_pid)


def _status_files():
    for f in sorted(LEVELS.glob("l*/status/*.json")):
        lvl = f.parent.parent.name[1:]
        if lvl.isdigit():
            yield int(lvl), f.stem, f


def poll_once(st: dict | None = None) -> dict:
    """One diff pass over status files and herdr agents; emits worker.status. Safe to call concurrently."""
    RUN.mkdir(parents=True, exist_ok=True)
    with open(SD_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            st = read_json(SD_STATE, {}) or {}
            files, agents_st = st.setdefault("files", {}), st.setdefault("agents", {})
            now = time.time()
            for lvl, w, f in _status_files():
                data = read_json(f)
                if not isinstance(data, dict):
                    continue
                key = f"{lvl}/{w}"
                state, summary = str(data.get("state") or ""), str(data.get("summary") or "")
                prev = files.get(key)
                mtime = f.stat().st_mtime
                if prev and prev.get("state") == state and prev.get("summary") == summary:
                    continue
                emit = prev is not None or now - mtime < 600
                if (prev and prev.get("state") == state == "working"
                        and now - prev.get("emitted", 0) < WORKING_SUMMARY_EVERY_S):
                    emit = False  # chatty progress updates: rate-limited
                rec = {"state": state, "summary": summary, "mtime": mtime, "emitted": (prev or {}).get("emitted", 0)}
                if emit:
                    events.emit("worker.status", worker=data.get("worker") or w, level=lvl, state=state,
                                summary=summary[:300], source="status-file")
                    rec["emitted"] = now
                files[key] = rec
            if herdr.available():
                names = [r[0] for r in members()]
                live = herdr.by_name()
                cur = current_level()
                for name in names:
                    if name not in live and ensure_named(name, live):
                        live = herdr.by_name()
                    a = live.get(name)
                    s = (a.get("agent_status") or "unknown") if a else "absent"
                    prev = agents_st.get(name, {})
                    ps = prev.get("status")
                    rec = {**prev, "status": s}
                    if s == "working" and ps != "working":
                        rec["turn_start"] = now
                    if s != ps and ps is not None:
                        if s == "blocked":
                            events.emit("worker.status", worker=name, level=cur, state="blocked",
                                        summary="herdr: agent is blocked at an approval/question dialog", source="herdr")
                        elif s in ("idle", "done") and ps == "working" and (cur is not None or name == PILOT):
                            ts = prev.get("turn_start", now)
                            if name == PILOT:  # the pilot reports with `./ccc emit pilot.done`, not a status file
                                from datetime import datetime
                                silent = not any((datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()
                                                  >= ts - 1) for e in events.read(types=["pilot.done"]))
                            else:
                                sf = LEVELS / f"l{cur}" / "status" / f"{name}.json"
                                silent = not sf.exists() or sf.stat().st_mtime < ts - 1
                            if silent:
                                events.emit("worker.status", worker=name, level=cur, state="idle",
                                            summary="idle without status", source="herdr")
                        elif s == "absent":
                            events.emit("worker.status", worker=name, level=cur, state="exited",
                                        summary="agent no longer running in herdr", source="herdr")
                    agents_st[name] = rec
            write_json(SD_STATE, st)
            return st
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def statusd_foreground(interval: float = 2.0) -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    PID.write_text(str(os.getpid()))
    stop = {"flag": False}

    def _term(*_):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    print(f"{now_iso()} statusd started pid {os.getpid()} (levels {LEVELS})", flush=True)
    try:
        while not stop["flag"]:
            try:
                poll_once()
            except Exception as exc:  # never die on one bad poll
                print(f"{now_iso()} poll error: {exc!r}", file=sys.stderr, flush=True)
            time.sleep(interval)
    finally:
        if PID.exists() and PID.read_text().strip() == str(os.getpid()):
            PID.unlink(missing_ok=True)
        print(f"{now_iso()} statusd stopped", flush=True)
    return 0


def cmd_statusd(foreground: bool, stop: bool, status: bool) -> int:
    if stop:
        print("statusd stopped" if stop_statusd() else "statusd not running")
        return 0
    if status:
        pid = read_pid()
        print(f"statusd {'running pid ' + str(pid) + ', ' + daemon_where('ccc-statusd') if pid else 'not running'}")
        return 0 if pid else 1
    if foreground:
        return statusd_foreground()
    pid = start_statusd()
    print(f"statusd pid {pid}, {daemon_where('ccc-statusd')} (log {rel(RUN / 'statusd.log')})")
    return 0
