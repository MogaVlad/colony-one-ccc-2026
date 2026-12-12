"""Contest browser + bridge as systemd --user services (OOM incident 2026-10-22: everything started from a
herdr pane died with herdr, and restored panes had no DISPLAY).

  .venv/bin/python -m harness.bridge.tests.e2e_units [--port 9342]

Uses ports P, P+1, P+2 and only units named ccc-*-P…P+2 / ccc-envprobe-P (stopped at the end). Never touches
9222 or the hand-started `ccc-browser` unit (checked: same MainPID before and after).
Checks: browser start without DISPLAY in the caller → unit ccc-browser-P (MemoryMax = [limits] browser_mem,
OOMPolicy=continue, cgroup in app.slice, not the caller's); services get DISPLAY from the user manager;
bridge run → unit ccc-bridge-P (MemoryMax 2G, caller's CCC_* env, pid file = MainPID); second run refused;
status shows units; stop ends both units; a hand-started ccc-browser-* unit on P+1 is adopted (no second
Chrome) and stopped through systemctl; CCC_NO_SYSTEMD=1 falls back to a direct process with DISPLAY imported.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .e2e_mock import RESULTS, ROOT, ccc, check


def ctl(*args) -> str:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True).stdout.strip()


def prop(unit: str, name: str) -> str:
    return ctl("show", unit, "-p", name, "--value")


def active(unit: str) -> bool:
    return ctl("is-active", unit) in ("active", "activating")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9342)
    a = ap.parse_args()
    p = a.port
    assert 9300 <= p <= 9397 and 9301 not in (p, p + 1, p + 2)
    sys.path.insert(0, str(ROOT))
    from harness.bridge import svc
    from harness.bridge.browser import chromium_binary
    if not svc.available():
        print("no systemd user manager: nothing to test")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="ccc-units-", dir=os.environ.get("TMPDIR") or None))
    run = tmp / "run"
    run.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY")}
    env.update(CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(p), CCC_BRIDGE_NOTIFY="0",
               CCC_BRIDGE_AUTO_DOWNLOAD="0", CCC_BRIDGE_AUTO_INTAKE="0")
    mine = [f"ccc-browser-{p}", f"ccc-bridge-{p}", f"ccc-browser-handmade-{p + 1}", f"ccc-envprobe-{p}"]
    real_pid = prop("ccc-browser", "MainPID") if active("ccc-browser") else None
    mgr = svc.manager_env()
    fallback_pid = None
    print(f"temp dir {tmp}")
    try:
        # browser as a unit, started from an environment without DISPLAY (like a restored herdr pane)
        r = ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url", "about:blank", env=env)
        u = f"ccc-browser-{p}"
        check("browser start (caller has no DISPLAY) → unit ccc-browser-P", r.returncode == 0 and active(u), r.stdout.strip()[:120])
        mem = svc.limit("browser_mem", "6G")
        check(f"browser unit: MemoryMax = [limits] browser_mem ({mem}), OOMPolicy=continue",
              prop(u, "MemoryMax") == str(_bytes(mem)) and prop(u, "OOMPolicy") == "continue",
              f"{prop(u, 'MemoryMax')} {prop(u, 'OOMPolicy')}")
        mycg = Path("/proc/self/cgroup").read_text().strip().split("::")[-1]
        cg = prop(u, "ControlGroup")
        check("browser unit lives in app.slice, outside the caller's (herdr) cgroup",
              "/app.slice/ccc-browser-" in cg and not cg.startswith(mycg + "/") and cg != mycg, f"{cg} vs caller {mycg}")
        bj = json.loads((run / "browser.json").read_text())
        check("browser.json records unit + MainPID", bj.get("unit") == u and str(bj.get("pid")) == prop(u, "MainPID"))
        log = tmp / "envprobe.log"
        ok, _ = svc.start(f"ccc-envprobe-{p}", ["env"], mem="100M", log=log)
        time.sleep(1.5)
        got = dict(l.split("=", 1) for l in log.read_text().splitlines() if "=" in l) if log.exists() else {}
        want = {k: mgr[k] for k in ("DISPLAY", "WAYLAND_DISPLAY") if mgr.get(k)}
        check("a ccc service gets DISPLAY/WAYLAND_DISPLAY from the user manager", ok and want and
              all(got.get(k) == v for k, v in want.items()), f"manager {want} service {({k: got.get(k) for k in want})}")

        # bridge as a unit
        r = ccc("bridge", "run", env=env)
        b = f"ccc-bridge-{p}"
        check("bridge run → unit ccc-bridge-P, attached", r.returncode == 0 and active(b) and "attached" in r.stdout,
              r.stdout.strip()[:140])
        check("bridge unit: MemoryMax 2G, OOMPolicy=continue, app.slice",
              prop(b, "MemoryMax") == str(_bytes(svc.limit("bridge_mem", "2G"))) and prop(b, "OOMPolicy") == "continue"
              and "/app.slice/ccc-bridge-" in prop(b, "ControlGroup"), prop(b, "MemoryMax"))
        bpid = (run / "bridge.pid").read_text().strip()
        denv = dict(x.split("=", 1) for x in Path(f"/proc/{bpid}/environ").read_text().split("\0") if "=" in x)
        check("bridge pid file = unit MainPID; daemon got the caller's CCC_RUN_DIR",
              bpid == prop(b, "MainPID") and denv.get("CCC_RUN_DIR") == str(run), f"{bpid} {prop(b, 'MainPID')}")
        r = ccc("bridge", "run", env=env)
        check("second bridge run refused", r.returncode == 1 and "already running" in r.stdout, r.stdout.strip()[:100])
        r = ccc("bridge", "status", env=env)
        check("bridge status shows the unit", r.returncode == 0 and f"unit {b}" in r.stdout, r.stdout.strip()[:200])
        r = ccc("browser", "status", env=env)
        check("browser status shows the unit", r.returncode == 0 and f"unit {u}" in r.stdout)
        t0 = time.time()
        r = ccc("bridge", "stop", env=env)
        check("bridge stop → unit gone", r.returncode == 0 and not active(b), f"{time.time() - t0:.1f}s {r.stdout.strip()}")
        r = ccc("browser", "stop", env=env)
        check("browser stop → unit gone, CDP down", r.returncode == 0 and not active(u)
              and "DOWN" in ccc("browser", "status", env=env).stdout, r.stdout.strip())

        # a unit started by hand (like the lead's ccc-browser on 9222) is adopted, not duplicated
        h = f"ccc-browser-handmade-{p + 1}"
        subprocess.run(["systemd-run", "--user", f"--unit={h}", "--collect", "--quiet", "-p", "MemoryMax=2G", "--",
                        chromium_binary(), "--headless=new", f"--remote-debugging-port={p + 1}",
                        f"--user-data-dir={tmp / 'profile2'}", "--no-first-run", "about:blank"], check=True)
        time.sleep(3)
        env1 = dict(env, CCC_CDP_PORT=str(p + 1))
        r = ccc("browser", "start", "--headless", "--profile", tmp / "profile3", env=env1)
        check("browser start on a port served by a hand-started unit → adopted, no second browser",
              r.returncode == 0 and "already answers" in r.stdout and h in r.stdout and not active(f"ccc-browser-{p + 1}"),
              r.stdout.strip()[:160])
        r = ccc("browser", "status", env=env1)
        check("browser status names the adopted unit", h in r.stdout)
        r = ccc("browser", "stop", env=env1)
        check("browser stop ends the adopted unit", r.returncode == 0 and not active(h), r.stdout.strip())

        # no user manager (CCC_NO_SYSTEMD=1): direct process, DISPLAY imported from the user manager
        env2 = dict(env, CCC_CDP_PORT=str(p + 2), CCC_NO_SYSTEMD="1")
        r = ccc("browser", "start", "--headless", "--profile", tmp / "profile4", "--url", "about:blank", env=env2)
        bj = json.loads((run / "browser.json").read_text())
        fallback_pid = bj.get("pid")
        check("CCC_NO_SYSTEMD=1 → direct process, no unit", r.returncode == 0 and bj.get("unit") is None
              and "no systemd unit" in r.stdout and not active(f"ccc-browser-{p + 2}"), r.stdout.strip()[:120])
        check("fallback env gets DISPLAY from the user manager", all(svc.with_display({}).get(k) == v for k, v in want.items()))
        r = ccc("browser", "stop", env=env2)
        check("fallback browser stop", r.returncode == 0 and "DOWN" in ccc("browser", "status", env=env2).stdout, r.stdout.strip())
        check("the real ccc-browser unit (9222) untouched", real_pid is None or
              (active("ccc-browser") and prop("ccc-browser", "MainPID") == real_pid), f"{real_pid}")
    finally:
        for unit in mine + [f"ccc-browser-{p + 1}", f"ccc-browser-{p + 2}"]:
            if active(unit):
                ctl("stop", unit)
        if fallback_pid:
            try:
                os.killpg(int(fallback_pid), 15)
            except OSError:
                pass
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


def _bytes(v: str) -> int:
    units = {"K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}
    return int(float(v[:-1]) * units[v[-1].upper()]) if v and v[-1].upper() in units else int(v)


if __name__ == "__main__":
    sys.exit(main())
