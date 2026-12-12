"""Home-internet blip mid-level: the mock's systemd unit is stopped for 3 minutes, then started again, and the
flow must continue with no human.

  .venv/bin/python -m harness.bridge.tests.e2e_net [--cdp 9346] [--ports 8794] [--outage 180]

Before the outage: level 1 files, 1-a submitted (correct); the portal session expires while run/login.json is
missing (an auth incident that has to survive the outage); level 1's archive is moved away (a "missed download").
During the outage (login.json back): one net.down, probes at 15 s → 30 s → 60 s → 60 s, no auth strike, no
capability.fail; `web download 1` → NETWORK DOWN (exit 3); a `web submit` of 1-a, 2-b, 3-c started 30 s before
the end waits. After the restart: net.up, auth.restored by auto re-login, level 1's archive downloaded again,
the waiting submit uploads only 2-b and 3-c (1-a already accepted) → level.passed 1 → level 2 files, and a level-2
submission works. Units ccc-mock-P / ccc-browser-C / ccc-bridge-C are stopped at the end.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from .e2e_mock import CCC, RESULTS, ROOT, ccc, check, events, solve, unzip_level, wait_event


def ts(e) -> float:
    return datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9346)
    ap.add_argument("--ports", type=int, default=8794)
    ap.add_argument("--outage", type=float, default=180)
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp not in (9301, 9222) and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-net-"))
    run, levels, work = tmp / "run", tmp / "levels", tmp / "work"
    run.mkdir()
    work.mkdir()
    login = run / "login.json"

    def write_login():
        login.write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
        login.chmod(0o600)
    write_login()
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0", CCC_BRIDGE_KEEPALIVE_S="10",
               CCC_BRIDGE_RELOGIN_S="5")
    env.pop("CCC_BRIDGE_NET_BACKOFF", None)  # the real schedule: 15 s → 30 s → 60 s → every 60 s
    ports = ["--portal-port", pp, "--game-port", gp, "--files-port", fp]
    import tomllib
    slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
    mock_unit = f"ccc-mock-{pp}"
    bg = None
    print(f"temp dir {tmp}")
    try:
        r = ccc("mock", "serve", "--daemon", *ports, env=env)
        check("mock serve (systemd unit)", r.returncode == 0 and subprocess.run(
            ["systemctl", "--user", "is-active", mock_unit], capture_output=True, text=True).stdout.strip() == "active",
            r.stdout.strip()[-120:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug}/game", env=env)
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout, r.stdout.strip()[-120:])
        r = ccc("contest", "arm", "--now", env=env, timeout=300)
        check("contest arm → level 1 files", r.returncode == 0 and (levels / "l1/raw").exists(), r.stdout.strip()[-120:])
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 1, 60)
        files = unzip_level(env, 1, work)
        out = work / "out1"
        out.mkdir()
        for i in ("1-a", "2-b", "3-c"):
            (out / f"out_level-1_{i}.txt").write_text(solve(1, files[f"in_level-1_{i}.txt"], env))
        r = ccc("web", "submit", 1, out / "out_level-1_1-a.txt", env=env)
        check("before the outage: 1-a correct", r.returncode == 0 and "1/1 correct" in r.stdout, r.stdout.strip()[-80:])

        # an auth incident that must survive the outage: session expired while no credentials are saved
        login.unlink()
        n0 = len(events(env))
        ccc("mock", "expire-session", env=env)
        e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "auth.lost", 40)
        check("session expired (no login.json yet) → auth.lost", e is not None, (e or {}).get("detail", "")[:80])
        # a missed download: level 1's archive is gone from this contest's raw/
        hide = work / "hidden-l1"
        hide.mkdir()
        for z in (levels / "l1/raw").glob("level-1*.zip"):
            z.rename(hide / z.name)

        # ---- outage
        n_out = len(events(env))
        t_down = time.time()
        subprocess.run(["systemctl", "--user", "stop", mock_unit], check=True)
        write_login()  # credentials are back: the bridge must still not burn its 3 strikes on a dead network
        print(f"mock unit {mock_unit} stopped at {time.strftime('%H:%M:%S')}")
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "net.down", 60)
        check("net.down within 60 s of the outage", e is not None,
              f"{(ts(e) - t_down) if e else 0:.0f}s {(e or {}).get('detail', '')[:100]}")
        time.sleep(max(0.0, t_down + 40 - time.time()))
        r = ccc("web", "download", 1, env=dict(env, CCC_BRIDGE_NET_WAIT_S="5"), timeout=120)
        check("web download during the outage → NETWORK DOWN, exit 3", r.returncode == 3 and "NETWORK DOWN" in r.stdout,
              f"rc={r.returncode} {r.stdout.strip()[-120:]}")
        time.sleep(max(0.0, t_down + a.outage - 30 - time.time()))
        bg = subprocess.Popen([CCC, "web", "submit", "1", *[str(out / f"out_level-1_{i}.txt") for i in ("1-a", "2-b", "3-c")]],
                              env=env, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(max(0.0, t_down + a.outage - time.time()))
        ev_out = events(env)[n_out:]
        check("during the outage: no capability.fail, no auth strike, one net.down",
              not [x for x in ev_out if x["type"] == "capability.fail"]
              and not [x for x in ev_out if x["type"] == "bridge.error" and "auto re-login failed" in x.get("detail", "")]
              and sum(1 for x in ev_out if x["type"] == "net.down") == 1,
              str([(x["type"], x.get("capability") or x.get("detail", "")[:60]) for x in ev_out
                   if x["type"] in ("capability.fail", "bridge.error", "net.down")])[:300])
        check("the submit started during the outage is still waiting", bg.poll() is None)

        # ---- network back
        r = ccc("mock", "serve", "--daemon", *ports, env=env)
        t_up = time.time()
        print(f"mock unit started again at {time.strftime('%H:%M:%S')} ({t_up - t_down:.0f}s outage)")
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "net.up", 120)
        check("net.up within 70 s of the restart (backoff ≤ 60 s)", e is not None and ts(e) - t_up <= 70,
              f"{(ts(e) - t_up) if e else 0:.0f}s after restart, down_s={(e or {}).get('down_s')}")
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "auth.restored", 120)
        check("auth.restored by auto re-login after net.up", e is not None, (e or {}).get("source", ""))
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "level.files" and e["level"] == 1
                       and any(f.endswith(".zip") for f in e["files"]), 120)
        check("catch-up: level 1's missed archive downloaded again", e is not None and any(
            (levels / "l1/raw").glob("level-1*.zip")), str((e or {}).get("files")))
        try:
            so, _ = bg.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            bg.kill()
            so = "timeout"
        print(so[-1500:])
        sent = [x for x in events(env)[n_out:] if x["type"] == "submit.sent" and x["level"] == 1]
        check("the waiting submit went through after recovery: 3/3 correct, 1-a not uploaded again",
              bg.returncode == 0 and "3/3 correct" in so and "already accepted" in so
              and sorted(x["file_id"] for x in sent) == ["2-b", "3-c"], f"rc={bg.returncode} sent={[x['file_id'] for x in sent]}")
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "level.passed" and e["level"] == 1, 30)
        check("level.passed 1", e is not None, (e or {}).get("reason", ""))
        e = wait_event(env, lambda e: e["seq"] > n_out and e["type"] == "level.files" and e["level"] == 2
                       and any(f.endswith(".zip") for f in e["files"]), 90)
        check("level 2 detected and its files downloaded", e is not None)
        files2 = unzip_level(env, 2, work)
        out2 = work / "out2"
        out2.mkdir()
        ins = sorted(k for k in files2 if k.startswith("in_level-2_") and "example" not in k)
        for k in ins:
            (out2 / k.replace("in_level-", "out_level-")).write_text(solve(2, files2[k], env))
        r = ccc("web", "submit", 2, *sorted(out2.iterdir()), env=env)
        check("a level-2 submission after recovery works", r.returncode == 0 and f"{len(ins)}/{len(ins)} correct" in r.stdout,
              r.stdout.strip().splitlines()[-1] if r.stdout else r.stderr[-200:])

        ev = events(env)
        log = (run / "bridge.log").read_text()
        probes = [datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f").timestamp()
                  for m in re.finditer(r"^(\S+ \S+) INFO bridge: network probe \d+:", log, re.M)]
        gaps = [round(b - a_, 0) for a_, b in zip(probes, probes[1:])]
        check("probe spacing follows the backoff (≈30, 60, 60 … after the first 15)",
              len(probes) >= 3 and all(abs(g - w) <= 25 for g, w in zip(gaps, [30, 60, 60, 60, 60])), f"gaps {gaps}")
        check("whole run: no capability.fail; exactly one net.down and one net.up",
              not [x for x in ev if x["type"] == "capability.fail"]
              and sum(1 for x in ev if x["type"] == "net.down") == 1 and sum(1 for x in ev if x["type"] == "net.up") == 1,
              str([x.get("capability") for x in ev if x["type"] == "capability.fail"]))
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
    finally:
        if bg is not None and bg.poll() is None:
            bg.kill()
        ccc("bridge", "stop", env=env)
        ccc("browser", "stop", env=env)
        ccc("mock", "stop", env=env)
        for u in (mock_unit, f"ccc-browser-{a.cdp}", f"ccc-bridge-{a.cdp}"):
            subprocess.run(["systemctl", "--user", "stop", u], capture_output=True)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
