"""Headless contest browser by default + the read-only live view (`./ccc browser view`).

  .venv/bin/python -m harness.bridge.tests.e2e_view [--cdp 9347] [--ports 8800] [--view 8771]

`browser start` without flags follows contest.toml [browser] headless = true: --headless=new, 1600×1000 and a
headed-looking UA (Chrome/<major>.0.0.0, no "Headless"), navigator.webdriver false; --headed gets the
anti-throttle flags instead (checked on the argument list: no window is opened). The view runs as unit
ccc-view-<port>, serves an MJPEG stream capped at --fps, the last 20 events, GET only (no input), binds to
127.0.0.1 and never 0.0.0.0. Units ccc-mock-P / ccc-browser-C / ccc-view-V… are stopped.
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
import urllib.error
import urllib.request
from pathlib import Path

from .e2e_mock import RESULTS, ROOT, ccc, check


def active(unit: str) -> bool:
    return subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True).stdout.strip() == "active"


def prop(unit: str, name: str) -> str:
    return subprocess.run(["systemctl", "--user", "show", unit, "-p", name, "--value"], capture_output=True,
                          text=True).stdout.strip()


def get(url: str, method: str = "GET", timeout: float = 5) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, method=method, data=b"x" if method == "POST" else None)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers.get("content-type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("content-type", "")


def read_stream(url: str, seconds: float) -> list[bytes]:
    """JPEG parts received from an MJPEG stream within `seconds`."""
    import socket
    from urllib.parse import urlparse
    u = urlparse(url)
    s = socket.create_connection((u.hostname, u.port), timeout=seconds + 5)
    s.sendall(f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}\r\n\r\n".encode())
    buf, t0 = b"", time.time()
    s.settimeout(0.5)
    while time.time() - t0 < seconds:
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        if not chunk:
            break
        buf += chunk
    s.close()
    return [p for p in buf.split(b"--frame\r\n")[1:] if b"\r\n\r\n\xff\xd8" in p]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9347)
    ap.add_argument("--ports", type=int, default=8800)
    ap.add_argument("--view", type=int, default=8771)
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp not in (9301, 9222) and a.view != 8765
    pp, gp, fp, vp, vt = a.ports, a.ports + 1, a.ports + 2, a.view, a.view + 1
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-view-"))
    run = tmp / "run"
    run.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_NOTIFY="0")
    sys.path.insert(0, str(ROOT))
    from harness.bridge import browser as B
    exe = B.chromium_binary()
    major = B.chrome_major(exe)
    import tomllib
    slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
    units = [f"ccc-mock-{pp}", f"ccc-browser-{a.cdp}", f"ccc-view-{vp}", f"ccc-view-{vt}"]
    print(f"temp dir {tmp}")
    try:
        check("contest.toml [browser] headless = true", B.default_headless())
        r = ccc("mock", "serve", "--daemon", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        time.sleep(1)
        r = ccc("browser", "start", "--profile", tmp / "profile", "--url", f"http://127.0.0.1:{pp}/contests/{slug}/game",
                env=env)  # no --headless: the contest default
        ex = prop(f"ccc-browser-{a.cdp}", "ExecStart")
        check("browser start without flags → headless unit with 1600×1000 and a headed UA",
              r.returncode == 0 and "headless" in r.stdout and "--headless=new" in ex and "--window-size=1600,1000" in ex
              and f"Chrome/{major}.0.0.0 Safari/537.36" in ex, r.stdout.strip().splitlines()[0][:120])
        time.sleep(3)
        r = ccc("web", "eval", "() => [navigator.userAgent, navigator.webdriver, innerWidth, innerHeight]",
                "--frame", "main", env=env)
        out = r.stdout
        check("page sees a normal UA (no Headless), webdriver false, 1600 px wide",
              f"Chrome/{major}.0.0.0" in out and "Headless" not in out and "false" in out.lower() and "1600" in out,
              out.strip()[:200])
        hargs = B.launch_args(exe, 1, "/p", "about:blank", headless=False)
        check("--headed: anti-throttle flags, no --headless (argument list only)",
              all(f in hargs for f in B.HEADED_ARGS) and not any(x.startswith("--headless") for x in hargs))

        # ---- live view on 127.0.0.1
        r = ccc("browser", "view", "--port", vp, "--bind", "127.0.0.1", "--cdp-port", a.cdp, "--fps", "4", env=env)
        u = f"ccc-view-{vp}"
        check("browser view → unit ccc-view-V, app.slice, MemoryMax 400M", r.returncode == 0 and active(u)
              and "/app.slice/" in prop(u, "ControlGroup") and prop(u, "MemoryMax") == str(400 * 2**20), r.stdout.strip()[:160])
        base = f"http://127.0.0.1:{vp}"
        code, body, ct = get(base + "/")
        low = body.decode().lower()
        check("GET / → the page: <img src=/stream>, events panel, no input controls",
              code == 200 and '<img src="/stream"' in low and "/events" in low
              and not any(t in low for t in ("<input", "<form", "<button", "<textarea")), f"{code} {len(body)}B")
        time.sleep(2)
        code, body, ct = get(base + "/frame.jpg")
        check("GET /frame.jpg → a JPEG of the contest tab", code == 200 and body[:2] == b"\xff\xd8" and ct == "image/jpeg",
              f"{code} {len(body)}B")
        # make the page repaint continuously, then count stream frames over 5 s (cap 4 fps → ≤ ~22)
        ccc("web", "eval", "() => { const d = document.createElement('div'); d.style.cssText = 'position:fixed;top:0;"
            "left:0;background:#ff0;z-index:99999;font:30px monospace'; document.body.appendChild(d); "
            "setInterval(() => d.textContent = Date.now(), 30); return 1; }", "--frame", "main", env=env)
        time.sleep(1)
        parts = read_stream(base + "/stream", 5)
        check("GET /stream: MJPEG parts flow, capped by --fps 4", 8 <= len(parts) <= 24, f"{len(parts)} frames in 5 s")
        code, body, _ = get(base + "/healthz")
        h = json.loads(body)
        check("/healthz: screencast of the portal game page", code == 200 and h.get("frames", 0) > 3
              and f"127.0.0.1:{pp}" in (h.get("page") or ""), str(h))
        for i in range(25):
            subprocess.run([str(ROOT / "ccc"), "emit", "level.detected", json.dumps({"level": i, "source": f"t{i}"})],
                           env=env, cwd=ROOT, capture_output=True)
        subprocess.run([str(ROOT / "ccc"), "emit", "bridge.error",
                        json.dumps({"detail": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789"})],
                       env=env, cwd=ROOT, capture_output=True)
        code, body, _ = get(base + "/events")
        ev = json.loads(body)
        check("/events: the last 20, newest last, secrets redacted", code == 200 and len(ev) == 20
              and ev[-1]["type"] == "bridge.error" and "abcdefghijklmnop" not in body.decode()
              and ev[-2].get("level") == 24, f"{len(ev)} {ev[-1] if ev else None}")
        code, _, _ = get(base + "/", method="POST")
        code2, _, _ = get(base + "/json/version")
        check("read-only: POST → 405, nothing else is served (404)", code == 405 and code2 == 404, f"{code} {code2}")
        r = ccc("browser", "view", "--port", vp, "--bind", "127.0.0.1", "--status", env=env)
        check("view --status → UP", r.returncode == 0 and "view UP" in r.stdout, r.stdout.strip()[:120])

        # ---- binding rules
        r = ccc("browser", "view", "--port", vt, "--bind", "0.0.0.0", "--cdp-port", a.cdp, env=env)
        check("--bind 0.0.0.0 refused", r.returncode == 1 and "refusing" in r.stdout and not active(f"ccc-view-{vt}"))
        r = ccc("browser", "view", "--port", vp, "--stop", env=env)
        check("view --stop → unit gone, port closed", r.returncode == 0 and not active(u)
              and subprocess.run(["ss", "-ltn"], capture_output=True, text=True).stdout.count(f":{vp} ") == 0)
    finally:
        for un in units:
            subprocess.run(["systemctl", "--user", "stop", un], capture_output=True)
        ccc("browser", "stop", env=env)
        ccc("mock", "stop", env=env)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
