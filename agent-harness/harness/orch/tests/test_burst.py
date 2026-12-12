"""./ccc burst with a fake headless claude (harness/orch/tests/fake_explorer.sh): 6 explorers, argv, tasks,
status/autopilot authors, stop/relaunch, stop on level.passed, usage limits, the last-levels fallback, the top-up to [burst] explorers_last_levels.

    .venv/bin/python -m harness.orch.tests.test_burst        (~5 min; temp CCC_LEVELS_DIR / CCC_RUN_DIR)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
T = Path(tempfile.mkdtemp(prefix="ccc-burst-"))
os.environ.update(CCC_LEVELS_DIR=str(T / "levels"), CCC_RUN_DIR=str(T / "run"),
                  CCC_BURST_LAUNCHER=f"{ROOT}/harness/orch/tests/fake_explorer.sh", CCC_FAKE_SLEEP="600")
sys.path.insert(0, str(ROOT))
from harness import events  # noqa: E402
from harness.orch import autopilot, burst, team  # noqa: E402

FAILS = []


def check(ok, what):
    print(f"  {'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        FAILS.append(what)


def ccc(*a, timeout=120):
    r = subprocess.run([str(ROOT / "ccc"), *a], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def wait(pred, secs=60):
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.5)
    return False


def evs(t, n=None):
    return [e for e in events.read(types=[t]) if n is None or e.get("level") == n]


def make_level(n):
    L = T / "levels" / f"l{n}"
    for d in ("in", "expected", "statement"):
        (L / d).mkdir(parents=True, exist_ok=True)
    (L / "in" / f"level{n}_example.in").write_text("1 2 3\n")
    (L / "expected" / f"level{n}_example.out").write_text("6\n")
    (L / "in" / f"level{n}_1.in").write_text("10 20\n")
    (L / "statement" / "statement.txt").write_text("Print the sum of the numbers.\n")
    (L / "level.json").write_text(json.dumps({"level": n, "mode": "EXACT"}))
    (L / "brief.md").write_text("mode: EXACT\n## Approach matrix\nw2: sum\n")


def main():
    for n in (1, 2, 3, 4, 5):
        make_level(n)
    cap = T / "run" / "capture"
    cap.mkdir(parents=True)
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"count": 5, "levels": [{} for _ in range(5)]}}))

    print("A. 6 explorers on L5 (fake claude)")
    rc, out = ccc("burst", "5", "--default", "--count", "6", "--minutes", "3")
    check(rc == 0 and out.count(" on claude") == 6, f"burst started 6 ({out.strip().splitlines()[-1][:80]})")
    L = T / "levels" / "l5"
    check(wait(lambda: len(evs("burst.started", 5)) == 6, 30), "6 burst.started events")
    check(wait(lambda: all((L / "status" / f"x{k}.json").exists() and
                           json.loads((L / "status" / f"x{k}.json").read_text())["state"] == "candidate"
                           for k in range(1, 7)), 90), "x1..x6 marked candidate (ran ./ccc run/gate/mark)")
    argv = (L / "burst" / "x1.argv").read_text().strip().split("\n")
    check(f"--disallowedTools={team.AGENT_DENY}" in argv and "--strict-mcp-config" in argv and argv[-1].startswith("Read ")
          and argv[-1].endswith("tasks/x1.md and do it."),
          "deny list (team.AGENT_DENY) is one '=' token, --strict-mcp-config, prompt is the last arg")
    C = burst.conf()
    check(["-p", "--model", C["model"], "--effort", C["effort"]] == argv[0:5] and "prompts/roles/explorer.md" in argv,
          f"claude -p --model {C['model']} --effort {C['effort']} --append-system-prompt-file prompts/roles/explorer.md")
    effs = [(L / "burst" / f"x{k}.argv").read_text().split("\n")[4] for k in range(1, 7)]
    deep = C["deep_explorers"]
    check(effs == [C["effort"]] * (6 - deep) + [C["deep_effort"]] * deep,
          f"efforts {effs}: the last {deep} are the deep explorers")
    check(f"effort {C['deep_effort']}" in (L / "tasks" / "x6.md").read_text()
          and f"effort {C['effort']}" in (L / "tasks" / "x1.md").read_text(), "tasks show each explorer's effort")
    head = (L / "burst" / "x1.log").read_text().split("\n")[0]
    from harness.orch import sysd
    check("timeout --kill-after=30 3m" in head and (f"MemoryMax={sysd.limit('worker_mem')}" in head
                                                    or "systemd-run" not in head), "timeout 3m inside a worker_mem scope")
    task = (L / "tasks" / "x3.md").read_text()
    check(f"## Your approach: {burst.matrix(5)[0][2][:25]}" in task and "x1: exact structure" in task and "due" in task
          and "Solution contract" in task and "HARD level" in task, "task: approach, others, due, contract, playbook")
    check(all("cand/x" in b for b in (L / "tasks" / "x6.md").read_text().split("Write only in:")[1:2]),
          "task: write paths are cand/x6*/ + status")
    team.poll_once()
    ws = {e["worker"] for e in evs("worker.status") if e.get("state") == "candidate" and e.get("level") == 5}
    check(ws >= {f"x{k}" for k in range(1, 7)}, "statusd: worker.status candidate for x1..x6")
    check(not any(f"x{k}" in autopilot.NON_SOLVERS for k in range(1, 7)), "autopilot treats x<k> as solvers")
    rc, out = ccc("status", "5")
    check(all(f"x{k} " in out for k in range(1, 7)) and "candidates:" in out and "x6:" in out,
          "./ccc status shows x1..x6 and their candidates")
    rc, out = ccc("burst", "5", "--approaches", "again")
    check(rc != 0 and "already running" in out, "second burst on the same level refused")
    rc, out = ccc("burst", "5", "--status")
    check(rc == 0 and out.count("running") == 6 and "candidate" in out and f"fable/{C['deep_effort']}" in out
          and f"fable/{C['effort']}" in out, "--status: 6 running with model/effort and summaries")
    rc, out = ccc("burst", "5", "--stop", "2")
    check(rc == 0 and "x2: stopped" in out and any(e["k"] == 2 and e["reason"] == "stopped"
                                                   for e in evs("burst.done", 5)), "--stop 2 → burst.done stopped")
    rc, out = ccc("burst", "5", "--relaunch", "2", "--approach", "dynamic programming over the rows")
    check(rc == 0 and wait(lambda: sum(e["k"] == 2 for e in evs("burst.started", 5)) == 2, 30)
          and "dynamic programming" in (L / "tasks" / "x2.md").read_text(), "--relaunch 2 with a new approach")
    st = json.loads((L / "burst" / "state.json").read_text())
    check(st["explorers"]["2"]["history"][-1]["reason"] == "stopped", "relaunch keeps the history")
    events.emit("level.passed", level=5)
    check(wait(lambda: len(evs("burst.done", 5)) == 7, 60), "level.passed → every explorer stopped (7 burst.done)")
    check(sum(e["reason"] == "level.passed" for e in evs("burst.done", 5)) == 6, "reason level.passed × 6")
    done = evs("burst.done", 5)[-1]
    check({"k", "approach", "rc", "minutes"} <= set(done), "burst.done carries k, approach, rc, minutes")
    check(not burst.active(5) and "Exception" not in "".join(
        p.read_text() for p in (L / "burst").glob("*.supervisor.log")), "supervisors exited cleanly")

    print("B. usage limits: an explorer that hits the limit ends with reason usage-limit")
    os.environ["CCC_FAKE_LIMIT"] = "1"
    rc, out = ccc("burst", "1", "--approaches", "solo", "--minutes", "2")
    check(rc == 0 and wait(lambda: any(e["reason"] == "usage-limit" for e in evs("burst.done", 1)), 30),
          "limit at start → burst.done reason usage-limit")
    os.environ.pop("CCC_FAKE_LIMIT")

    print("C. auto-trigger fallback on the last 2 levels (count 5 → L4, L5)")
    os.environ["CCC_BURST_FALLBACK_S"] = "1"
    for n in (1, 4):
        events.emit("level.ready", level=n)
    check(burst.fallback_tick(force=True) is None, "nothing before fallback_after_s")
    time.sleep(1.5)
    r = burst.fallback_tick(force=True)
    NX = burst.conf()["explorers_last_levels"]
    check(r == {"level": 4, "explorers": NX}, f"L4 (last-but-one) → default matrix, {NX} explorers ({r})")
    check(not (T / "levels" / "l1" / "burst" / "state.json").exists() or
          burst.load(1).get("source") != "autopilot-fallback", "L1 (not a last level) → no fallback burst")
    st = json.loads((T / "levels" / "l4" / "burst" / "state.json").read_text())
    check(st["source"] == "autopilot-fallback" and len(st["explorers"]) == NX, "source autopilot-fallback")
    check(burst.fallback_tick(force=True) is None, "no second burst while one exists")
    ccc("burst", "4", "--stop")
    # a scored FINAL level (L5 = count) passes on its first valid upload (mock rehearsal 2026-10-23: 63 s after
    # level.ready): the fallback burst must still come, since the score keeps ranking (improve_after_pass)
    lj5 = T / "levels" / "l5" / "level.json"
    orig5 = lj5.read_text()
    lj5.write_text(json.dumps({"level": 5, "mode": "OPTIMIZE", "optimization": True}))
    (T / "levels" / "l5" / "burst" / "state.json").unlink(missing_ok=True)
    events.emit("level.ready", level=5)
    events.emit("level.passed", level=5)
    time.sleep(1.5)
    r = burst.fallback_tick(force=True)
    check(r is not None and r.get("level") == 5 and burst.load(5).get("source") == "autopilot-fallback",
          f"passed scored FINAL level (L5 = count, improve_after_pass) still gets the fallback burst ({r})")
    ccc("burst", "5", "--stop")
    lj5.write_text(orig5)

    print("C2. explorer matrix follows the level mode (Data/AI track)")
    lj = T / "levels" / "l4" / "level.json"
    orig = lj.read_text()
    for mode, extra, want in (("THRESHOLD", {}, "data"), ("OPTIMIZE", {}, "search"), ("EXACT", {"answers": "many"}, "search"),
                              ("EXACT", {}, "exact"), ("UNKNOWN", {}, "exact")):
        lj.write_text(json.dumps({"level": 4, "mode": mode, **extra}))
        check(burst.matrix_kind(4) == want, f"mode {mode} {extra or ''} → {want} matrix")
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD"}))
    d = " ".join(burst.matrix(4)[0])
    check("LightGBM" in d and "timm" in d and "C++" not in d, "THRESHOLD matrix: LightGBM + pretrained models, no C++ search")
    print("C3. scored FINAL level: explorers keep improving after the pass")
    orig_count = burst.level_count
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD", "optimization": True}))
    burst.level_count = lambda: 4
    final_scored = burst.improve_after_pass(4)
    burst.level_count = lambda: 5
    not_final = burst.improve_after_pass(4)
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD"}))
    burst.level_count = lambda: 4
    final_unscored = burst.improve_after_pass(4)
    burst.level_count = orig_count
    check(final_scored and not not_final and not final_unscored,
          "improve_after_pass: scored + final → yes; scored, not final → no; final, not scored → no")
    lj.write_text(orig)

    print("C4. INTERACTIVE level: policy matrix + policy task (no solve.py / run / gate on missing inputs)")
    lj.write_text(json.dumps({"level": 4, "mode": "INTERACTIVE",
                              "interactive": {"state_path": "/api/x/{N}/state", "action_path": "/api/x/{N}/act"}}))
    check(burst.matrix_kind(4) == "interactive" and burst.MATRICES["interactive"] == [
        "p_greedy", "p_plan", "p_probe", "p_sim", "p_alt", "p_learn"], "mode INTERACTIVE → the interactive matrix (6 policies)")
    tt = burst.write_task(4, 6, burst.matrix(4)[0][1], [(1, "x")], 5).read_text()
    check("your deliverable is a POLICY" in tt and "cand/x6/policy.py" in tt and "/api/x/4/state" in tt
          and "sim <wins>/<runs>" in tt and "./ccc run 4 x6" not in tt and "HARD level: your part" not in tt
          and "{{" not in tt, "interactive task: policy contract + endpoints + sim steps, no run/gate loop, no placeholders left")
    check([a[:12] for a in burst.top_up(["a greedy baseline policy"], 3, 4)] == ["a greedy bas", "planning pol", "information-"],
          "top-up on an interactive level draws from the policy matrix (greedy already covered)")
    lj.write_text(json.dumps({"level": 4, "mode": "EXACT", "interactive": {"state_path": "ui", "action_path": "ui"}}))
    check(burst.matrix_kind(4) == "interactive", "level.json `interactive` endpoints alone → interactive matrix")
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD"}))
    tt = burst.write_task(4, 6, burst.matrix(4)[0][0], [], 5).read_text()
    check("./ccc run 4 x6 --example" in tt and "POLICY, not solve.py" not in tt and "{{" not in tt,
          "file level task: run/gate steps, no policy section")
    (T / "levels" / "l4" / "tasks" / "x6.md").unlink()

    print("C5. [burst] improve_after_pass = all | false, and the run/policy.json override (./ccc policy improve …)")
    orig_conf = burst.conf
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD", "optimization": True}))
    burst.level_count = lambda: 5
    burst.conf = lambda: {**orig_conf(), "improve_after_pass": "all"}
    all_scored = burst.improve_after_pass(4)
    lj.write_text(json.dumps({"level": 4, "mode": "THRESHOLD"}))
    all_unscored = burst.improve_after_pass(4)
    burst.conf = lambda: {**orig_conf(), "improve_after_pass": False}
    lj.write_text(json.dumps({"level": 4, "mode": "OPTIMIZE"}))
    burst.level_count = lambda: 4
    off_final = burst.improve_after_pass(4)
    burst.conf = orig_conf
    check(all_scored and not all_unscored and not off_final,
          "all: scored non-final → yes, unscored → no; false: scored final → no")
    pol = T / "run" / "policy.json"
    pol.write_text(json.dumps({"improve_after_pass": "all"}))
    burst.level_count = lambda: 5
    over_all = burst.improve_mode() == "all" and burst.improve_after_pass(4)
    pol.write_text(json.dumps({"improve_after_pass": "no"}))
    burst.level_count = lambda: 4
    over_no = burst.improve_mode() == "no" and not burst.improve_after_pass(4)
    pol.unlink()
    burst.level_count = orig_count
    check(over_all and over_no and burst.improve_mode() == "final",
          "run/policy.json improve_after_pass overrides contest.toml; default final")
    lj.write_text(orig)
    print(f"D. top-up to [burst] explorers_last_levels = {NX} on the last levels")
    rc, out = ccc("burst", "4", "--approaches", "exact rule: the output is the reversed input|heavy search with a "
                  "numba core and anytime output", "--minutes", "2")
    st = burst.load(4)["explorers"]
    adds = [st[str(k)]["approach"] for k in range(3, NX + 1)]
    check(rc == 0 and len(st) == NX and f"topped up 2 → {NX}" in out and out.count("[default, topped up]") == NX - 2,
          f"L4 with 2 approaches → {NX} explorers, the output says so")
    m = burst.matrix(4)[0]  # L4 is EXACT → the exact matrix (insight, forensics, brute, alt, ml, portfolio)
    check(burst.matrix_kind(4) == "exact" and adds == [m[i] for i in (1, 2, 3, 4)][:NX - 2] and not st["2"]["topped_up"]
          and st[str(NX)]["topped_up"], "added: forensics, brute force, alternative reading, ML … (exact rule covered)")
    check(wait(lambda: len(burst.active(4)) == NX, 30), f"{NX} explorers running")
    ccc("burst", "4", "--stop")
    rc, out = ccc("burst", "4", "--approaches", "only one", "--exact-count", "--minutes", "2")
    check(rc == 0 and "--exact-count ignored" in out and len(burst.load(4)["explorers"]) == NX,
          f"--exact-count on a last level: ignored, still {NX}")
    ccc("burst", "4", "--stop")
    rc, out = ccc("burst", "2", "--approaches", "a|b", "--minutes", "2")
    check(rc == 0 and len(burst.active(2)) == 2 and "topped up" not in out, "non-last level: no top-up (2 stay 2)")
    ccc("burst", "2", "--stop")
    rc, out = ccc("burst", "2", "--approaches", "a|b", "--count", "4", "--minutes", "2")
    check(rc == 0 and "topped up 2 → 4 explorers (--count 4)" in out, "non-last level with --count 4 → 4")
    ccc("burst", "2", "--stop")
    rc, out = ccc("burst", "2", "--approaches", "a|b", "--count", "4", "--exact-count", "--minutes", "2")
    check(rc == 0 and "topped up" not in out and out.count(" on claude") == 2, "--exact-count: exactly the 2 given")
    ccc("burst", "2", "--stop")

    print("E. last levels: boost the solvers once per level (relaunch faked)")
    calls = []

    def fake_relaunch(name, model, effort):
        calls.append((name, model, effort))
        o = json.loads(team.OVERRIDES.read_text()) if team.OVERRIDES.exists() else {}
        o[name] = {**o.get(name, {}), **({"model": model} if model else {}), "effort": effort}
        team.OVERRIDES.write_text(json.dumps(o))
        return "ok"
    burst._relaunch = fake_relaunch
    (T / "levels" / "l4" / "tasks" / ".predispatch.json").write_text("{}")
    check(burst.boost_tick(force=True, wait=True) == [4], "L4 (first level.ready of a last level) boosted")
    check(burst.boost_map() == {"w2-fast": ("fable", "high")}, "[burst] boost_agents: only w2-fast → fable/high")
    check(calls == [("w2-fast", "fable", "high")], f"relaunches {calls} (the others keep their roster effort)")
    b = evs("boost.applied", 4)
    check(len(b) == 1 and b[0]["agents"] == ["w2-fast:fable/high"], "boost.applied {level, agents}")
    check(burst.boost_tick(force=True, wait=True) == [], "once per level")
    events.emit("level.ready", level=3)
    check(burst.boost_tick(force=True, wait=True) == [], "L3 (not a last level): no boost")
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"count": 6, "levels": [{} for _ in range(6)]}}))
    events.emit("level.ready", level=5)  # count 6 → L5 is last-but-one; L5 already passed: skipped
    events.emit("level.ready", level=6)
    make_level(6)
    (T / "levels" / "l6" / "tasks").mkdir(parents=True, exist_ok=True)
    (T / "levels" / "l6" / "tasks" / ".predispatch.json").write_text("{}")
    n0 = len(calls)
    check(burst.boost_tick(force=True, wait=True) == [6] and len(calls) == n0
          and evs("boost.applied", 6)[0]["already"] == ["w2-fast"], "L6: w2 already boosted → no relaunch")
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"count": 5, "levels": [{} for _ in range(5)]}}))

    print("F. last levels: explorers keep working until the level passes")
    os.environ.update(CCC_FAKE_QUICK="1", CCC_FAKE_SLEEP="0")
    before = {h.get("approach") for r in burst.load(4)["explorers"].values() for h in r.get("history") or []} | \
             {r.get("approach") for r in burst.load(4)["explorers"].values()}
    rc, out = ccc("burst", "4", "--approaches", "exact rule: reversed|heavy search, numba", "--minutes", "2")
    nexp = burst.conf()["explorers_last_levels"]
    cap_n = burst.conf()["max_relaunches_per_explorer"]
    check(wait(lambda: len([e for e in evs("burst.done", 4) if e["reason"] == "relaunch cap"]) == nexp, 240),
          f"{nexp} explorers × (1 + {cap_n} relaunches), then burst.done reason 'relaunch cap'")
    rel = [e for e in evs("burst.relaunch", 4)]
    check(len(rel) == nexp * cap_n, f"{len(rel)} burst.relaunch events")
    st = burst.load(4)
    used = [e["approach"] for e in rel]
    specific = [a for a in used if not any(a.startswith(g.split(":")[0][:40]) for g in burst.GENERIC)]
    check(len(specific) == len(set(specific)) and not set(specific) & (set(st["approaches"]) | before),
          f"relaunch pool: each untried approach once ({len(specific)}), never one tried before on this level")
    check(any(a.startswith("improve the current best candidate:") for a in used)
          and any(a.startswith("start from scratch") for a in used), "then: improve the best / start from scratch")
    check("Your approach: " in (T / "levels" / "l4" / "tasks" / "x1.md").read_text()
          and st["explorers"]["1"]["approach"] in (T / "levels" / "l4" / "tasks" / "x1.md").read_text(),
          "the task file follows the new approach")
    ccc("burst", "4", "--queue", "queued idea Q")
    os.environ["CCC_FAKE_SLEEP"] = "4"
    rc, out = ccc("burst", "4", "--approaches", "p|q", "--exact-count", "--minutes", "2")
    check(wait(lambda: any(e["approach"] == "queued idea Q" for e in evs("burst.relaunch", 4)), 60),
          "--queue: the queued approach is taken first")
    n_rel = len(evs("burst.relaunch", 4))
    events.emit("level.passed", level=4)
    check(wait(lambda: not burst.active(4), 60), "level.passed → all explorers end")
    time.sleep(3)
    check(len(evs("burst.relaunch", 4)) <= n_rel + nexp and
          all(e["reason"] in ("level.passed", "exit") for e in evs("burst.done", 4)[-nexp:]),
          "no relaunch after the level passed")
    rc, out = ccc("burst", "2", "--approaches", "a", "--minutes", "2")
    check(wait(lambda: any(e["reason"] == "exit" for e in evs("burst.done", 2)), 30) and not evs("burst.relaunch", 2),
          "non-last level: an explorer that exits is not relaunched")
    os.environ.pop("CCC_FAKE_QUICK")
    os.environ["CCC_FAKE_SLEEP"] = "600"

    print("G. ./ccc run timeout cap: 600 s, 1800 s on a last level")
    from harness.orch import verify as V
    big = T / "levels" / "l2" / "in" / "level2_big.in"
    with open(big, "wb") as fh:
        fh.truncate(400_000_000)  # sparse: 400 MB by size → 120 + 60 × 40 = 2520 s before the cap
    t_norm, _ = V.run_timeout(2, {"inputs": ["in/level2_big.in"]})
    t_last, why = V.run_timeout(2, {"inputs": ["in/level2_big.in"], "last_level": True})
    check(t_norm == 600 and t_last == 1800 and "last level" in why, f"caps {t_norm} / {t_last} ({why})")
    big.unlink()
    from harness.intake import api as IA
    check(IA.level_count(T / "levels" / "l1" / "raw") == 5, "intake reads the level count (level.json last_level)")

    (cap / "game-info.json").unlink()
    check(not burst.is_last_level(5), "unknown level count → no auto-trigger, no top-up")

    print("G2. a game that hides its level count: a `levels` list is trusted only while longer than the highest level seen")
    events.emit("level.detected", level=6)
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"levels": [{} for _ in range(6)]}}))
    lj6 = T / "levels" / "l6" / "level.json"
    lj6.write_text(json.dumps({"level": 6, "mode": "OPTIMIZE"}))
    check(burst.highest_level_seen() == 6 and burst.level_count() is None and not burst.is_last_level(6)
          and not burst.improve_after_pass(6), "6 listed, 6 seen, no count → unknown: not a last level, no improve-after-pass")
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"levels": [{} for _ in range(8)]}}))
    check(burst.level_count() == 8 and burst.is_last_level(7) and not burst.is_last_level(6), "8 listed > 6 seen → count 8 (L7, L8 last)")
    (cap / "game-info.json").write_text(json.dumps({"levelsInfo": {"levels": [{} for _ in range(6)]}}))
    lj6.write_text(json.dumps({"level": 6, "mode": "EXACT", "last_level": True}))
    check(burst.is_last_level(6) and not burst.is_last_level(5), "unknown count + level.json last_level: true (./ccc level N --set) → last level")
    burst.conf = lambda: {**orig_conf(), "level_count": 7}
    check(burst.level_count() == 7 and burst.is_last_level(6) and not burst.is_last_level(5), "[burst] level_count = 7 overrides game-info")
    burst.conf = orig_conf
    lj6.write_text(json.dumps({"level": 6, "mode": "EXACT"}))
    check(IA.level_count(T / "levels" / "l6" / "raw", 6) is None and IA.level_count(T / "levels" / "l5" / "raw", 5) == 6,
          "intake: 6 listed, no count → unknown for L6, 6 for L5 (level.json last_level only from a reliable count)")
    (cap / "game-info.json").unlink()
    env6 = burst.explorer_env(6)
    check(env6["CCC_AGENT"] == "x6" and env6["DISABLE_AUTOUPDATER"] == "1" and env6["HF_HUB_OFFLINE"] == "1"
          and env6["OMP_NUM_THREADS"] == str(V.thread_cap(V.PANE_SHARE)) and env6["OPENBLAS_NUM_THREADS"] == env6["OMP_NUM_THREADS"],
          "explorer env: no auto-update, offline hubs, the panes' thread caps (verify.pane_env)")
    print(f"\n{'ALL OK' if not FAILS else f'{len(FAILS)} FAILED: ' + '; '.join(FAILS)}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        for n in (1, 2, 3, 4, 5, 6):
            try:
                burst.stop(n, wait_s=10)
            except Exception:  # noqa: BLE001
                pass
        if "--keep" not in sys.argv:
            shutil.rmtree(T, ignore_errors=True)
    sys.exit(rc)
