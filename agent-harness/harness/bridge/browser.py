"""`browser start|stop|status`: the dedicated Chromium the human logs into.

Launched as its own systemd --user service `ccc-browser-<port>` (svc.py): outside herdr's cgroup, so a herdr OOM
kill cannot take it down; DISPLAY from the user manager; MemoryMax = [limits] browser_mem. An already running
`ccc-browser*` unit on the port (e.g. one started by hand) is adopted. Without a user manager: a detached
process with DISPLAY imported. No automation flags: to the site it is a normal browser with remote debugging.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time

from . import common as C
from . import svc
from .conn import cdp_version
from ..config import RUN, cfg


def chromium_binary(override: str | None = None) -> str:
    b = override or os.environ.get("CCC_BROWSER_BINARY") or cfg().get("browser", {}).get("binary") or ""
    if b:
        return b
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        return p.chromium.executable_path


HEADLESS_ARGS = ["--headless=new", "--window-size=1600,1000"]
# headed: keep rendering/timers going when the window is in the background (does not help when minimised on
# Wayland: then nothing renders at all, hence headless by default)
HEADED_ARGS = ["--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
               "--disable-background-timer-throttling"]


def default_headless() -> bool:
    """contest.toml [browser] headless (true for the contest)."""
    return bool(cfg().get("browser", {}).get("headless", False))


def chrome_major(exe: str) -> str | None:
    import re
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.\d+\.\d+\.\d+", out)
    return m.group(1) if m else None


def headed_user_agent(exe: str) -> str | None:
    """The UA a headed Chrome of this version sends (headless says "HeadlessChrome")."""
    major = chrome_major(exe)
    return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 "
            f"Safari/537.36") if major else None


def launch_args(exe: str, port: int, prof, url: str, headless: bool) -> list[str]:
    args = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={prof}", "--no-first-run",
            "--no-default-browser-check"]
    if headless:
        args += HEADLESS_ARGS
        ua = headed_user_agent(exe)
        if ua:
            args.append(f"--user-agent={ua}")
    else:
        args += HEADED_ARGS
    return args + [url]


def set_restore_on_startup(prof) -> None:
    """Preference session.restore_on_startup=1 ("continue where you left off"): Chrome then keeps
    session-only cookies (the portal's SESSION) across a browser restart. Only while it is not running."""
    import json
    pf = prof / "Default" / "Preferences"
    try:
        prefs = json.loads(pf.read_text(encoding="utf-8")) if pf.exists() else {}
    except (OSError, ValueError):
        return  # unreadable: leave Chrome's own file alone
    sess = prefs.setdefault("session", {})
    if sess.get("restore_on_startup") == 1:
        return
    sess["restore_on_startup"] = 1
    pf.parent.mkdir(parents=True, exist_ok=True)
    tmp = pf.with_name("Preferences.ccc-tmp")
    tmp.write_text(json.dumps(prefs), encoding="utf-8")
    os.replace(tmp, pf)


def port_units(port: int) -> list[str]:
    """Active ccc-browser* units serving this CDP port (ours: ccc-browser-<port>; hand-started: any name)."""
    return svc.find_units("ccc-browser", f"--remote-debugging-port={port} ") if svc.available() else []


def _adopt(port: int, unit: str) -> None:
    bj = C.read_json(C.BROWSER_JSON, {}) or {}
    if bj.get("port") != port or bj.get("unit") != unit:
        C.write_json(C.BROWSER_JSON, {"pid": svc.main_pid(unit), "port": port, "unit": unit,
                                      "profile": bj.get("profile") if bj.get("port") == port else None,
                                      "adopted": C.now_iso()})


def start(port: int, profile: str | None, url: str | None, headless: bool | None, binary: str | None) -> int:
    """headless None = contest.toml [browser] headless."""
    headless = default_headless() if headless is None else headless
    ver = cdp_version(port)
    units = port_units(port)
    if not ver and units:  # a unit is up but CDP not (yet): never start a second Chrome on the profile
        for _ in range(100):
            ver = cdp_version(port, timeout=0.5)
            if ver:
                break
            time.sleep(0.2)
        else:
            print(f"unit {units[0]} is active but CDP on port {port} does not answer; ./ccc browser stop first")
            return 1
    if ver:
        print(f"a browser already answers on port {port}: {ver.get('Browser')} (not starting another)")
        if units:
            _adopt(port, units[0])
            print(f"  unit {units[0]} ({svc.memory(units[0])})")
        bj = C.read_json(C.BROWSER_JSON, {}) or {}
        if bj.get("port") == port and not units:
            print(f"  pid {bj.get('pid')} profile {bj.get('profile')}")
        return 0
    prof = C.profile_dir(profile)
    prof.mkdir(parents=True, exist_ok=True)
    set_restore_on_startup(prof)
    exe = chromium_binary(binary)
    url = url or cfg().get("browser", {}).get("start_url") or "about:blank"
    args = launch_args(exe, port, prof, url, headless)
    RUN.mkdir(parents=True, exist_ok=True)
    logp = RUN / f"browser-{port}.log"
    unit, proc = None, None
    if svc.available():
        unit = svc.unit_name("browser", port)
        # a renderer killed for memory must not stop the whole browser (OOMPolicy=continue)
        ok, msg = svc.start(unit, args, mem=svc.limit("browser_mem", "6G"), log=logp,
                            props={"OOMPolicy": "continue", "TimeoutStopSec": "20"})
        if not ok:
            print(f"systemd-run failed ({msg[:200]}); starting it directly instead")
            unit = None
    if unit is None:
        env = svc.with_display(os.environ)  # a restarted herdr pane has no DISPLAY
        if len(env.get("TMPDIR", "")) > 40:  # Chrome's SingletonSocket path must stay < 108 chars
            env.pop("TMPDIR")
        logf = open(logp, "ab")
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True,
                                close_fds=True, env=env)
    for _ in range(100):
        ver = cdp_version(port, timeout=0.5)
        if ver:
            break
        if (proc is not None and proc.poll() is not None) or (unit and not svc.is_active(unit)):
            print(f"browser exited; see {logp}")
            return 1
        time.sleep(0.2)
    else:
        print(f"browser started but CDP on port {port} did not answer within 20s; see {logp}")
        return 1
    pid = svc.main_pid(unit) if unit else proc.pid
    C.write_json(C.BROWSER_JSON, {"pid": pid, "port": port, "unit": unit, "binary": exe, "profile": str(prof),
                                  "headless": headless, "started": C.now_iso()})
    how = f"unit {unit} (MemoryMax {svc.limit('browser_mem', '6G')})" if unit else f"pid {pid} (no systemd unit)"
    print(f"browser started: {how}, CDP port {port}, {'headless' if headless else 'HEADED'}, profile {prof}\n"
          f"  {ver.get('Browser')}  → {url}")
    return 0


def _cdp_close(port: int) -> bool:
    """Graceful Browser.close over CDP: Chrome flushes cookies/session before exiting."""
    import asyncio
    from .conn import connect

    async def _close():
        async with connect(port) as b:
            s = await b.new_browser_cdp_session()
            try:
                await s.send("Browser.close")
            except Exception:  # noqa: BLE001
                pass
    try:
        asyncio.run(_close())
    except Exception:  # noqa: BLE001
        return False
    for _ in range(50):
        if not cdp_version(port, timeout=0.3):
            return True
        time.sleep(0.2)
    return False


def stop(port: int) -> int:
    bj = C.read_json(C.BROWSER_JSON, {}) or {}
    pid = bj.get("pid") if bj.get("port") == port else None
    units = port_units(port)
    if bj.get("port") == port and bj.get("unit") and bj["unit"] not in units and svc.is_active(bj["unit"]):
        units.append(bj["unit"])
    if units:  # graceful CDP close first (Chrome flushes cookies), then make sure the unit is gone
        closed = bool(cdp_version(port)) and _cdp_close(port)
        for _ in range(50 if closed else 0):
            if not any(svc.is_active(u) for u in units):
                break
            time.sleep(0.2)
        left = [u for u in units if svc.is_active(u) and not svc.stop(u)]
        print(f"browser unit {', '.join(units)} " + (f"did not stop: {left}" if left else "stopped"))
        return 1 if left else 0
    if cdp_version(port) and _cdp_close(port):
        for _ in range(50):
            if not pid or not C.pid_alive(pid):
                break
            time.sleep(0.2)
    if pid and C.pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            os.kill(pid, signal.SIGTERM)
        for _ in range(50):
            if not C.pid_alive(pid) and not cdp_version(port, timeout=0.3):
                break
            time.sleep(0.2)
        else:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
        print(f"browser pid {pid} stopped")
        return 0
    if pid:
        print(f"browser pid {pid} closed")
        return 0
    if not cdp_version(port):
        print(f"browser on port {port} closed (or was not running)")
        return 0
    print(f"browser on port {port} did not close")
    return 1


def status(port: int) -> int:
    ver = cdp_version(port)
    bj = C.read_json(C.BROWSER_JSON, {}) or {}
    units = port_units(port)
    if ver:
        print(f"browser UP on port {port}: {ver.get('Browser')}")
        for u in units:
            print(f"  unit {u} (pid {svc.main_pid(u)}, {svc.memory(u)})")
        if bj.get("port") == port and not units:
            print(f"  pid {bj.get('pid')} ({'alive' if C.pid_alive(bj.get('pid')) else 'not ours'}), "
                  f"profile {bj.get('profile')}, headless={bj.get('headless')}")
        try:
            import json
            import urllib.request
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
                for t in json.loads(r.read()):
                    if t.get("type") in ("page", "iframe"):
                        print(f"  {t['type']:6s} {t.get('title', '')[:40]:40s} {t.get('url', '')[:100]}")
        except Exception:  # noqa: BLE001
            pass
        return 0
    if units:
        print(f"browser unit {', '.join(units)} is active but CDP on port {port} does not answer")
        return 1
    print(f"browser DOWN (nothing on port {port})")
    return 1
