"""End-to-end bridge test against the mock platform (./ccc mock serve).

Everything isolated: temp CCC_RUN_DIR/CCC_LEVELS_DIR, own headless Chromium on a 93xx port with a
temp profile (never 9222 / ~/.ccc-browser), mock on non-default ports.

  .venv/bin/python -m harness.bridge.tests.e2e_mock [--cdp 9321] [--ports 8750] [--keep] [--intake]

Checks: attach, game.info, auth capture (+ redaction), level 1 auto-detect + auto-download,
wrong then right UI submit (batch file input), cooldown, level.passed via passedAt, level 2
auto-detect, API submit via MANIFEST, sandbox fetch + render, manual (human) submit seen by the
daemon, snap, web state/fetch, capture logs.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CCC = str(ROOT / "ccc")
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""), flush=True)
    return ok


def ccc(*args, env, timeout=180, check_rc=False) -> subprocess.CompletedProcess:
    r = subprocess.run([CCC, *map(str, args)], env=env, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if check_rc and r.returncode != 0:
        print(r.stdout, r.stderr)
    return r


def events(env) -> list[dict]:
    p = Path(env["CCC_RUN_DIR"]) / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def wait_event(env, pred, timeout=60) -> dict | None:
    t = time.time()
    while time.time() - t < timeout:
        for e in events(env):
            if pred(e):
                return e
        time.sleep(0.3)
    return None


def solve(n: int, inp: Path, env) -> str:
    r = ccc("mock", "solve", n, inp, env=env, timeout=120)
    return r.stdout


def unzip_level(env, n: int, work: Path) -> dict[str, Path]:
    raw = Path(env["CCC_LEVELS_DIR"]) / f"l{n}" / "raw"
    z = sorted(raw.glob(f"level-{n}*.zip"))[0]
    d = work / f"l{n}"
    d.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(z) as zf:
        zf.extractall(d)
    return {p.name: p for p in d.iterdir()}


async def human_submit(port: int, game_port: int, files: list[str]) -> None:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", no_defaults=True)
        await asyncio.sleep(0.5)
        for pg in b.contexts[0].pages:
            for fr in pg.frames:
                if f":{game_port}" in fr.url:
                    await fr.locator("button.level-tab", has_text="Level 3").first.click()  # a human picks the tab
                    await asyncio.sleep(0.5)
                    await fr.locator("input[type=file]").first.set_input_files(files)
                    await asyncio.sleep(3)
                    return


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9321)
    ap.add_argument("--ports", type=int, default=8750)
    ap.add_argument("--keep", action="store_true", help="leave mock/browser/bridge running and the temp dir")
    ap.add_argument("--no-intake", action="store_true", help="do not let the bridge run intake (default: it does)")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399, "tests must use CDP ports 9300-9399"
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-e2e-"))
    env = dict(os.environ, CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0" if a.no_intake else "1", CCC_BRIDGE_NOTIFY="0", CCC_BRIDGE_KEEPALIVE_S="5")
    run, levels, work = tmp / "run", tmp / "levels", tmp / "work"
    work.mkdir(parents=True)
    run.mkdir(parents=True)
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    print(f"temp dir {tmp}")
    slug = None
    try:
        r = ccc("mock", "serve", "--daemon", "--portal-port", pp, "--game-port", gp, "--files-port", fp, env=env)
        check("mock serve", r.returncode == 0, r.stdout.strip()[-200:] or r.stderr[-300:])
        time.sleep(1.0)
        import tomllib
        slug = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
        url = f"http://127.0.0.1:{pp}/contests/{slug}/game"
        r = ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url", url, env=env)
        check("browser start (headless, temp profile)", r.returncode == 0, r.stdout.strip().splitlines()[0] if r.stdout else r.stderr)
        r = ccc("bridge", "run", env=env)
        check("bridge run (daemon)", r.returncode == 0 and "attached" in r.stdout, r.stdout.strip())

        e = wait_event(env, lambda e: e["type"] == "auth.restored", 40)
        check("logged-out portal → auto login from run/login.json", e is not None, (e or {}).get("source", ""))
        e = wait_event(env, lambda e: e["type"] == "game.info", 40)
        check("game.info emitted", e is not None and e.get("count") == 4,
              f"levels={[(L['n'], L['optimization'], L['sandbox']) for L in (e or {}).get('levels', [])]}")
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 1, 40)
        check("level 1 detected", e is not None, (e or {}).get("source", ""))
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 1 and any(f.endswith(".zip") for f in e["files"]), 60)
        check("level 1 ZIP auto-downloaded into levels/l1/raw", e is not None and (levels / "l1/raw/level-1.zip").exists(),
              str((e or {}).get("files")))
        check("game-info copied to levels/l1/raw", (levels / "l1/raw/game-info.json").exists())
        sec = json.loads((run / "secrets.json").read_text()) if (run / "secrets.json").exists() else {}
        check("auth captured in run/secrets.json (0600)", bool(sec.get("authorization")) and
              oct((run / "secrets.json").stat().st_mode & 0o777) == "0o600", f"keys={sorted(sec)}")
        tok = sec.get("authorization") or "@@none@@"
        leaks = []
        for p in list((run / "capture").rglob("*")) + list(levels.rglob("*")) + [run / "events.jsonl"]:
            if p.is_file() and p.stat().st_size < 50_000_000 and tok.encode() in p.read_bytes():
                leaks.append(str(p.relative_to(tmp)))
        check("token not in capture/levels/events", not leaks, ", ".join(leaks[:5]))
        net = (run / "capture/net.jsonl").read_text().splitlines()
        game_lines = [json.loads(x) for x in net if f":{gp}" in x]
        check("OOPIF game traffic in net.jsonl", any("/api/contestant/" in g["url"] for g in game_lines),
              f"{len(game_lines)} game requests")
        check("SSE captured", (run / "capture/sse.jsonl").exists() and (run / "capture/sse.jsonl").stat().st_size > 0)

        # --- level 1: one wrong, then all right (UI batch input)
        files = unzip_level(env, 1, work)
        ids = ["1-a", "2-b", "3-c"]
        outd = work / "out1"
        outd.mkdir()
        for i in ids:
            (outd / f"out_level-1_{i}.txt").write_text(solve(1, files[f"in_level-1_{i}.txt"], env))
        wrong = work / "wrong" / "out_level-1_1-a.txt"
        wrong.parent.mkdir()
        wrong.write_text("1 2 3\n")
        r = ccc("web", "submit", 1, wrong, env=env)
        print(r.stdout)
        e = wait_event(env, lambda e: e["type"] == "submit.result" and e["level"] == 1 and e["file_id"] == "1-a", 30)
        check("wrong submit → WRONG verdict with cases", e is not None and e["correct"] is False and e["n_cases"] >= 1,
              (e or {}).get("message", ""))
        t0 = time.time()
        r = ccc("web", "submit", 1, *[outd / f"out_level-1_{i}.txt" for i in ids], env=env)
        print(r.stdout)
        check("UI batch submit of 3 files all correct", r.returncode == 0 and "3/3 correct" in r.stdout,
              f"{time.time() - t0:.1f}s (includes waiting out the 1-a cooldown)")
        e = wait_event(env, lambda e: e["type"] == "level.passed" and e["level"] == 1, 20)
        check("level.passed 1", e is not None, (e or {}).get("reason", ""))
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 2, 20)
        check("level 2 detected", e is not None, (e or {}).get("source", ""))
        e = wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 2 and any(f.endswith(".zip") for f in e["files"]), 60)
        check("level 2 ZIP auto-downloaded", e is not None)
        own = [x for x in events(env) if x["type"] == "submit.result" and x["level"] == 1]
        check("no duplicate verdict events (daemon skips own submits)", len(own) == 4, f"{len(own)} submit.result for L1")

        # --- level 2: API submit through MANIFEST
        files = unzip_level(env, 2, work)
        sub = levels / "l2" / "submit"
        sub.mkdir(parents=True, exist_ok=True)
        man = {"cand": "ref", "gate_pass": True, "files": []}
        for i in ["1-a", "2-b"]:
            p = sub / f"out_level-2_{i}.txt"
            p.write_text(solve(2, files[f"in_level-2_{i}.txt"], env))
            man["files"].append({"path": str(p), "file_id": i})
        (sub / "MANIFEST.json").write_text(json.dumps(man))
        r = ccc("web", "submit", 2, "--manifest", "--api", env=env)
        print(r.stdout)
        check("API submit via MANIFEST, L2 correct", r.returncode == 0 and "2/2 correct" in r.stdout)
        res = [x for x in events(env) if x["type"] == "submit.result" and x["level"] == 2]
        check("optimization score in verdict event", any(x.get("score") is not None or x.get("cases") is not None for x in res),
              str([(x["file_id"], x.get("score")) for x in res]))
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 3, 20)
        check("level 3 detected", e is not None)
        wait_event(env, lambda e: e["type"] == "level.files" and e["level"] == 3 and any(f.endswith(".zip") for f in e["files"]), 60)

        # --- level 3: sandbox
        r = ccc("web", "sandbox", 3, env=env)
        check("web sandbox 3 → levels/l3/raw/sandbox.html", r.returncode == 0 and (levels / "l3/raw/sandbox.html").exists(),
              r.stdout.strip()[-120:])
        files = unzip_level(env, 3, work)
        o3 = work / "out3"
        o3.mkdir()
        for i in ["1-a", "2-b"]:
            (o3 / f"out_level-3_{i}.txt").write_text(solve(3, files[f"in_level-3_{i}.txt"], env))
        png = work / "sb.png"
        r = ccc("web", "sandbox-render", 3, files["in_level-3_1-a.txt"], o3 / "out_level-3_1-a.txt", "--out", png, env=env)
        side = json.loads(png.with_suffix(".json").read_text()) if png.with_suffix(".json").exists() else {}
        check("sandbox-render → PNG, sandbox-ready seen", r.returncode == 0 and png.exists() and side.get("ready"),
              f"{png.stat().st_size if png.exists() else 0} bytes")

        # --- L3 1-a through the UI right after the API-submitted L2 (game UI still on the Level 2 tab)
        r = ccc("web", "submit", 3, o3 / "out_level-3_1-a.txt", env=env)
        print(r.stdout)
        check("UI submit selects the 'Level 3' tab (stale UI after API submits)", r.returncode == 0 and "1/1 correct" in r.stdout)
        # --- human submits L3 2-b by hand; the daemon must record it
        asyncio.run(human_submit(a.cdp, gp, [str(o3 / "out_level-3_2-b.txt")]))
        e = wait_event(env, lambda e: e["type"] == "submit.result" and e["level"] == 3 and e.get("source") == "browser", 20)
        check("manual submit seen by daemon (submit.result source=browser)", e is not None,
              f"correct={(e or {}).get('correct')}")
        e = wait_event(env, lambda e: e["type"] == "level.detected" and e["level"] == 4, 30)
        check("level 4 detected after manual pass", e is not None)

        # --- session expiry → keepalive → auto re-login → game page reload → game API works
        n0 = len(events(env))
        ccc("mock", "expire-session", env=env)
        e = wait_event(env, lambda e: e["type"] == "auth.lost" and e["seq"] > n0, 30)
        check("mock expire-session → auth.lost", e is not None, (e or {}).get("detail", ""))
        e = wait_event(env, lambda e: e["type"] == "auth.restored" and e["seq"] > n0, 60)
        check("→ auto re-login → auth.restored", e is not None, (e or {}).get("source", ""))
        time.sleep(4)
        r = ccc("web", "fetch", "/api/contestant/contestant-info", "-q", env=env)
        check("game API works after re-login (fresh token)", r.stdout.startswith("200"), r.stdout.strip()[:40])

        # --- snap, state, fetch
        r = ccc("web", "snap", env=env)
        print(r.stdout)
        snaps = sorted((levels / "l4/raw/snaps").glob("*")) if (levels / "l4/raw/snaps").exists() else []
        last = snaps[-1] if snaps else None
        check("web snap → levels/l4/raw/snaps/<ts>/ with game_text, game.png, hidden, aria",
              last is not None and all((last / f).exists() for f in ("game_text.txt", "game.png", "page.png",
                                                                     "game_hidden.txt", "game_aria.yaml", "game.html")))
        r = ccc("web", "state", env=env)
        print(r.stdout)
        check("web state shows game frame + level + verdicts", "← GAME" in r.stdout and "detected level: 4" in r.stdout
              and "auth headers captured: yes" in r.stdout)
        r = ccc("web", "fetch", "/api/contestant/contestant-info", "-q", env=env)
        check("web fetch contestant-info 200", r.returncode == 0 and r.stdout.startswith("200"), r.stdout.strip()[:100])
        r = ccc("web", "text", "--frame", "game", env=env)
        check("web text --frame game", "Level" in r.stdout)
        r = ccc("web", "eval", "() => document.querySelectorAll('input[type=file]').length", "--frame", "game", env=env)
        check("web eval", r.stdout.strip() == "1", r.stdout.strip())
        r = ccc("bridge", "status", env=env)
        check("bridge status RUNNING", r.returncode == 0 and "RUNNING" in r.stdout)
        # no orchestrator action between levels: level.passed N → next level's files (+ level.ready) by the daemon
        evs = events(env)
        from datetime import datetime

        def ts(e):
            return datetime.fromisoformat(e["ts"].replace("Z", "+00:00")).timestamp()
        for n in (1, 2, 3):
            p_ = next((e for e in evs if e["type"] == "level.passed" and e["level"] == n), None)
            f_ = next((e for e in evs if e["type"] == "level.files" and e["level"] == n + 1 and e.get("source") == "bridge"
                       and any(x.endswith(".zip") for x in e["files"])), None)
            r_ = next((e for e in evs if e["type"] == "level.ready" and e["level"] == n + 1), None)
            if a.no_intake:
                ok = p_ and f_ and ts(f_) - ts(p_) < 20
                check(f"level.passed {n} → L{n + 1} ZIP by the daemon < 20 s", bool(ok),
                      f"{ts(f_) - ts(p_):.1f}s" if p_ and f_ else "missing event")
            else:
                ok = p_ and f_ and r_ and ts(r_) - ts(p_) < 20
                check(f"level.passed {n} → L{n + 1} files by the daemon + level.ready < 20 s", bool(ok),
                      f"files {ts(f_) - ts(p_):.1f}s, ready {ts(r_) - ts(p_):.1f}s" if p_ and f_ and r_ else
                      f"passed={bool(p_)} files={bool(f_)} ready={bool(r_)}")
        r = ccc("web", "download", 4, "--ui-only", "--no-intake", env=env)
        dl = (run / "capture/downloads.jsonl")
        check("web download --ui-only: browser download via 'Download Level 4' recorded",
              r.returncode == 0 and dl.exists() and '"completed"' in dl.read_text(), r.stdout.strip().splitlines()[-1] if r.stdout else "")
        r = ccc("bridge", "doctor", "--web", env=env)
        print(r.stdout)
        check("bridge doctor --web on the mock: all OK", r.returncode == 0)
        r = ccc("bridge", "doctor", "--engine-diff", env=env)
        print(r.stdout)
        check("engine-diff on the mock engine bundle", "engine diff vs docs/PLATFORM.md" in r.stdout and "live game frame" in r.stdout)
        # bridge restarted after the game loaded: no captured token → the engine asks the portal for one
        ccc("bridge", "stop", env=env)
        (run / "secrets.json").unlink()
        r = ccc("bridge", "doctor", "--web", "--no-emit", env=env)
        sec = json.loads((run / "secrets.json").read_text()) if (run / "secrets.json").exists() else {}
        check("no captured token (bridge restarted): doctor --web all OK via a fresh /api/game-token",
              r.returncode == 0 and sec.get("token_source") == "api/game-token", r.stdout.strip().splitlines()[-1][:100])
        ccc("bridge", "run", env=env)
        pm = (run / "capture/postmessage.jsonl").read_text() if (run / "capture/postmessage.jsonl").exists() else ""
        check("postMessage auth-token captured, token redacted", "ccc:auth-token" in pm and "<redacted>" in pm)
        check("DOM capture", any((run / "capture/dom").glob("*-game.txt")))
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')} tracebacks")
        pw_leaks = [str(p.relative_to(tmp)) for p in list(run.rglob("*")) + list(levels.rglob("*"))
                    if p.is_file() and p.name != "login.json" and "profile" not in p.parts
                    and p.stat().st_size < 50_000_000 and b"test-pass-123" in p.read_bytes()]
        check("login password only in run/login.json", not pw_leaks, ", ".join(pw_leaks[:5]))
    finally:
        if not a.keep:
            ccc("bridge", "stop", env=env)
            ccc("browser", "stop", env=env)
            ccc("mock", "stop", env=env)
    n_ok = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"\n{n_ok}/{len(RESULTS)} checks passed; temp dir {tmp}")
    if not a.keep and n_ok == len(RESULTS):
        shutil.rmtree(tmp, ignore_errors=True)
    return 0 if n_ok == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
