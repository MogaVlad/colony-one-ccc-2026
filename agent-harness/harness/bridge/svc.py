"""systemd --user units for the long-lived processes (contest browser, bridge daemon).

Why (OOM incident 2026-10-22): everything started from a herdr pane lives in herdr's own systemd unit, so a
herdr OOM kill took the contest browser down with it, and panes restored afterwards had no DISPLAY. A
`systemd-run --user --unit=…` service lives in app.slice outside herdr, inherits the user manager's
environment (DISPLAY / WAYLAND_DISPLAY / XAUTHORITY) and gets its own MemoryMax.

Fallback when there is no user manager (or CCC_NO_SYSTEMD=1): a detached Popen with the display variables
imported from `systemctl --user show-environment`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from ..config import cfg

DISPLAY_VARS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY")
_SKIP_ENV = {"_", "PWD", "OLDPWD", "SHLVL"}


def _ctl(*args: str, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


def available() -> bool:
    """A user manager we can start units in."""
    if os.environ.get("CCC_NO_SYSTEMD", "") in ("1", "true", "yes"):
        return False
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    try:
        return _ctl("show-environment", timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def manager_env() -> dict:
    """The user manager's environment (has DISPLAY etc. even when a restarted herdr pane does not)."""
    try:
        out = _ctl("show-environment", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    env = {}
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        k, _, v = line.partition("=")
        if k:
            env[k] = v
    return env


def with_display(env: dict) -> dict:
    """env plus DISPLAY / WAYLAND_DISPLAY / XAUTHORITY from the user manager where missing (fallback path)."""
    env = dict(env)
    mgr = manager_env()
    for k in DISPLAY_VARS:
        if not env.get(k) and mgr.get(k):
            env[k] = mgr[k]
    return env


def limit(key: str, default: str) -> str:
    """contest.toml [limits] value (e.g. browser_mem = "6G")."""
    v = cfg().get("limits", {}).get(key)
    return str(v) if v else default


def unit_name(kind: str, port: int) -> str:
    return f"ccc-{kind}-{port}"


def show(unit: str, *props: str) -> dict:
    try:
        out = _ctl("show", unit, *[f"-p{p}" for p in props], timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    res = {}
    for line in out.stdout.splitlines():
        k, _, v = line.partition("=")
        res[k] = v
    return res


def is_active(unit: str) -> bool:
    try:
        return _ctl("is-active", unit, timeout=10).stdout.strip() in ("active", "activating", "reloading")
    except (OSError, subprocess.TimeoutExpired):
        return False


def main_pid(unit: str) -> int | None:
    try:
        pid = int(show(unit, "MainPID").get("MainPID") or 0)
    except ValueError:
        return None
    return pid or None


def unit_of_pid(pid: int | None) -> str | None:
    """The ccc-* service a process runs in (from its cgroup), e.g. 'ccc-bridge-9222'; None if it isn't one."""
    if not pid:
        return None
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    for part in cg.strip().rsplit("/", 2)[-2:][::-1]:
        if part.startswith("ccc-") and part.endswith(".service"):
            return part.removesuffix(".service")
    return None


def find_units(prefix: str, needle: str) -> list[str]:
    """Active service units named <prefix>* whose command line contains `needle` (adopts hand-started ones)."""
    try:
        out = _ctl("list-units", f"{prefix}*", "--type=service", "--state=active", "--no-legend", "--plain",
                   timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    found = []
    for line in out.stdout.splitlines():
        unit = line.split()[0] if line.split() else ""
        if unit.endswith(".service") and needle in show(unit, "ExecStart").get("ExecStart", ""):
            found.append(unit.removesuffix(".service"))
    return found


def start(unit: str, argv: list[str], *, mem: str, log: Path, cwd: str | None = None, env: dict | None = None,
          props: dict | None = None) -> tuple[bool, str]:
    """`systemd-run --user --unit=<unit> --collect` a service. `env`: extra variables for the service (it
    otherwise gets only the user manager's environment). Returns (ok, message)."""
    _ctl("reset-failed", unit, timeout=10)  # a failed leftover with this name would block the start
    log = Path(log).resolve()
    cmd = ["systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet",
           "-p", f"MemoryMax={mem}", "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}"]
    swap = limit("swap_max", "")
    if swap:
        cmd += ["-p", f"MemorySwapMax={swap}"]
    for k, v in (props or {}).items():
        cmd += ["-p", f"{k}={v}"]
    if cwd:
        cmd.append(f"--working-directory={cwd}")
    for k, v in (env or {}).items():
        if k in _SKIP_ENV or k.startswith("BASH_FUNC_") or "\n" in v or len(v) > 8000:
            continue
        cmd.append(f"--setenv={k}={v}")
    cmd += ["--", *argv]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def caller_env(drop_display: bool = True) -> dict:
    """The caller's environment to hand to a service (CCC_* knobs, PATH, venv, HERDR_* for notifications).
    Display variables come from the user manager instead, unless the caller has none to offer anyway."""
    env = dict(os.environ)
    if drop_display:
        mgr = manager_env()
        for k in DISPLAY_VARS:
            if mgr.get(k):
                env.pop(k, None)
    return env


def stop(unit: str, timeout: float = 30) -> bool:
    try:
        _ctl("stop", unit, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return not is_active(unit)


def memory(unit: str) -> str:
    s = show(unit, "MemoryCurrent", "MemoryMax")

    def fmt(v):
        try:
            return f"{int(v) / 2**30:.1f}G"
        except (TypeError, ValueError):
            return v or "?"
    return f"memory {fmt(s.get('MemoryCurrent'))} of max {fmt(s.get('MemoryMax'))}"
