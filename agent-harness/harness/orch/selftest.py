"""`./ccc selftest`: end-to-end rehearsal against the mock platform, in temp dirs, with its own headless browser.

Never touches the human's browser (CDP 9222, ~/.ccc-browser), run/ or levels/: the parent process picks free ports
(CDP in 9350-9399, mock in 8840-8899), creates a temp dir and re-executes itself with CCC_RUN_DIR, CCC_LEVELS_DIR,
CCC_CDP_PORT, CCC_BRIDGE_GAME_HOSTS and CCC_NO_HERDR set, so every ./ccc subprocess is isolated.

Steps (PASS / FAIL / SKIP each):
  offline  imports, prompts, run/verify/pack/dispatch/final on a level built from the mock's L1 export;
           ccckit.paths, staged runs catching '../' and cwd paths, final's smoke run, team panes (fake herdr),
           level flow (run timeout, dispatch after level.passed, platform probes), play loop (fake game),
           solver memory caps (real systemd scopes, tiny caps), memory guard (fake MemAvailable), autopilot,
           answers many
  1 mock serve (scheduled start)   2 headless browser   3 bridge   4 contest arm (or goto)   5 L1 detected, downloaded, intake
  6 reference solver → cand/w2-fast   7 verify + pack   8 web submit --manifest   9 level.passed   10 L2 detected
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from ..config import ROOT

RESULTS: list[tuple[str, str, str]] = []


def _free_port(lo: int, hi: int, span: int = 1) -> int:
    for p in range(lo, hi - span + 2):
        ok = True
        for q in range(p, p + span):
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", q))
                except OSError:
                    ok = False
                    break
        if ok:
            return p
    raise RuntimeError(f"no free port in {lo}-{hi}")


def step(name: str, status: str, detail: str = "") -> bool:
    RESULTS.append((name, status, detail))
    print(f"{status:4s}  {name}" + (f" — {detail}" if detail else ""), flush=True)
    return status == "PASS"


def ccc(*args: str, timeout: float = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([str(ROOT / "ccc"), *args], capture_output=True, text=True, timeout=timeout,
                              env=os.environ.copy(), cwd=ROOT)
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(exc.cmd, 124, exc.stdout or "", f"timeout after {timeout}s")


def tail(cp: subprocess.CompletedProcess, n: int = 6) -> str:
    text = ((cp.stdout or "") + (cp.stderr or "")).strip().splitlines()
    return " | ".join(text[-n:])[:600]


def has_cmd(*words: str) -> bool:
    cp = ccc(*words, "--help", timeout=30)
    return cp.returncode == 0


def wait_event(type_: str, level: int | None = None, timeout: float = 60, after: int = 0) -> dict | None:
    from .. import events
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for ev in events.read(after=after, types=[type_]):
            if level is None or str(ev.get("level")) == str(level):
                return ev
        time.sleep(0.5)
    return None


# ---------------------------------------------------------------- offline pipeline

def offline_pipeline(tmp: Path) -> None:
    from ..config import LEVELS
    from . import common
    try:
        import ccckit.metrics  # noqa: F401
        import lightgbm, numpy, pandas, sklearn  # noqa: F401,E401
        step("imports (ccckit, numpy, pandas, sklearn, lightgbm)", "PASS")
    except Exception as exc:
        step("imports (ccckit, numpy, pandas, sklearn, lightgbm)", "FAIL", repr(exc))
    missing = [str(p.relative_to(ROOT)) for p in
               [ROOT / "CLAUDE.md", ROOT / "prompts" / "task.md", ROOT / "prompts" / "roles" / "orchestrator.md",
                ROOT / "prompts" / "repair" / "repair.md", ROOT / "prompts" / "flip.md", ROOT / "prompts" / "adjudicate.md",
                ROOT / "prompts" / "wrapup.md"]
               + [ROOT / "prompts" / "roles" / f"{w}.md" for w in common.worker_names()]
               + [ROOT / "prompts" / "roles" / "pilot.md", ROOT / "prompts" / "pilot-task.md", ROOT / "prompts" / "pilot-mcp.json"]
               + [ROOT / "prompts" / "jobs" / f"{w}.{m}.md" for w in common.worker_names()
                  for m in ("exact", "threshold", "optimize", "unknown", "fast", "interactive")]
               if not p.exists()]
    step("prompt files present", "FAIL" if missing else "PASS", ", ".join(missing[:6]))

    # Level 9 (out of the way of the online run) from the mock's level-1 export
    n = 9
    L = LEVELS / f"l{n}"
    src = tmp / "export-l1"
    cp = ccc("mock", "export", "1", str(src), timeout=60)
    sol = ROOT / "mock" / "solutions" / "l1.py"
    files = sorted(src.glob("*")) if cp.returncode == 0 else []
    if not files or not sol.exists():
        fx = ROOT / "fixtures" / "birds-l1"
        if fx.is_dir() and (fx / "solve_l1.py").exists():
            src, sol, files = fx, fx / "solve_l1.py", sorted(fx.glob("*_level-*"))
    if not files:
        step("offline level (mock export / fixtures)", "SKIP", "no `mock export` and no fixtures/birds-l1")
        return
    for sub in ("in", "expected", "cand/w2-fast", "cand/w3-model"):
        (L / sub).mkdir(parents=True, exist_ok=True)
    ex, ins, upload = [], [], {}
    for f in files:
        name = f.name.replace("level-1_", f"level-{n}_") if "level-1_" in f.name else f.name
        if f.name.startswith("in_"):
            shutil.copyfile(f, L / "in" / name)
            if "example" in name:
                continue
            ins.append(f"in/{name}")
            fid = name.split("_", 2)[-1].rsplit(".", 1)[0]
            upload[f"in/{name}"] = {"name": "out_" + name[3:], "file_id": fid}
        elif f.name.startswith("out_"):
            shutil.copyfile(f, L / "expected" / name)
    for e in sorted((L / "expected").glob("*example*")):
        ex.append([f"in/in_{e.name[4:]}", f"expected/{e.name}"])
    common.write_json(L / "level.json", {"level": n, "mode": "EXACT", "examples": ex, "inputs": ins,
                                         "upload": upload, "detected_at": common.now_iso()})
    shutil.copyfile(sol, L / "cand" / "w2-fast" / "solve.py")
    shutil.copyfile(sol, L / "cand" / "w3-model" / "solve.py")
    (L / "brief.md").write_text("mode: EXACT\nfast: no\nmetric: none\n## Task\nselftest level\n")
    cp = ccc("run", str(n), "w2-fast", "--example")
    step("offline: run --example", "PASS" if cp.returncode == 0 else "FAIL", tail(cp, 3))
    cp = ccc("verify", str(n))
    ok = cp.returncode == 0 and "SUBMIT-READY" in cp.stdout
    step("offline: verify (2 agreeing candidates → SUBMIT-READY)", "PASS" if ok else "FAIL", tail(cp, 2))
    cp = ccc("pack", str(n), "w2-fast")
    man = common.read_json(L / "submit" / "MANIFEST.json", {}) or {}
    ok = cp.returncode == 0 and man.get("gate_pass") and len(man.get("files", [])) == len(ins)
    step("offline: pack → MANIFEST.json", "PASS" if ok else "FAIL", f"{len(man.get('files', []))} files" if ok else tail(cp))
    cp = ccc("dispatch", str(n), "--no-send")
    tasks = sorted(p.name for p in (L / "tasks").glob("*.md"))
    ok = cp.returncode == 0 and len(tasks) >= 4
    step("offline: dispatch --no-send renders tasks", "PASS" if ok else "FAIL", ", ".join(tasks) if ok else tail(cp))
    cp = ccc("dispatch", str(n), "--repair", "Ordering does not match (1/5 positions correct).", "--no-send")
    ok = cp.returncode == 0 and any(p.name.endswith(".repair1.md") for p in (L / "tasks").glob("*.md"))
    step("offline: dispatch --repair renders repair tasks", "PASS" if ok else "FAIL", tail(cp, 2))
    cp = ccc("mark", str(n), "w2-fast", "candidate", "selftest")
    cp2 = ccc("status", str(n))
    ok = cp.returncode == 0 and cp2.returncode == 0 and "selftest" in cp2.stdout
    step("offline: mark + status", "PASS" if ok else "FAIL", tail(cp2, 2) if not ok else "")
    cp = ccc("dispatch-pilot", "deliver level files", "--level", str(n), "--cap", "download", "--no-send")
    ok = cp.returncode == 0 and (L / "tasks" / "pilot.1.md").exists()
    step("offline: dispatch-pilot renders the pilot task", "PASS" if ok else "FAIL", tail(cp, 2) if not ok else "")
    cp = ccc("doctor", timeout=60)
    ok = "component" in cp.stdout and "doctor:" in cp.stdout
    step("offline: doctor runs", "PASS" if ok else "FAIL", tail(cp, 2))
    cp = ccc("supervise", "--once", "--no-browser", "--no-workers", timeout=60)
    step("offline: supervise --once", "PASS" if cp.returncode == 0 else "FAIL", tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_TEAM_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_team"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=120)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: team panes (fake herdr: relaunch in the same pane, down closes the tab + orphans)",
         "PASS" if cp.returncode == 0 and "team panes: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    portable_paths(tmp, n, L, sol)
    cp = ccc("final", str(n), "--no-commit")
    lvj = common.read_json(L / "level.json", {}) or {}
    ok = (cp.returncode == 0 and (L / "final" / "solve.py").exists() and lvj.get("accepted_cand") == "w2-fast"
          and "smoke: ok" in cp.stdout and (lvj.get("final_smoke") or {}).get("ok") is True
          and not (L / "final" / "ref.py").exists())
    step("offline: final --no-commit (smoke ok, clean final/)", "PASS" if ok else "FAIL", tail(cp, 4) if not ok else "")
    heads = [ln for ln in common.state_file().read_text().splitlines() if ln.startswith(f"## L{n} — accepted")]
    ok = len(heads) == 1 and "w2-fast" in heads[0] and "entry kept, heading updated" in cp.stdout
    step("offline: final re-run keeps one STATE.md entry per level (heading updated)", "PASS" if ok else "FAIL",
         f"{len(heads)} L{n} headings" if not ok else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_FLOW_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_flow"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=180)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: level flow (run timeout scaling + override, dispatch ignores a passed level, platform probes)",
         "PASS" if cp.returncode == 0 and "level flow: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_PLAY_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_play"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=180)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: play loop (fake game: policy contract, 429 + cooldowns, lock, answer → CAND.play, INTERACTIVE final)",
         "PASS" if cp.returncode == 0 and "play: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_MEM_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_mem"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=180)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: solver memory caps (systemd scopes: 600 MB solver at 256M → killed: memory cap)",
         ("SKIP" if "SKIP" in cp.stdout else "PASS") if cp.returncode == 0 and "mem caps: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k not in ("CCC_TEST_MG_TMP", "CCC_MEMGUARD_ONLY", "CCC_MEMGUARD_AVAILABLE")}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_memguard"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=180)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: memory guard (fake MemAvailable, own test scopes only: largest solver killed, agents never)",
         ("SKIP" if "SKIP" in cp.stdout else "PASS") if cp.returncode == 0 and "memguard: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_AP_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_autopilot"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=180)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: autopilot (pre-dispatch + brief-ready updates; SUBMIT-READY → pack + submit; guards; no resubmit after WRONG)",
         "PASS" if cp.returncode == 0 and "autopilot: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k not in ("CCC_TEST_FINAL_TMP", "CCC_PAR_WORKERS")}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_final"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=300)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: final level (pool → pack best, upload queue tick, board, news, LIMIT slot, CPU share, final jobs)",
         "PASS" if cp.returncode == 0 and "final: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    env = {k: v for k, v in os.environ.items() if k != "CCC_TEST_ANS_TMP"}
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_answers"], cwd=ROOT, env=env, capture_output=True,
                        text=True, timeout=300)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: answers many (check.py validates the example, cases, pack best; any valid → SUBMIT-READY)",
         "PASS" if cp.returncode == 0 and "answers: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_launch"], cwd=ROOT, capture_output=True,
                        text=True, timeout=120)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: launch (live contest never archived; practice leftovers / yesterday's orch.json are)",
         "PASS" if cp.returncode == 0 and "launch: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    cp = subprocess.run([sys.executable, "-m", "harness.orch.tests.test_prompt_cmds"], cwd=ROOT, capture_output=True,
                        text=True, timeout=300)
    fails = [ln[6:] for ln in cp.stdout.splitlines() if ln.startswith("FAIL  ")]
    step("offline: prompt lint (every ./ccc command + flag in CLAUDE.md, prompts/ exists)",
         "PASS" if cp.returncode == 0 and "prompt cmds: all PASS" in cp.stdout else "FAIL",
         "; ".join(fails)[:300] or tail(cp, 3) if cp.returncode else "")
    shutil.rmtree(L, ignore_errors=True)
    shutil.rmtree(LEVELS / "l8", ignore_errors=True)


# solve.py wrappers around the reference solver (ref.py next to them); each reads one extra file a different way
_PORTABLE = '''import runpy, sys
from pathlib import Path
from ccckit.paths import level_file
assert level_file(8, "in/extra.txt").read_text() == "ok\\n"          # an earlier level's data
assert (Path(__file__).parent / "asset.txt").read_text() == "asset\\n"  # own file
runpy.run_path(str(Path(__file__).parent / "ref.py"), run_name="__main__")
'''
_CWD = '''import runpy
from pathlib import Path
assert open("asset.txt").read() == "asset\\n"  # cwd-relative: worked when cwd was the cand dir
runpy.run_path(str(Path(__file__).parent / "ref.py"), run_name="__main__")
'''
_UPDIR = '''import json, runpy
from pathlib import Path
json.loads((Path(__file__).resolve().parents[2] / "level.json").read_text())  # levels/lN/ from cand/X/ only
runpy.run_path(str(Path(__file__).parent / "ref.py"), run_name="__main__")
'''


def portable_paths(tmp: Path, n: int, L: Path, sol: Path) -> None:
    from ..config import LEVELS
    (LEVELS / "l8" / "in").mkdir(parents=True, exist_ok=True)
    (LEVELS / "l8" / "in" / "extra.txt").write_text("ok\n")
    code = ("import os, sys; from pathlib import Path; from ccckit import paths as P, io\n"
            "assert P.repo_root() == Path(sys.argv[1]), P.repo_root()\n"
            "assert P.level_dir(8) == P.level_dir('l8') == Path(os.environ['CCC_LEVELS_DIR']) / 'l8'\n"
            "assert P.level_file(8, 'in/extra.txt').read_text() == 'ok\\n' and io.level_file is P.level_file\n"
            "assert P.level_dir() == P.level_dir(8), 'CCC_LEVEL'\n"
            "for bad, exc in (('../l9/level.json', ValueError), ('in/missing.txt', FileNotFoundError)):\n"
            "    try: P.level_file(8, bad)\n"
            "    except exc: pass\n"
            "    else: raise SystemExit('no ' + exc.__name__ + ' for ' + bad)\n"
            "print('paths ok')\n")
    env = {**os.environ, "PYTHONPATH": str(ROOT), "CCC_LEVEL": "8"}
    cp = subprocess.run([sys.executable, "-c", code, str(ROOT)], cwd=tmp, env=env, capture_output=True, text=True,
                        timeout=60)
    step("offline: ccckit.paths from a foreign cwd (repo_root, CCC_LEVELS_DIR, level_file)",
         "PASS" if cp.returncode == 0 and "paths ok" in cp.stdout else "FAIL", tail(cp, 3))

    for cand, text in (("w4-detective", _PORTABLE), ("w2-fast.cwd", _CWD), ("w3-model.updir", _UPDIR)):
        d = L / "cand" / cand
        d.mkdir(parents=True, exist_ok=True)
        (d / "solve.py").write_text(text)
        shutil.copyfile(sol, d / "ref.py")
        (d / "asset.txt").write_text("asset\n")
    cp = ccc("gate", str(n), "w4-detective")
    ok = cp.returncode == 0 and "! path" not in cp.stdout
    step("offline: gate runs a portable candidate (ccckit.paths + own file) from a temp copy",
         "PASS" if ok else "FAIL", tail(cp, 4) if not ok else "")
    cp = ccc("run", str(n), "w2-fast.cwd", "--example")
    ok = cp.returncode != 0 and "hint: candidates run from a temp copy" in cp.stdout
    step("offline: run catches a cwd-relative path (with the fix hint)", "PASS" if ok else "FAIL",
         "" if ok else tail(cp, 4))
    cp = ccc("gate", str(n), "w3-model.updir")
    ok = cp.returncode != 0 and "! path: solve.py:3" in cp.stdout
    step("offline: gate catches a __file__.parents[2] path and flags the line", "PASS" if ok else "FAIL",
         "" if ok else tail(cp, 4))
    cp = ccc("final", str(n), "w3-model.updir", "--no-commit")
    lvj = common_read(L / "level.json")
    sm = lvj.get("final_smoke") or {}
    ok = cp.returncode == 3 and "FINAL SMOKE FAILED" in cp.stdout and sm.get("ok") is False
    step("offline: final smoke-runs final/solve.py from final/ and fails loudly", "PASS" if ok else "FAIL",
         (sm.get("problems") or [""])[0][:120] if ok else tail(cp, 5))
    for cand in ("w4-detective", "w2-fast.cwd", "w3-model.updir"):
        shutil.rmtree(L / "cand" / cand, ignore_errors=True)
        shutil.rmtree(L / "out" / cand, ignore_errors=True)


def common_read(p: Path) -> dict:
    from . import common
    return common.read_json(p, {}) or {}


# ---------------------------------------------------------------- online (mock + browser + bridge)

def online(tmp: Path, levels: int) -> None:
    from .. import events
    from ..config import LEVELS
    from . import common
    if not has_cmd("mock", "serve"):
        step("1 mock serve", "SKIP", "mock CLI not available yet")
        return
    portal_port = int(os.environ["CCC_SELFTEST_MOCK_PORT"])
    portal = f"http://127.0.0.1:{portal_port}/"
    arm = has_cmd("contest", "arm")
    start_in = 25 if arm else 0
    from datetime import datetime, timedelta, timezone
    start_at = (datetime.now(timezone.utc) + timedelta(seconds=start_in)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cp = ccc("mock", "serve", "--daemon", "--portal-port", str(portal_port), "--game-port", str(portal_port + 1),
             "--files-port", str(portal_port + 2), "--cooldown", "1", *(["--start-at", start_at] if arm else []),
             timeout=60)
    # mock accepts any credentials; temp run dir only (the real run/login.json is never touched)
    from ..config import RUN
    lj = RUN / "login.json"
    lj.write_text(json.dumps({"username": "selftest", "password": "selftest"}))
    lj.chmod(0o600)
    try:
        urllib.request.urlopen(portal + "api/contests/scores", timeout=3)
        up = True
    except Exception:
        up = False
    if not step("1 mock serve", "PASS" if up else "FAIL", f"{portal}" if up else tail(cp)):
        return
    if not has_cmd("browser", "start") or not has_cmd("bridge", "run"):
        step("2 headless browser", "SKIP", "bridge CLI not available yet")
        return
    port = os.environ["CCC_CDP_PORT"]
    cp = ccc("browser", "start", "--headless", "--profile", str(tmp / "profile"), "--url", portal, "--port", port,
             timeout=60)
    time.sleep(1)
    st = ccc("browser", "status", "--port", port, timeout=30)
    if not step("2 headless browser", "PASS" if st.returncode == 0 else "FAIL", f"CDP {port}" if st.returncode == 0 else tail(cp) + " " + tail(st)):
        return
    cp = ccc("bridge", "run", "--port", port, timeout=60)
    ev = wait_event("bridge.attached", timeout=30)
    if not step("3 bridge run (attached)", "PASS" if ev else "FAIL", tail(cp, 3) if not ev else ""):
        return
    cp = ccc("statusd", timeout=60)
    cp2 = ccc("autopilot", timeout=60)
    step("3b statusd + autopilot services (temp run dir)", "PASS" if cp.returncode == 0 and cp2.returncode == 0 else "FAIL",
         tail(cp, 1) + " | " + tail(cp2, 1))
    armp = None
    if arm:  # the real T0 path: wait for the scheduled start, open the game, level 1 + intake
        log = open(tmp / "arm.log", "w")
        armp = subprocess.Popen([str(ROOT / "ccc"), "contest", "arm", "--at", start_at, "--port", port, "--timeout-min", "3"],
                                stdout=log, stderr=subprocess.STDOUT, env=os.environ.copy(), cwd=ROOT)
        ev = wait_event("level.detected", 1, timeout=start_in + 90)
        step(f"4 contest arm (scheduled start in {start_in}s)", "PASS" if ev else "FAIL",
             "" if ev else (tmp / "arm.log").read_text()[-400:].replace("\n", " | "))
        if not ev:
            armp.kill()
            return
    else:
        cp = ccc("web", "goto", portal, "--port", port, timeout=60)
        step("4 goto mock portal", "PASS" if cp.returncode == 0 else "FAIL", tail(cp, 3))

    for n in range(1, levels + 1):
        det = wait_event("level.detected", n, timeout=60)
        files = wait_event("level.files", n, timeout=30) if det else None
        fallback = ""
        if det and not files:  # same fallback the orchestrator card uses
            cp = ccc("web", "download", str(n), "--port", os.environ["CCC_CDP_PORT"], timeout=120)
            files = wait_event("level.files", n, timeout=30)
            fallback = " (auto-download missed; `web download` fallback " + ("worked)" if files else "failed: " + tail(cp, 2) + ")")
        ready = wait_event("level.ready", n, timeout=120) if files else None
        if files and not ready:
            cp = ccc("intake", str(n), timeout=120)
            ready = wait_event("level.ready", n, timeout=10)
        ok = step(f"5 L{n} detected → files → intake ready", "PASS" if ready else "FAIL",
                  f"detected={bool(det)} files={bool(files)} ready={bool(ready)}{fallback}")
        if not ok:
            return
        pre = wait_event("autopilot.predispatched", n, timeout=20)
        lat = _secs(ready, pre)
        TIMINGS.append((n, "level.ready → pre-dispatched", lat))
        step(f"5b L{n} autopilot pre-dispatch", "PASS" if pre and pre.get("rc") == 0 and lat is not None and lat < 10 else "FAIL",
             f"{lat:.1f} s after level.ready (mode guess {pre.get('mode')})" if pre and lat is not None else "no autopilot.predispatched")
        sol = ROOT / "mock" / "solutions" / f"l{n}.py"
        L = LEVELS / f"l{n}"
        if not sol.exists():
            step(f"6 L{n} reference solver", "SKIP", f"no {sol.relative_to(ROOT)}")
            return
        if n == 1:  # rehearse the repair loop once: a wrong upload, its verdict, the repair task with it verbatim
            wrong = L / "cand" / "w3-model"
            wrong.mkdir(parents=True, exist_ok=True)
            (wrong / "solve.py").write_text(
                "import subprocess, sys\n"
                f"out = subprocess.run([sys.executable, {str(sol)!r}, sys.argv[1]], capture_output=True, text=True).stdout\n"
                "toks = out.split()\nprint(' '.join(reversed(toks)))\n")
            ccc("run", str(n), "w3-model", timeout=120)
            ccc("pack", str(n), "w3-model", "--force", timeout=120)
            cp = ccc("web", "submit", str(n), "--manifest", "--force", "--port", port, timeout=180)
            bad = [e for e in events.read(types=["submit.result"]) if str(e.get("level")) == "1" and e.get("correct") is False]
            cp2 = ccc("dispatch", str(n), "--repair", (bad[0].get("message") if bad else "wrong"), "--no-send")
            rep = sorted((L / "tasks").glob("*.repair1.md"))
            msg = str(bad[0].get("message")) if bad else ""
            ok = bool(bad) and rep and msg and msg in rep[0].read_text()
            step("7a L1 wrong upload → WRONG verdict → repair task quotes it verbatim", "PASS" if ok else "FAIL",
                 (f"{len(bad)} wrong verdict(s): {msg[:70]!r}" if ok else tail(cp, 2) + " | " + tail(cp2, 2)))
            shutil.rmtree(wrong, ignore_errors=True)
            shutil.rmtree(L / "out" / "w3-model", ignore_errors=True)
            (L / "verify" / "gate-w3-model.json").unlink(missing_ok=True)
            time.sleep(1.5)  # mock cooldown
        (L / "cand" / "w2-fast").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sol, L / "cand" / "w2-fast" / "solve.py")
        lv = common.load_level(n)
        mode = common.level_mode(lv)
        step(f"6 L{n} reference solver → cand/w2-fast", "PASS", f"mode {mode}, {len(lv.get('inputs') or [])} inputs")
        if mode == "UNKNOWN":
            common.update_level(n, mode="EXACT")
        if n == 1:  # the autopilot path: a worker marks its candidate, nothing else (no orchestrator in the loop)
            seq_c = events.last_seq()
            ccc("run", str(n), "w2-fast", timeout=120)
            ccc("mark", str(n), "w2-fast", "candidate", "reference solver")
            sub = wait_event("autopilot.submitted", n, timeout=180, after=seq_c)
            cand_ev = next((e for e in events.read(after=seq_c, types=["worker.status"])
                            if e.get("level") == n and e.get("state") == "candidate"), None)
            verd = [e for e in events.read(after=seq_c, types=["submit.result"]) if e.get("level") == n]
            lat, lat_v = _secs(cand_ev, sub), _secs(cand_ev, verd[-1] if verd else None)
            TIMINGS.append((n, "candidate → submitted (autopilot)", lat))
            TIMINGS.append((n, "candidate → last verdict (autopilot)", lat_v))
            ok = bool(sub) and sub.get("rc") == 0 and verd and all(e.get("correct") for e in verd)
            step(f"7-8 L{n} autopilot: candidate → verify → pack → submit", "PASS" if ok else "FAIL",
                 f"submitted {lat:.1f} s after the candidate status, last verdict at {lat_v:.1f} s; "
                 f"{sum(1 for e in verd if e.get('correct'))}/{len(verd)} correct" if ok and lat and lat_v else
                 str(sub or [e.get('reason') for e in events.read(after=seq_c, types=['autopilot.skipped', 'autopilot.verdict'])])[:300])
            passed = wait_event("level.passed", n, timeout=60)
            if not step(f"9 L{n} level.passed", "PASS" if passed else "FAIL"):
                return
            nxt = wait_event("level.detected", n + 1, timeout=60)
            step(f"10 L{n + 1} detected", "PASS" if nxt else "FAIL")
            if not nxt:
                return
            continue
        cp = ccc("verify", str(n), timeout=300)
        ready_v = "SUBMIT-READY" in cp.stdout
        cp2 = ccc("pack", str(n), "w2-fast", *([] if ready_v else ["--force"]), timeout=120)
        man = common.read_json(L / "submit" / "MANIFEST.json", {}) or {}
        ok = man.get("gate_pass") and man.get("files")
        step(f"7 L{n} verify + pack", "PASS" if ok and ready_v else ("PASS" if ok else "FAIL"),
             ("SUBMIT-READY" if ready_v else "gate failed, packed with --force: " + tail(cp, 2)) if ok else tail(cp2))
        if not ok:
            return
        seq0 = events.last_seq()
        cp = ccc("web", "submit", str(n), "--manifest", "--port", port, timeout=180)
        res = [e for e in events.read(after=0, types=["submit.result"]) if str(e.get("level")) == str(n)]
        good = [e for e in res if e.get("correct")]
        if armp is not None and armp.poll() is None and n == 1:
            try:
                armp.wait(timeout=60)
            except subprocess.TimeoutExpired:
                armp.kill()
        step(f"8 L{n} web submit --manifest", "PASS" if cp.returncode == 0 and good else "FAIL",
             f"{len(good)}/{len(res)} correct verdicts" + ("" if cp.returncode == 0 else " | " + tail(cp, 3)))
        passed = wait_event("level.passed", n, timeout=60)
        if not step(f"9 L{n} level.passed", "PASS" if passed else "FAIL",
                    "" if passed else "; ".join(str(e.get("message"))[:60] for e in res if not e.get("correct"))[:300]):
            return
        gi = wait_event("game.info", timeout=1)
        if gi and gi.get("count") and n >= int(gi["count"]):
            step(f"10 L{n} was the last level (game-info count {gi['count']})", "PASS")
            return
        nxt = wait_event("level.detected", n + 1, timeout=60)
        step(f"10 L{n + 1} detected", "PASS" if nxt else "FAIL")
        if not nxt:
            return
        _ = seq0


TIMINGS: list[tuple[int, str, float | None]] = []


def _secs(a: dict | None, b: dict | None) -> float | None:
    from .common import parse_ts
    ta, tb = parse_ts((a or {}).get("ts")), parse_ts((b or {}).get("ts"))
    return round(tb.timestamp() - ta.timestamp(), 2) if ta and tb else None


def cleanup() -> None:
    port = os.environ.get("CCC_CDP_PORT", "")
    for args in (["autopilot", "--stop"], ["statusd", "--stop"]):
        if has_cmd(*args[:1]):
            ccc(*args, timeout=60)
    for args in (["bridge", "stop"], ["browser", "stop", "--port", port], ["mock", "stop"]):
        if has_cmd(*args[:2]):
            ccc(*args, timeout=60)


# ---------------------------------------------------------------- entry

def child(a) -> int:
    tmp = Path(os.environ["CCC_SELFTEST_TMP"])
    try:
        offline_pipeline(tmp)
        if not a.offline:
            online(tmp, a.levels)
    finally:
        if not a.offline:
            cleanup()
    fails = [r for r in RESULTS if r[1] == "FAIL"]
    skips = [r for r in RESULTS if r[1] == "SKIP"]
    if TIMINGS:
        print("\ntimings: " + "; ".join(f"L{n} {what} {v:.1f} s" if v is not None else f"L{n} {what} -"
                                       for n, what, v in TIMINGS))
    print(f"\nselftest: {len(RESULTS) - len(fails) - len(skips)} PASS, {len(fails)} FAIL, {len(skips)} SKIP")
    return 1 if fails else 0


def main(a) -> int:
    if a.child:
        return child(a)
    tmp = Path(tempfile.mkdtemp(prefix="ccc-selftest-"))
    env = os.environ.copy()
    cdp = _free_port(9350, 9399)
    mockp = _free_port(8840, 8899, span=3)
    env.update(CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"), CCC_STATE_FILE=str(tmp / "STATE.md"),
               CCC_CDP_PORT=str(cdp), CCC_NO_HERDR="1", CCC_SELFTEST_TMP=str(tmp),
               CCC_SELFTEST_MOCK_PORT=str(mockp), CCC_BRIDGE_GAME_HOSTS=f"localhost:{mockp + 1}",
               CCC_BRIDGE_PORTAL_HOSTS=f"127.0.0.1:{mockp}")
    print(f"selftest in {tmp} (CDP {cdp}, mock {mockp}-{mockp + 2}; your browser, run/ and levels/ are untouched)", flush=True)
    args = [sys.executable, "-m", "harness.cli", "selftest", "--child", "--levels", str(a.levels)]
    if a.offline:
        args.append("--offline")
    rc = subprocess.call(args, env=env, cwd=ROOT)
    if a.keep:
        print(f"kept {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
    return rc
