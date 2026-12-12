"""Thin wrapper around the `herdr` CLI. Every herdr command returns JSON on stdout; errors are JSON on stderr.

Set CCC_NO_HERDR=1 to make every call a no-op failure (selftest, CI, machines without herdr).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time


class HerdrError(RuntimeError):
    pass


def available() -> bool:
    return (os.environ.get("HERDR_ENV") == "1" and not os.environ.get("CCC_NO_HERDR")
            and shutil.which("herdr") is not None)


def call(*args: str, timeout: float = 30) -> dict:
    if not available():
        raise HerdrError("herdr not available (not inside a herdr pane, or CCC_NO_HERDR set)")
    try:
        r = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise HerdrError(f"herdr {' '.join(args[:2])}: timed out after {timeout:.0f}s") from exc
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        try:
            err = json.loads(msg)
            msg = err.get("error", {}).get("message") or err.get("error", {}).get("code") or msg
        except (json.JSONDecodeError, AttributeError):
            pass
        raise HerdrError(f"herdr {' '.join(args[:2])}: {str(msg)[:300]}")
    out = r.stdout.strip()
    try:
        return json.loads(out) if out else {}
    except json.JSONDecodeError:
        return {"raw": out}


def agents() -> list[dict]:
    return call("agent", "list").get("result", {}).get("agents", [])


def agents_safe() -> list[dict]:
    try:
        return agents()
    except HerdrError:
        return []


def by_name(agent_list: list[dict] | None = None) -> dict[str, dict]:
    return {a["name"]: a for a in (agent_list if agent_list is not None else agents_safe()) if a.get("name")}


def by_pane(agent_list: list[dict] | None = None) -> dict[str, dict]:
    return {a["pane_id"]: a for a in (agent_list if agent_list is not None else agents_safe()) if a.get("pane_id")}


def agent_get(target: str) -> dict:
    return call("agent", "get", target).get("result", {})


def status_of(target: str) -> str | None:
    try:
        res = agent_get(target)
    except HerdrError:
        return None
    a = res.get("agent", res)
    return a.get("agent_status")


def prompt(target: str, text: str) -> dict:
    """Submit text + Enter to the agent. Never waits (a busy Claude queues the message)."""
    return call("agent", "prompt", target, text, timeout=30)


def send_keys(target: str, *keys: str) -> dict:
    return call("agent", "send-keys", target, *keys)


def read(target: str, lines: int = 60) -> str:
    res = call("agent", "read", target, "--source", "recent-unwrapped", "--lines", str(lines))
    if "raw" in res:  # agent read prints plain text
        return res["raw"]
    r = res.get("result", {})
    return r.get("text") or r.get("content") or json.dumps(r)[:4000]


def rename(target: str, name: str) -> dict:
    return call("agent", "rename", target, name)


def wait_settled(target: str, timeout_s: float = 60, poll: float = 1.0, grace: float = 2.0) -> str | None:
    """Poll until the agent is idle/done/blocked (after a short grace so a just-sent prompt can start)."""
    time.sleep(grace)
    deadline = time.monotonic() + timeout_s
    st = None
    while time.monotonic() < deadline:
        st = status_of(target)
        if st in ("idle", "done", "blocked"):
            return st
        time.sleep(poll)
    return st


def tab_create(workspace: str, cwd: str, label: str) -> tuple[str, str]:
    res = call("tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus")["result"]
    tab = res.get("tab", {})
    tab_id = tab.get("tab_id") or tab.get("id") if isinstance(tab, dict) else tab
    root = res.get("root_pane", {})
    pane_id = root.get("pane_id") if isinstance(root, dict) else root
    return tab_id, pane_id


def tab_exists(tab_id: str) -> bool:
    return tab_get(tab_id) is not None


def tab_get(tab_id: str) -> dict | None:
    """{tab_id, label, pane_count, …} or None when the tab is gone."""
    try:
        return call("tab", "get", tab_id).get("result", {}).get("tab") or {}
    except HerdrError:
        return None


def tab_close(tab_id: str) -> dict:
    return call("tab", "close", tab_id)


def panes_in_tab(tab_id: str) -> list[str]:
    try:
        panes = call("pane", "list").get("result", {}).get("panes", [])
    except HerdrError:
        return []
    return [p["pane_id"] for p in panes if p.get("tab_id") == tab_id and p.get("pane_id")]


def process_info(pane: str) -> dict | None:
    """{foreground_process_group_id, shell_pid, foreground_processes: [{pid, name, argv, cmdline, cwd}]} or None."""
    try:
        return call("pane", "process-info", "--pane", pane).get("result", {}).get("process_info") or None
    except HerdrError:
        return None


def shell_idle(pane: str) -> bool | None:
    """True when the pane's shell is back at its prompt (nothing in the foreground, e.g. after claude died);
    False when a program runs in it; None when herdr cannot tell."""
    info = process_info(pane) or {}
    fg, sh = info.get("foreground_process_group_id"), info.get("shell_pid")
    return None if fg is None or sh is None else fg == sh


def pane_ids() -> list[str]:
    try:
        return [p["pane_id"] for p in call("pane", "list").get("result", {}).get("panes", []) if p.get("pane_id")]
    except HerdrError:
        return []


def pane_text(pane: str, source: str = "visible") -> str:
    """The pane's terminal text (visible screen by default: a TUI's current state, not old scrollback)."""
    try:
        res = call("pane", "read", pane, "--source", source)
    except HerdrError:
        return ""
    r = res.get("result") if isinstance(res.get("result"), dict) else {}
    return res.get("raw") or r.get("text") or r.get("content") or ""


def type_line(pane: str, text: str) -> None:
    """Type a line into the pane's foreground program (send-text + Enter); for agents herdr will not prompt."""
    call("pane", "send-text", pane, text)
    call("pane", "send-keys", pane, "enter")


def pane_split(pane: str, direction: str, cwd: str, ratio: float | None = None) -> str:
    args = ["pane", "split", pane, "--direction", direction, "--cwd", cwd, "--no-focus"]
    if ratio is not None:
        args += ["--ratio", f"{ratio:.3f}"]
    res = call(*args)["result"]
    p = res.get("pane", {})
    return p.get("pane_id") if isinstance(p, dict) else p


def pane_run(pane: str, cmd: str) -> dict:
    return call("pane", "run", pane, cmd)


def pane_close(pane: str) -> dict:
    return call("pane", "close", pane)


def pane_exists(pane: str) -> bool:
    try:
        call("pane", "get", pane)
        return True
    except HerdrError:
        return False
