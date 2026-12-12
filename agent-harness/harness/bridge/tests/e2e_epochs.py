"""Two consecutive contests in ONE run dir (e.g. a morning practice game, then the real contest):
both must get level.detected / level.files / level.passed. Mock contest A (default slug), then mock
contest B (other slug + seed), each entered with `contest arm`, level 1 passed in both.

  .venv/bin/python -m harness.bridge.tests.e2e_epochs [--cdp 9328] [--ports 8720] [--keep]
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
import tomllib
import zipfile
from pathlib import Path

from .e2e_mock import ROOT, RESULTS, ccc, check, events, solve, wait_event


LOOSE_FILE = r'''
import asyncio, sys
from harness.bridge import conn
async def main(name, text):  # a loose level file reaching the daemon as a browser download from the game frame
    async with conn.connect() as b:
        _, game = await conn.pick(b)
        await game.evaluate("""([t, n]) => { const a = document.createElement('a'); a.download = n;
            a.href = URL.createObjectURL(new Blob([t], {type: 'text/plain'}));
            document.body.appendChild(a); a.click(); a.remove(); }""", [text, name])
        print("ok")
asyncio.run(main(sys.argv[1], open(sys.argv[2]).read()))
'''


def loose_file(env, work: Path, name: str, text: str) -> str:
    src = work / f"loose-{name}"
    src.write_text(text)
    r = subprocess.run([sys.executable, "-c", LOOSE_FILE, name, str(src)], cwd=ROOT, env=env, capture_output=True,
                       text=True, timeout=60)
    return (r.stdout.strip() or r.stderr.strip()[-200:])


def newest_zip(levels: Path, n: int) -> Path:
    return max((levels / f"l{n}" / "raw").glob(f"level-{n}*.zip"), key=lambda p: p.stat().st_mtime)


def play_level1(env, levels: Path, work: Path, tag: str, n0: int) -> None:
    e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "level.detected" and e["level"] == 1, 60)
    check(f"{tag}: level.detected 1", e is not None, (e or {}).get("source", ""))
    e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "level.files" and e["level"] == 1
                   and any(f.endswith(".zip") for f in e["files"]), 90)
    check(f"{tag}: level.files 1 with the ZIP", e is not None, str((e or {}).get("files")))
    d = work / tag
    d.mkdir()
    with zipfile.ZipFile(newest_zip(levels, 1)) as z:
        z.extractall(d)
    out = work / f"{tag}-out"
    out.mkdir()
    for i in ("1-a", "2-b", "3-c"):
        (out / f"out_level-1_{i}.txt").write_text(solve(1, d / f"in_level-1_{i}.txt", env))
    r = ccc("web", "submit", 1, *[out / f"out_level-1_{i}.txt" for i in ("1-a", "2-b", "3-c")], env=env)
    check(f"{tag}: 3/3 correct", r.returncode == 0 and "3/3 correct" in r.stdout, r.stdout.strip().splitlines()[-1] if r.stdout else "")
    e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "level.passed" and e["level"] == 1, 20)
    check(f"{tag}: level.passed 1 by the bridge", e is not None and not str(e.get("reason", "")).startswith("manual"),
          (e or {}).get("reason", ""))
    e = wait_event(env, lambda e: e["seq"] > n0 and e["type"] == "level.detected" and e["level"] == 2, 20)
    check(f"{tag}: level.detected 2", e is not None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", type=int, default=9328)
    ap.add_argument("--ports", type=int, default=8720)
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    assert 9300 <= a.cdp <= 9399 and a.cdp != 9301 and not 8700 <= a.ports <= 8702
    pp, gp, fp = a.ports, a.ports + 1, a.ports + 2
    tmp = Path(tempfile.mkdtemp(prefix="ccc-bridge-epochs-"))
    run, levels, work = tmp / "run", tmp / "levels", tmp / "work"
    run.mkdir()
    work.mkdir()
    (run / "login.json").write_text(json.dumps({"username": "test", "password": "test-pass-123"}))
    (run / "login.json").chmod(0o600)
    env = dict(os.environ, CCC_RUN_DIR=str(run), CCC_LEVELS_DIR=str(levels), CCC_CDP_PORT=str(a.cdp),
               CCC_BRIDGE_GAME_HOSTS=f"localhost:{gp},127.0.0.1:{fp}", CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{pp}",
               CCC_BRIDGE_AUTO_INTAKE="0", CCC_BRIDGE_NOTIFY="0")
    slug_a = tomllib.loads((ROOT / "contest.toml").read_text())["contest"]["slug"]
    slug_b = "practice-b-epoch-test"
    ports = ["--portal-port", pp, "--game-port", gp, "--files-port", fp]
    print(f"temp dir {tmp}")
    try:
        r = ccc("mock", "serve", "--daemon", *ports, env=env)
        check("contest A: mock serve", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        ccc("browser", "start", "--headless", "--profile", tmp / "profile", "--url",
            f"http://127.0.0.1:{pp}/contests/{slug_a}/game", env=env)
        n0 = len(events(env))  # the daemon may see level 1 before arm runs: count from here
        r = ccc("bridge", "run", env=env)
        check("bridge run", "attached" in r.stdout)
        r = ccc("contest", "arm", "--now", env=env, timeout=300)
        check("contest A: arm", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else r.stderr[-200:])
        play_level1(env, levels, work, "contest A", n0)

        # contest B in the same run dir: other slug + content, same game id
        n0 = len(events(env))
        ccc("mock", "stop", env=env)
        r = ccc("mock", "serve", "--daemon", "--slug", slug_b, "--seed", "7", *ports, env=env)
        ccc("mock", "reset", env=env)
        check("contest B: mock serve --slug (other contest, same game)", r.returncode == 0, r.stderr[-200:])
        time.sleep(1)
        r = ccc("contest", "arm", "--slug", slug_b, "--now", env=env, timeout=300)
        check("contest B: arm", r.returncode == 0, r.stdout.strip().splitlines()[-1] if r.stdout else r.stderr[-200:])
        play_level1(env, levels, work, "contest B", n0)

        # live T9: the game fetched an input loose while submitting (same bytes as the ZIP member) and the
        # intake re-ran after level.passed. Loose copies trigger nothing; a passed level gets no
        # download / level.files / intake unless forced.
        b0 = json.loads((run / "bridge-state.json").read_text())["epoch"]["since_seq"]  # contest B's own level-2 ZIP
        e = wait_event(env, lambda e: e["seq"] > b0 and e["type"] == "level.files" and e["level"] == 2
                       and any(f.endswith(".zip") for f in e["files"]), 90)
        with zipfile.ZipFile(levels.parent / next(f for f in e["files"] if f.endswith(".zip"))) as z:
            m2 = next(m for m in z.namelist() if Path(m).name.startswith("in_level-2_"))
            text2 = z.read(m2).decode()
        n1 = len(events(env))
        out = loose_file(env, work, Path(m2).name, text2)
        time.sleep(4)
        lf = [x for x in events(env)[n1:] if x["type"] == "level.files"]
        check("loose level-2 input identical to its ZIP member → stored in raw/, no level.files / intake",
              e is not None and (levels / f"l2/raw/{Path(m2).name}").exists() and not lf, f"{out}; {lf[:1]}")
        n1 = len(events(env))
        out = loose_file(env, work, "in_level-2_9-new.txt", "new content\n")
        e = wait_event(env, lambda e: e["seq"] > n1 and e["type"] == "level.files" and e["level"] == 2, 10)
        check("control: a loose level-2 file with new content → level.files 2", e is not None, f"{out}; {(e or {}).get('files')}")
        r = ccc("intake", 1, env=env)  # auto intake is off here: deliver level 1 (level.ready) by hand
        check("contest B: intake 1 → level.ready 1", r.returncode == 0 and wait_event(
            env, lambda e: e["seq"] > n0 and e["type"] == "level.ready" and e["level"] == 1, 30) is not None, r.stdout[-150:])
        n1 = len(events(env))
        out = loose_file(env, work, "in_level-1_9-late.txt", "late file\n")
        time.sleep(4)
        late = [x for x in events(env)[n1:] if x["type"] in ("level.files", "level.ready") and x.get("level") == 1]
        log = (run / "bridge.log").read_text()
        check("late level-1 file after level.passed 1 → stored, no level.files / intake",
              not late and (levels / "l1/raw/in_level-1_9-late.txt").exists() and "level 1 already passed and delivered in this contest" in log,
              f"{out}; {late[:1]}")
        r = ccc("web", "download", 1, env=env)
        late = [x for x in events(env)[n1:] if x["type"] == "level.files" and x.get("level") == 1]
        check("web download of a passed level → refused (exit 0), nothing downloaded",
              r.returncode == 0 and "already passed" in r.stdout and not late, r.stdout.strip()[:120])
        r = ccc("web", "download", 1, "--force", "--no-intake", env=env)
        late = [x for x in events(env)[n1:] if x["type"] == "level.files" and x.get("level") == 1]
        check("web download --force of a passed level → downloads + level.files", r.returncode == 0 and late
              and (levels / "l1/raw/level-1.zip").exists(), r.stdout.strip().splitlines()[-1][:120] if r.stdout else r.stderr[-200:])

        ev = events(env)
        cnt = {t: sum(1 for e in ev if e["type"] == t and e.get("level") == 1) for t in ("level.detected", "level.passed")}
        check("whole log: level.detected 1 ×2, level.passed 1 ×2 (one per contest)", cnt == {"level.detected": 2, "level.passed": 2}, str(cnt))
        check("two contest.running boundaries", sum(1 for e in ev if e["type"] == "contest.running") == 2)
        st = json.loads((run / "bridge-state.json").read_text())
        check("bridge-state epoch is contest B", (st.get("epoch") or {}).get("slug") == slug_b, str(st.get("epoch")))
        log = (run / "bridge.log").read_text()
        check("no tracebacks in bridge.log", "Traceback" not in log, f"{log.count('Traceback')}")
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
