"""systemd --user memory containment for the team (OOM incident 2026-10-22: one runaway solver pushed herdr's unit to
25 GB and systemd's default OOMPolicy=stop killed every pane at once).

- agents (`./ccc up`, `./ccc orch-cmd`): each claude in its own scope `ccc-agent-<name>-<ms>` with MemoryMax per role,
  MemorySwapMax and OOMPolicy=continue, so the kernel kills the runaway process inside it and nothing else.
- solvers (`./ccc run`/gate, eval.py, brute.py, check.py): each process in a scope `ccc-solve-<tag>-<ms>`
  (MemoryMax = solver_mem); an in-scope `sh` wrapper reads the scope's memory.events after the solver exits, so an
  OOM kill is reported as "killed: memory cap <x>" instead of looking like a crash or a hang.
- supervise / statusd: transient services `ccc-supervise` / `ccc-statusd` (app.slice, outside herdr): they survive a
  herdr crash and are stopped / inspected with `systemctl --user`.

Caps: contest.toml [limits] (worker_mem, model_mem, pilot_mem, orch_mem, solver_mem, swap_max); CCC_LIMIT_<KEY>=<size>
overrides one (tests). CCC_NO_SYSTEMD=1 turns all of it off (plain processes, a WARN where caps are lost).
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from ..config import ROOT, RUN, cfg

DEFAULT_LIMITS = {"worker_mem": "4G", "model_mem": "6G", "pilot_mem": "3G", "orch_mem": "3G", "solver_mem": "3G",
                  "swap_max": "1G", "daemon_mem": "1G", "guard_min_available": "2500M"}
OOM_MARK = "CCC_OOM_KILL"
# runs inside the solver's scope: the command, then a marker on stderr if the scope saw an OOM kill; keeps the exit code
_OOM_WRAP = ('"$@"; rc=$?; ev=/sys/fs/cgroup$(cut -d: -f3 /proc/self/cgroup)/memory.events; '
             f'grep -qE "^oom_kill [1-9]" "$ev" 2>/dev/null && echo {OOM_MARK} >&2; exit $rc')
SERVICE_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "VIRTUAL_ENV", "PYTHONPATH", "TERM",
               "DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY")


def disabled() -> bool:
    return os.environ.get("CCC_NO_SYSTEMD", "") in ("1", "true", "yes")


def limit(key: str) -> str:
    """CCC_LIMIT_<KEY> > contest.toml [limits].<key> > built-in default (e.g. limit("worker_mem") == "4G")."""
    env = os.environ.get(f"CCC_LIMIT_{key.upper()}")
    if env:
        return env
    try:
        v = (cfg().get("limits") or {}).get(key)
    except OSError:
        v = None
    return str(v) if v else DEFAULT_LIMITS.get(key, "")


def to_bytes(size: str) -> int:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", str(size), re.I)
    if not m:
        raise ValueError(f"bad size {size!r}")
    return int(float(m.group(1)) * 1024 ** "_KMGT".index(m.group(2).upper() or "_"))


@lru_cache(maxsize=1)
def scope_ok() -> bool:
    """Can we start a memory-capped transient scope here? (user manager reachable, memory controller delegated)"""
    if disabled() or not shutil.which("systemd-run"):
        return False
    try:
        r = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=64M",
                            "-p", "OOMPolicy=continue", "--", "true"], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def unit_stamp() -> str:
    return str(time.time_ns() // 1_000_000)


def scope_argv(unit: str, mem: str, runtime_s: int | None = None) -> list[str]:
    """runtime_s: RuntimeMaxSec, systemd kills the scope after that long (a solver orphaned when its caller was killed
    must not run on without a timeout)."""
    swap = limit("swap_max")
    return (["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", "-p", f"MemoryMax={mem}"]
            + (["-p", f"MemorySwapMax={swap}"] if swap else [])
            + (["-p", f"RuntimeMaxSec={int(runtime_s)}"] if runtime_s else []) + ["-p", "OOMPolicy=continue", "--"])


def solver_argv(argv: list[str], tag: str, runtime_s: int | None = None) -> tuple[list[str], str | None]:
    """(argv to execute, memory cap or None). The solver runs under the OOM-marker wrapper in its own scope;
    runtime_s (the job's timeout + a margin) caps the scope's lifetime."""
    if not scope_ok():
        return argv, None
    mem = limit("solver_mem")
    unit = f"ccc-solve-{re.sub(r'[^A-Za-z0-9_-]+', '_', tag)[:40]}-{unit_stamp()}-{secrets.token_hex(3)}"
    return scope_argv(unit, mem, runtime_s) + ["sh", "-c", _OOM_WRAP, "ccc-solve", *argv], mem


def parallel_cap() -> int:
    """How many capped solvers may run side by side: MemAvailable / solver_mem (at least 1)."""
    try:
        avail = next(int(ln.split()[1]) * 1024 for ln in open("/proc/meminfo") if ln.startswith("MemAvailable:"))
        return max(1, int(avail // to_bytes(limit("solver_mem"))))
    except (OSError, StopIteration, ValueError):
        return 4


def oom_killed(stderr: str) -> tuple[bool, str]:
    """(OOM-killed?, stderr without the marker line)."""
    if OOM_MARK not in (stderr or ""):
        return False, stderr
    return True, "\n".join(ln for ln in stderr.splitlines() if ln.strip() != OOM_MARK)


def unit_of_pid(pid: int | None) -> str | None:
    """The scope/service a process runs in (last cgroup path component), e.g. 'ccc-agent-w2-fast-1761….scope'."""
    try:
        cg = Path(f"/proc/{pid}/cgroup").read_text().strip()
    except (OSError, TypeError):
        return None
    last = cg.rsplit("/", 1)[-1]
    return last if last.endswith((".scope", ".service")) else None


# ---------------------------------------------------------------- what runs in our scopes (memory guard)

def app_slice() -> Path:
    uid = os.getuid()
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice")


def scope_pids(pattern: str = r"^ccc-(agent|solve)-.*\.scope$") -> list[tuple[int, str]]:
    """[(pid, unit)] of every process in the matching scopes (cgroup.procs of app.slice/<unit>)."""
    out = []
    rx = re.compile(pattern)
    try:
        units = [d for d in app_slice().iterdir() if rx.search(d.name)]
    except OSError:
        return []
    for d in units:
        try:
            out += [(int(x), d.name) for x in (d / "cgroup.procs").read_text().split()]
        except (OSError, ValueError):
            continue
    return out


def rss_bytes(pid: int) -> int:
    try:
        return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return 0


def mem_available() -> int:
    """MemAvailable in bytes; CCC_MEMGUARD_AVAILABLE (e.g. "1000M") fakes it (tests: never exhaust real memory)."""
    fake = os.environ.get("CCC_MEMGUARD_AVAILABLE")
    if fake:
        return to_bytes(fake)
    try:
        return next(int(ln.split()[1]) * 1024 for ln in open("/proc/meminfo") if ln.startswith("MemAvailable:"))
    except (OSError, StopIteration, ValueError):
        return 1 << 62


# ---------------------------------------------------------------- services (supervise, statusd)

def service_name(base: str) -> str:
    """ccc-supervise / ccc-statusd for the main checkout's run dir; a suffixed name for a temp run dir or a git
    worktree (tests and rehearsal worktrees never collide with the real units)."""
    if RUN.resolve() == (ROOT / "run").resolve() and (ROOT / ".git").is_dir():
        return base
    return f"{base}-{hashlib.sha1(str(RUN.resolve()).encode()).hexdigest()[:8]}"


def _ctl(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


@lru_cache(maxsize=1)
def services_ok() -> bool:
    if disabled() or not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    try:
        return _ctl("show-environment", timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def is_active(unit: str) -> bool:
    try:
        return _ctl("is-active", unit, timeout=10).stdout.strip() in ("active", "activating", "reloading")
    except (OSError, subprocess.TimeoutExpired):
        return False


def main_pid(unit: str) -> int | None:
    try:
        out = _ctl("show", unit, "-pMainPID", "--value", timeout=10).stdout.strip()
        return int(out) or None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def service_env() -> dict:
    """What a service needs from the caller: CCC_* knobs, HERDR_* (to reach the herdr server from outside a pane)."""
    return {k: v for k, v in os.environ.items()
            if (k.startswith(("CCC_", "HERDR_")) or k in SERVICE_ENV) and "\n" not in v and len(v) < 8000}


def service_start(unit: str, argv: list[str], log: Path, mem: str | None = None) -> tuple[bool, str]:
    """`systemd-run --user --unit=<unit> --collect` with the caller's CCC_/HERDR_ env, cwd = repo root."""
    _ctl("reset-failed", unit, timeout=10)
    cmd = ["systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet", f"--working-directory={ROOT}",
           "-p", f"MemoryMax={mem or limit('daemon_mem')}", "-p", "OOMPolicy=continue", "-p", "TimeoutStopSec=10",
           "-p", f"StandardOutput=append:{Path(log).resolve()}", "-p", f"StandardError=append:{Path(log).resolve()}"]
    cmd += [f"--setenv={k}={v}" for k, v in service_env().items()]
    try:
        r = subprocess.run(cmd + ["--", *argv], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def service_stop(unit: str) -> bool:
    try:
        _ctl("stop", unit, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return not is_active(unit)
