"""FINAL scored level (portfolio mode, harness/orch/final.py) in temp run/levels dirs (no herdr, no browser, no agents).

    .venv/bin/python -m harness.orch.tests.test_final     (also a step of ./ccc selftest --offline)

Covers: final_mode; pool scan (check.py-valid / invalid / unknown name / tmp + notes ignored / settle); pool_best;
`pack best` from the pool alone (partial batch on OPTIMIZE), gates + pool per file, a pool source in final();
board.md (accepted / best / holder / limit / gap, files held, stall, news); news.md; autopilot's pool tick queues a
batch; the final level's CPU share in the solver env; the final burst (EXPLOIT + EXPLORE + LIMIT slot, efforts,
bound.md role card, LIMIT task steps, no cand dir for LIMIT, relaunches keep the slot kind); the final job variant.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time

if __name__ == "__main__" and not os.environ.get("CCC_TEST_FINAL_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-final-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_FINAL_TMP=tmp, CCC_NO_HERDR="1", CCC_NO_SYSTEMD="1", CCC_CDP_PORT="9391")
    os.environ.pop("CCC_PAR_WORKERS", None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_final"])

from harness.orch import autopilot as AP  # noqa: E402
from harness.orch import burst as B  # noqa: E402
from harness.orch import final as F  # noqa: E402
from harness.orch import level  # noqa: E402
from harness.orch import pack as P  # noqa: E402
from harness.orch import verify as V  # noqa: E402
from harness.orch.common import level_dir, now_iso, read_json, write_json  # noqa: E402

FAILS: list[str] = []
CHECK_PY = '''import sys
out = open(sys.argv[2]).read()
if "BAD" in out:
    print("invalid: BAD token"); sys.exit(1)
print(f"valid; SCORE={sum(int(x) for x in out.split())}")
'''


def check(cond, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return bool(cond)


def old(p) -> None:
    t = time.time() - 10
    os.utime(p, (t, t))


def drop(n: int, agent: str, name: str, text: str):
    d = F.pool_dir(n) / agent
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    old(d / name)
    return d / name


def mk_level(n: int, final: bool = True) -> None:
    L = level_dir(n)
    (L / "in").mkdir(parents=True, exist_ok=True)
    (L / "tests").mkdir(parents=True, exist_ok=True)
    for fid in ("1-a", "2-b"):
        (L / "in" / f"in_level-{n}_{fid}.txt").write_text("1 2 3\n")
    (L / "tests" / "check.py").write_text(CHECK_PY)
    write_json(L / "level.json", {"level": n, "mode": "OPTIMIZE", "optimization": True, "score_dir": "min",
                                  "final_level": final, "inputs": [f"in/in_level-{n}_1-a.txt", f"in/in_level-{n}_2-b.txt"],
                                  "examples": [], "detected_at": now_iso()})


def main() -> int:
    n = 5
    mk_level(n)
    mk_level(6, final=False)
    check(F.final_mode(n) and not F.final_mode(6) and B.is_last_level(n), "final_mode: final_level flag + scored → yes; "
          "final_level false → no; the final level is a last level")

    # ---- pool scan
    drop(n, "x2", "out_level-5_1-a.txt", "5\n")
    drop(n, "x3", "out_level-5_1-a.txt", "4\n")
    drop(n, "x3", "out_level-5_2-b.txt", "BAD\n")
    drop(n, "x4", "out_level-5_9-z.txt", "1\n")
    drop(n, "x2", ".out_level-5_2-b.txt.tmp", "1\n")
    drop(n, "x2", "notes.md", "hi\n")
    (F.pool_dir(n) / "x2" / "out_level-5_2-b.txt").write_text("1\n")  # fresh: still being written → next scan
    recs = F.scan(n)
    by = {f"{r['agent']}/{r['name']}": r for r in recs}
    check(set(by) == {"x2/out_level-5_1-a.txt", "x3/out_level-5_1-a.txt", "x3/out_level-5_2-b.txt", "x4/out_level-5_9-z.txt"}
          and by["x3/out_level-5_1-a.txt"]["score"] == 4.0 and by["x3/out_level-5_1-a.txt"]["valid"]
          and by["x3/out_level-5_2-b.txt"]["valid"] is False and "BAD" in by["x3/out_level-5_2-b.txt"]["why"]
          and by["x4/out_level-5_9-z.txt"]["valid"] is False and "not an upload name" in by["x4/out_level-5_9-z.txt"]["why"],
          f"pool scan: check.py scores valid files, rejects invalid / unknown names, skips .tmp, notes and files "
          f"younger than {F.POOL_SETTLE_S} s ({sorted(by)})")
    check(F.scan(n) == [] and (F.pool_dir(n) / "scores.jsonl").read_text().count("\n") == 4,
          "pool scan again: nothing new (index), history has one line per validation")
    best = F.pool_best(n, F.load_level(n))
    check(list(best) == ["out_level-5_1-a.txt"] and best["out_level-5_1-a.txt"]["agent"] == "x3",
          "pool_best: per upload name the best valid score (x3's 4 beats x2's 5; lower is better)")

    # ---- pack best: pool alone → a partial OPTIMIZE batch
    man = P.pack(n, "best")
    f1 = man["files"][0] if man["files"] else {}
    check(len(man["files"]) == 1 and f1.get("source_cand") == "pool:x3" and f1.get("metric") == 4.0
          and (level_dir(n) / "submit" / "out_level-5_1-a.txt").read_text() == "4\n" and man.get("missing") == ["2-b"],
          f"pack best from the pool alone: 1-a from pool:x3 (4), 2-b missing → a partial batch ({man.get('missing')})")
    # gates + pool per file
    cdir = V.cand_dir(n, "w3-model")
    cdir.mkdir(parents=True)
    (cdir / "solve.py").write_text("print(1)\n")
    O = V.out_dir(n, "w3-model")
    O.mkdir(parents=True)
    (O / "out_level-5_1-a.txt").write_text("3\n")
    (O / "out_level-5_2-b.txt").write_text("7\n")
    write_json(level_dir(n) / "verify" / "gate-w3-model.json",
               {"pass": True, "code_mtime": V.code_mtime(cdir), "reasons": [], "metric": None,
                "per_file": {"out_level-5_1-a.txt": {"score": 3.0, "valid": True},
                             "out_level-5_2-b.txt": {"score": 7.0, "valid": True}}})
    man = P.pack(n, "best")
    src = {f["file_id"]: (f["source_cand"], f["metric"]) for f in man["files"]}
    check(src == {"1-a": ("w3-model", 3.0), "2-b": ("w3-model", 7.0)}, f"pack best: the gate's 3 beats the pool's 4 ({src})")
    drop(n, "x2", "out_level-5_1-a.txt", "2\n")
    recs = F.scan(n)
    news = F.pool_news(n, recs, {"1-a": 3.0}, F.load_level(n))
    man = P.pack(n, "best")
    src = {f["file_id"]: (f["source_cand"], f["metric"]) for f in man["files"]}
    check(src == {"1-a": ("pool:x2", 2.0), "2-b": ("w3-model", 7.0)} and [r["agent"] for r in news] == ["x2"],
          f"a new pool file (2) beats the gate (3) and the accepted 3: pool_news + pack best take it ({src})")
    res = P.final(n, None, commit=False, smoke=False)
    check((level_dir(n) / "final" / "solve.py").exists() and (level_dir(n) / "final" / "out" / "out_level-5_1-a.txt").exists(),
          f"final() with a pool source: the code comes from the cand dir that exists (w3-model) ({str(res)[:80]})")

    # ---- board + news
    (level_dir(n) / "bound").mkdir()
    (level_dir(n) / "bound" / "bounds.csv").write_text("file_id,case,bound,method,proven\n1-a,total,2,LP,yes\n"
                                                       "2-b,total,5,LP relaxation,no\n2-b,c1,1,LP,no\n")
    (level_dir(n) / "bound" / "BOUND.md").write_text("limit: 1-a ≥ 2 (proven), 2-b ≥ 5 (LP); clue: 2-b has slack\n")
    F.news(n, "x2 found that 1-a is separable", no_send=True)
    text, data = F.write_board(n)
    rows = {f["file_id"]: f for f in data["files"]}
    check(rows["1-a"]["best"] == 2.0 and rows["1-a"]["holder"] == "x2" and rows["1-a"]["gap_bound_pct"] == 0.0
          and rows["2-b"]["gap_bound_pct"] == 40.0 and data["team_total"] == 9.0 and data["bound_total"] == 7.0
          and "files held" in text and "Stall: team best total not improved for" in text
          and "LIMIT agent: limit: 1-a ≥ 2" in text and "x2 found that 1-a is separable" in text
          and "Rejected pool files" in text,
          "board: best / holder / limit / gap per file (1-a at the proven limit, 2-b 40 % above), totals, files held, "
          "stall line, LIMIT summary, news, rejected pool files")
    check((level_dir(n) / "news.md").read_text().count("separable") == 1, "news: appended to news.md")
    hist = (level_dir(n) / "board-history.jsonl").read_text().count("\n")
    F.write_board(n)
    check((level_dir(n) / "board-history.jsonl").read_text().count("\n") == hist, "board history: no new line when "
                                                                                   "nothing changed")

    # ---- autopilot pool tick: a valid file that beats the accepted one queues a batch
    ap = AP.Autopilot()
    got = []
    ap.on_candidate = lambda ev: got.append(ev)
    drop(n, "x3", "out_level-5_2-b.txt", "1\n")
    hit = AP.pool_tick(ap)
    pools = [e for e in got if e.get("pool")]
    check(hit == [n] and pools and pools[0]["worker"] == "pool" and any(e.get("queued") for e in got),
          f"autopilot pool tick: one start-up queue pass, then x3's new valid 2-b (1, nothing accepted yet) → a pool "
          f"candidate event ({hit}, {len(got)} events)")
    got.clear()
    check(AP.pool_tick(ap) == [] and not got, "pool tick again: nothing new, nothing queued")
    check(AP.board_tick() == [n] and (level_dir(n) / "board.md").exists(), "board tick: the final level's board.md")

    # ---- review fixes: answers many takes the pool; final_level keeps improving after the pass; CRLF sha1 = pack's;
    #      a pool file replaced after its check is not packed
    from harness.orch.common import update_level
    update_level(n, answers="many")
    man = P.pack(n, "best")
    src = {f["file_id"]: f["source_cand"] for f in man["files"]}
    update_level(n, answers="unique")
    check(src.get("1-a") == "pool:x2", f"answers: many: pack best still takes the pool's best per file ({src})")
    check(B.improve_after_pass(n), "final_level: yes (count unknown) → improve_after_pass (keeps uploading after the pass)")
    update_level(n, line_ending="\r\n")
    drop(n, "x5", "out_level-5_1-a.txt", "1\r\n")
    rec = next(r for r in F.scan(n) if r["agent"] == "x5")
    man = P.pack(n, "best")
    f1 = next(f for f in man["files"] if f["file_id"] == "1-a")
    update_level(n, line_ending="\n")
    check(f1["source_cand"] == "pool:x5" and f1["sha1"] == rec["sha1"],
          f"CRLF pool file: its recorded sha1 is the packed one (the WRONG filter matches) ({rec['sha1']} {f1['sha1']})")
    (F.pool_dir(n) / "x5" / "out_level-5_1-a.txt").write_text("0\n")  # replaced, not re-validated yet
    st = (F.pool_dir(n) / "x5" / "out_level-5_1-a.txt")
    idx = read_json(F.pool_dir(n) / "index.json")
    os.utime(st, (idx["x5/out_level-5_1-a.txt"]["mtime"],) * 2)  # same mtime + size: only the sha tells
    man = P.pack(n, "best")
    f1 = next((f for f in man["files"] if f["file_id"] == "1-a"), {})
    check(f1.get("source_cand") != "pool:x5", f"a pool file replaced after check.py is not packed ({f1.get('source_cand')})")
    shutil.rmtree(F.pool_dir(n) / "x5")
    F.scan(n)

    (level_dir(n) / "submit" / "out_level-5_2-b.txt").write_text("6\n")
    man = {"files": [{"source_cand": "w3-model", "name": "out_level-5_2-b.txt", "file_id": "2-b"},
                     {"source_cand": "pool:x2", "name": "out_level-5_1-a.txt", "file_id": "1-a"}]}
    AP.keep_in_pool(n, man)
    held = ["out_level-5_2-b.txt"]
    old(F.pool_dir(n) / "w3-model.held" / "out_level-5_2-b.txt")
    F.scan(n)
    _, data = F.write_board(n)
    agents = {a["agent"]: a for a in data["agents"]}
    check(all((F.pool_dir(n) / "w3-model.held" / h).exists() for h in held)
          and not (F.pool_dir(n) / "x2.held").exists() and "w3-model.held" not in agents
          and agents["w3-model"]["per_file"].get("2-b") == 6.0,
          f"a queued improvement is kept in pool/<author>.held/ (survives a code edit); the board counts it for the "
          f"author ({held})")
    drop(n, "x2.held", "out_level-5_1-a.txt", "2\n")  # an explorer's held copy: author_of() knows no x-names
    F.scan(n)
    _, data = F.write_board(n)
    agents = {a["agent"]: a for a in data["agents"]}
    check("x2.held" not in agents and agents.get("x2", {}).get("per_file", {}).get("1-a") == 2.0,
          "an explorer's held copy (pool/x2.held/) counts for x2 on the board, never for an agent 'x2.held'")

    ml_section()

    # ---- CPU share on the final level
    env, env6 = V._env(n, 2), V._env(6, 2)
    check(env.get("CCC_PAR_WORKERS") == "2" and int(env["OMP_NUM_THREADS"]) <= 2 and "CCC_PAR_WORKERS" not in env6,
          f"final level: [final] cores_per_run 4 over 2 parallel solvers → CCC_PAR_WORKERS=2, OMP ≤ 2; other levels "
          f"untouched ({env.get('CCC_PAR_WORKERS')}, {env6.get('CCC_PAR_WORKERS')})")
    os.environ["CCC_PAR_WORKERS"] = "3"
    from ccckit import par
    cores = par._cores()
    os.environ.pop("CCC_PAR_WORKERS")
    check(cores == min(3, len(os.sched_getaffinity(0))), f"ccckit.par honours CCC_PAR_WORKERS ({cores})")

    # ---- the final burst
    apps = B.default_set(n)
    check(B.matrix_kind(n) == "final" and len(apps) == 4 and apps[0].startswith("EXPLOIT:")
          and all(a.startswith("EXPLORE:") for a in apps[1:]), f"final matrix: x1 EXPLOIT, x2-x4 EXPLORE ({len(apps)})")
    spawned = []
    B._spawn_supervisor = lambda lvl, k: (spawned.append(k), (None, None))[1]
    recs = B.start(n, ["EXPLORE: my own ILP formulation"], source="test")
    kinds = [B.slot_kind(r["approach"]) for r in recs]
    eff = [r["effort"] for r in recs]
    check(len(recs) == 5 and kinds[0] == "EXPLORE" and kinds[-1] == "LIMIT" and "EXPLOIT" in kinds
          and eff[-1] == "high" and eff[:4].count("max") == 2 and spawned == [1, 2, 3, 4, 5],
          f"final burst: the orchestrator's approach + top-up to 4 solving slots + the LIMIT slot at high; 2 deep "
          f"solvers at max ({kinds}, {eff})")
    lim = recs[-1]
    argv = B.explorer_argv(n, lim["k"], lim)
    argv1 = B.explorer_argv(n, 1, recs[0])
    task5 = (level_dir(n) / "tasks" / f"x{lim['k']}.md").read_text()
    task1 = (level_dir(n) / "tasks" / "x1.md").read_text()
    check("prompts/roles/bound.md" in argv and "prompts/roles/explorer.md" in argv1
          and "bound/bounds.csv" in task5 and "Never mark `candidate`" in task5 and "Build `" not in task5
          and not (level_dir(n) / "cand" / f"x{lim['k']}").exists() and "pool/x1/" in task1,
          "LIMIT slot: bound.md role card, LIMIT steps (no solve.py loop), no cand dir; solvers own pool/x<k>/")
    st = B.load(n)
    nxt_lim = B.final_next(st, n, lim["k"], lim["approach"])
    exploit_k = kinds.index("EXPLOIT") + 1
    nxt_exp = B.final_next(st, n, exploit_k, recs[exploit_k - 1]["approach"])
    nxt_explore = B.final_next(st, n, 1, recs[0]["approach"])
    st["queue"] = ["my queued idea"]
    st["explorers"]["2"]["approach"] = "EXPLORE: my queued idea"
    check(B.final_next(st, n, 1, recs[0]["approach"]) != "EXPLORE: my queued idea",
          "a queued idea already running as 'EXPLORE: …' is not handed to a second slot")
    st = B.load(n)
    check(nxt_lim == lim["approach"] and nxt_exp.startswith("EXPLOIT: improve the current best")
          and nxt_explore.startswith("EXPLORE:") and nxt_explore not in [r["approach"] for r in recs],
          "relaunch keeps the slot kind: LIMIT continues, EXPLOIT improves the best, EXPLORE takes an untried idea")

    # ---- the final job variant
    (level_dir(n) / "brief.md").write_text("mode: OPTIMIZE\nmetric: score\nmetric_dir: min\n## Task\nx\n")
    level.dispatch(n, no_send=True)
    t2 = (level_dir(n) / "tasks" / "w2-fast.md").read_text()
    level.dispatch(6, no_send=True)
    t6 = (level_dir(6) / "tasks" / "w2-fast.md").read_text()
    check("FINAL scored level" in t2 and "FINAL scored level" not in t6,
          "dispatch: the final level renders prompts/jobs/<w>.final.md, a non-final OPTIMIZE level the optimize job")
    print(f"\nfinal: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


CHECK_ML = '''import sys
out = open(sys.argv[2]).read()
if "BAD" in out:
    print("invalid: BAD token"); sys.exit(1)
print("format ok")
'''


def ml_section() -> None:
    """ML-scored final level: check.py validates the format only (hidden labels, no SCORE=) → probe uploads."""
    from harness import events
    from harness.orch.common import update_level
    n = 7
    mk_level(n)
    (level_dir(n) / "tests" / "check.py").write_text(CHECK_ML)
    update_level(n, metric="rmse", metric_dir="min")
    lv = F.load_level(n)
    p2 = drop(n, "x2", "out_level-7_1-a.txt", "0.5\n")
    p3 = drop(n, "x3", "out_level-7_1-a.txt", "0.4\n")
    os.utime(p2, (time.time() - 60,) * 2)  # x3's drop is the newer one
    drop(n, "x3", "out_level-7_2-b.txt", "BAD\n")
    recs = {f"{r['agent']}/{r['name']}": r for r in F.scan(n, lv)}
    r3 = recs.get("x3/out_level-7_1-a.txt") or {}
    check(r3.get("valid") is True and r3.get("score") is None and r3.get("why") == F.UNSCORED
          and recs["x3/out_level-7_2-b.txt"]["valid"] is False and not F.pool_entries(n)
          and len(F.pool_entries(n, scored=False)) == 2 and not F.pool_best(n, lv),
          f"ML level: a check.py-valid pool file without SCORE= is valid, unscored ({r3.get('why')}); invalid stays "
          "invalid; pool_best (scored) ignores it")
    for c, outs, metric in (("w3-model", {"1-a": "0.3\n", "2-b": "0.7\n"}, {"1-a": 0.2, "2-b": 0.9}),
                            ("w2-fast", {"1-a": "0.35\n"}, {"1-a": 0.25})):
        cdir, O = V.cand_dir(n, c), V.out_dir(n, c)
        cdir.mkdir(parents=True)
        (cdir / "solve.py").write_text("print(1)\n")
        O.mkdir(parents=True)
        for fid, t in outs.items():
            (O / f"out_level-7_{fid}.txt").write_text(t)
        write_json(level_dir(n) / "verify" / f"gate-{c}.json",
                   {"pass": True, "code_mtime": V.code_mtime(cdir), "reasons": [], "metric": None,
                    "per_file": {f"out_level-7_{fid}.txt": {"valid": True, "metric": metric[fid]} for fid in outs}})
    pc = F.probe_candidates(n, lv)
    order = [c["source"] for c in pc.get("1-a", [])]
    check(order == ["w3-model", "w2-fast", "pool:x3", "pool:x2"] and [c["source"] for c in pc.get("2-b", [])] == ["w3-model"],
          f"probe pick order: best local estimate first (rmse 0.2 < 0.25), then unscored pool files newest first ({order})")
    # w3-model's 1-a goes up (any verdict): those bytes are never a probe again, nor the same bytes dropped in the pool
    man = P.pack(n, "best")
    f1 = next(f for f in man["files"] if f["file_id"] == "1-a")
    time.sleep(1.05)  # event ts are whole seconds: the verdict must not look older than its pack
    events.emit("submit.sent", level=n, file_id="1-a", file=f"levels/l{n}/submit/out_level-7_1-a.txt", via="api")
    events.emit("submit.result", level=n, file_id="1-a", file=f"levels/l{n}/submit/out_level-7_1-a.txt",
                correct=False, message="RMSE 0.31", score=0.31)
    drop(n, "x4", "out_level-7_1-a.txt", "0.3\n")
    F.scan(n, lv)
    pc = F.probe_candidates(n, lv)
    order = [c["source"] for c in pc.get("1-a", [])]
    check(f1["source_cand"] == "w3-model" and order == ["w2-fast", "pool:x3", "pool:x2"],
          f"never the same bytes twice: the uploaded w3-model output (even WRONG) and x4's identical drop are no "
          f"probes ({order})")
    pick = F.probe_pick(n, lv, 120)
    pick0 = F.probe_pick(n, lv, 0)
    pick_recent = F.probe_pick(n, lv, 120, recent={"2-b": time.time()})
    pick_ex = F.probe_pick(n, lv, 120, exclude={"2-b"})
    check(set(pick) == {"2-b"} and pick["2-b"]["source"] == "w3-model" and pick0 == {} and pick_recent == {}
          and pick_ex == {} and set(F.probe_pick(n, lv, 0.001)) == {"1-a", "2-b"},
          "probe cadence per file: 1-a uploaded just now waits probe_every_s, 2-b (never uploaded) goes; 0 = off; "
          "autopilot's own recent upload counts; a file with a strict improvement in the batch gets no probe")
    F.scan(n, lv)
    man = P.pack(n, "best", only=["1-a"], picks={"1-a": "pool:x3"})
    fp = man["files"][0] if man["files"] else {}
    check(len(man["files"]) == 1 and fp.get("source_cand") == "pool:x3" and fp.get("probe") is True
          and fp.get("sha1") == F.packed_sha1(F.packed_text(p3.read_bytes(), lv)),
          f"pack best --pick 1-a=pool:x3: the probe file comes from the pool, marked probe, sha1 = the packed bytes "
          f"({fp.get('source_cand')})")
    m8 = 8
    mk_level(m8)
    (level_dir(m8) / "tests" / "check.py").write_text(CHECK_ML)
    drop(m8, "x1", "out_level-8_2-b.txt", "0.1\n")
    F.scan(m8)
    try:
        P.pack(m8, "best")
        bare = "packed"
    except Exception as exc:  # noqa: BLE001
        bare = type(exc).__name__
    man = P.pack(m8, "best", picks={"2-b": "pool:x1"})
    check(bare == "OrchError" and [f["file_id"] for f in man["files"]] == ["2-b"] and man["files"][0].get("probe"),
          f"only unscored pool files: pack best alone has nothing scored ({bare}); with --pick the probe is packed")
    # board: no local score on this level → files held by the platform's verdicts, and who got them
    time.sleep(1.05)
    events.emit("submit.sent", level=n, file_id="2-b", file=f"levels/l{n}/submit/out_level-7_2-b.txt", via="api")
    events.emit("submit.result", level=n, file_id="2-b", file=f"levels/l{n}/submit/out_level-7_2-b.txt",
                correct=True, message="RMSE 0.8", score=0.8)
    text, data = F.write_board(n)
    rows = {f["file_id"]: f for f in data["files"]}
    agents = {a["agent"]: a for a in data["agents"]}
    check(data["held_by"] == "platform" and rows["2-b"]["platform"] == 0.8 and rows["2-b"]["platform_by"] == "w3-model"
          and agents["w3-model"]["platform_per_file"] == {"2-b": 0.8} and agents["w3-model"]["held"] == 1
          and "PLATFORM score" in text and "platform best per file" in text,
          f"board on an ML level: platform best per file + who got it (the 2-b upload came from w3-model's pack), "
          f"per agent its platform bests, files held by platform ({rows['2-b'].get('platform_by')})")
    # autopilot: a due probe queues one quiet pass (throttled), never while the level is held / rate-limited
    ap = AP.Autopilot()
    got = []
    ap.on_candidate = lambda ev: got.append(ev)
    hit = AP.probe_tick(ap)
    again = AP.probe_tick(ap)
    from harness.bridge import common as BC
    write_json(BC.RATE_BACKOFF, {"until": time.time() + 60})
    ap.ticks.clear()
    blocked = AP.probe_tick(ap)
    BC.RATE_BACKOFF.unlink()
    check(hit == [m8] and any(e.get("queued") and e["level"] == m8 for e in got) and again == [] and blocked == [],
          f"probe tick: a due probe (L{m8}'s unscored pool file; L{n}'s files were just uploaded) queues a quiet pass "
          f"({hit}); not again within {AP.PROBE_TICK_S:g} s; nothing "
          f"during a rate-limit back-off ({blocked})")


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_FINAL_TMP"], ignore_errors=True)
    sys.exit(rc)
