"""`./ccc mock serve --daemon` / `status` / `stop`: as a systemd --user unit ccc-mock-<portal_port> (outside the
caller's cgroup) and, with CCC_NO_SYSTEMD=1, as a detached process. Ports 8833 (portal), 8834 (game), 8838
(files); temp CCC_RUN_DIR / CCC_LEVELS_DIR.

Run: .venv/bin/python -m mock.tests.test_daemon
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
PP, GP, FP = 8833, 8834, 8838
UNIT = f"ccc-mock-{PP}"
FAILS: list[str] = []


def check(cond, what: str) -> None:
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def ccc(env, *args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "harness.cli", "mock", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def answers() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PP}/api/contests/scores", timeout=1) as r:
            return r.status == 200
    except OSError:
        return False


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # the server's own TIME_WAIT sockets don't count
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def systemd_ok() -> bool:
    return (shutil.which("systemd-run") is not None and subprocess.run(
        ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0)


def cycle(env, run: Path, systemd: bool) -> None:
    tag = "systemd" if systemd else "detached"
    ports = ["--portal-port", str(PP), "--game-port", str(GP), "--files-port", str(FP)]
    r = ccc(env, "serve", "--daemon", *ports, "--seed", "7", "--slug", "daemon-test")
    check(r.returncode == 0 and answers(), f"{tag}: mock serve --daemon -> portal answers ({r.stdout.strip()[-120:]})")
    parts = (run / "mock.pid").read_text().split()
    pid = int(parts[0])
    if systemd:
        main = subprocess.run(["systemctl", "--user", "show", UNIT, "-pMainPID", "--value"], capture_output=True,
                              text=True).stdout.strip()
        cg = Path(f"/proc/{pid}/cgroup").read_text()
        mine = Path(f"/proc/{os.getpid()}/cgroup").read_text().strip().rsplit("/", 1)[-1]
        check(parts[4:] == [UNIT] and main == str(pid), f"systemd: run/mock.pid records unit {UNIT} and its MainPID")
        check(f"/{UNIT}.service" in cg and mine not in cg and "app.slice" in cg,
              f"systemd: the server runs in app.slice/{UNIT}.service, outside the caller's cgroup ({mine})")
        mem = subprocess.run(["systemctl", "--user", "show", UNIT, "-pMemoryMax", "--value"], capture_output=True,
                             text=True).stdout.strip()
        check(mem.isdigit() and int(mem) == 2**30, f"systemd: MemoryMax 1G ({mem})")
    else:
        check(len(parts) == 4, "detached: run/mock.pid has no unit")
    check((run / "mock-state.json").exists() and "daemon-test" in (run / "mock-state.json").read_text(),
          f"{tag}: the server got the caller's CCC_RUN_DIR (state file in the temp run dir)")
    st = ccc(env, "status")
    want = f"systemd unit {UNIT}" if systemd else "(detached)"
    check(f"running pid {pid}" in st.stdout and want in st.stdout, f"{tag}: mock status -> {st.stdout.splitlines()[0]}")
    r2 = ccc(env, "serve", "--daemon", *ports)
    check(r2.returncode == 1 and "already running" in r2.stdout, f"{tag}: a second serve --daemon refuses")
    sp = ccc(env, "stop")
    time.sleep(0.2)
    check(sp.returncode == 0 and not answers() and port_free(PP) and not (run / "mock.pid").exists(),
          f"{tag}: mock stop -> {sp.stdout.strip()}, ports free, pid file gone")
    if systemd:
        act = subprocess.run(["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True).stdout.strip()
        check(act in ("inactive", "unknown", ""), f"systemd: unit {UNIT} is gone after stop ({act or 'unloaded'})")
        r3 = ccc(env, "serve", "--daemon", *ports)  # same unit name right after a stop (tests restart like this)
        check(r3.returncode == 0 and answers() and UNIT in (run / "mock.pid").read_text(),
              "systemd: serve --daemon again right after stop reuses the unit name")
        t0 = time.time()
        os.kill(int((run / "mock.pid").read_text().split()[0]), 15)  # killed from outside: status notices
        while time.time() - t0 < 10:
            act = subprocess.run(["systemctl", "--user", "is-active", UNIT], capture_output=True, text=True).stdout
            if act.strip() not in ("active", "deactivating"):
                break
            time.sleep(0.1)
        st = ccc(env, "status")
        check(st.stdout.startswith("server: stopped"),
              f"systemd: SIGTERM from outside -> unit gone in {time.time() - t0:.1f}s, status says stopped")
        ccc(env, "stop")
    st = ccc(env, "status")
    check(st.stdout.startswith("server: stopped"), f"{tag}: status after stop -> stopped")


def main() -> int:
    for port in (PP, GP, FP):
        if not port_free(port):
            raise SystemExit(f"port {port} is in use")
    tmp = Path(tempfile.mkdtemp(prefix="mock-daemon-"))
    env = {**os.environ, "CCC_RUN_DIR": str(tmp / "run"), "CCC_LEVELS_DIR": str(tmp / "levels")}
    env.pop("CCC_NO_SYSTEMD", None)
    (tmp / "run").mkdir()
    try:
        if systemd_ok():
            cycle(env, tmp / "run", systemd=True)
        else:
            print("SKIP systemd: no user manager here")
        cycle({**env, "CCC_NO_SYSTEMD": "1"}, tmp / "run", systemd=False)
    finally:
        ccc(env, "stop")
        ccc({**env, "CCC_NO_SYSTEMD": "1"}, "stop")
        subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + '; '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
