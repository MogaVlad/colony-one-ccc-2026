"""Level-flow fixes from live rehearsal T9, in temp run/levels dirs (no herdr, no browser, no platform).

    .venv/bin/python -m harness.orch.tests.test_flow      (also a step of ./ccc selftest --offline)

Covers: `./ccc run` timeout = 120 s + 60 s per 10 MB of level input (cap 600 s, level.json timeout_s as a floor),
per-candidate override (cand/X/timeout.txt, '# timeout: N'), a changed timeout re-runs a timed-out job; dispatch
ignores a duplicate level.ready for a level already passed in this contest epoch; `./ccc probes` joins verdicts with
packs, says when local validation does not track the platform and picks the most different candidates next;
the threshold gate: a metric exactly at the bar passes (inclusive; strict only when the statement says "more than" /
"below"; a 100 % bar never strict), intake's per-file `thresholds` reach the gate; solver outputs are replaced
atomically (a failed or timed-out re-run keeps the previous output, no temp files left) and the gate records each
output's sha1; the solver environment caps threads per concurrent solver and loads models offline.
"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

if __name__ == "__main__" and not os.environ.get("CCC_TEST_FLOW_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-flow-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_FLOW_TMP=tmp, CCC_NO_HERDR="1", CCC_CDP_PORT="9397")
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_flow"])

from harness import events  # noqa: E402
from harness.config import RUN, ROOT  # noqa: E402
from harness.orch import level, pack, probes  # noqa: E402
from harness.orch import verify as V  # noqa: E402
from harness.orch.common import level_dir, now_iso, read_json, update_level, write_json  # noqa: E402

FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def make_level(n: int, mode: str = "THRESHOLD", size: int | None = None, text: str = "x\n") -> Path:
    L = level_dir(n)
    (L / "in").mkdir(parents=True, exist_ok=True)
    inp = f"in/in_level-{n}_1-main.txt"
    (L / inp).write_text(text)
    if size:
        os.truncate(L / inp, size)  # sparse: stat size counts, no disk used
    write_json(L / "level.json", {"level": n, "mode": mode, "metric": "accuracy", "threshold": 0.5, "examples": [],
                                  "inputs": [inp], "timeout_s": 120, "detected_at": now_iso(),
                                  "upload": {inp: {"name": f"out_level-{n}_1-main.txt", "file_id": "1-main"}}})
    return L


def lv_of(n: int) -> dict:
    return read_json(level_dir(n) / "level.json")


def test_timeout() -> None:
    make_level(1)
    check(V.run_timeout(1, lv_of(1))[0] == 120, f"timeout: tiny input → 120 s ({V.run_timeout(1, lv_of(1))})")
    make_level(2, size=48_000_000)
    t, why = V.run_timeout(2, lv_of(2))
    check(t == 408 and "48.0 MB" in why, f"timeout: 48 MB input → 120 + 60×4.8 = 408 s ({t}, {why})")
    make_level(3, size=200_000_000)
    check(V.run_timeout(3, lv_of(3))[0] == 600, "timeout: 200 MB input → capped at 600 s")
    update_level(3, timeout_s=900)
    check(V.run_timeout(3, lv_of(3)) == (900, "level.json timeout_s"), "timeout: level.json timeout_s 900 is a floor")

    c = level_dir(2) / "cand" / "w2-fast.gbm"
    c.mkdir(parents=True)
    (c / "solve.py").write_text("#!/usr/bin/env python3\n# timeout: 1500\nprint('x')\n")
    check(V.run_timeout(2, lv_of(2), c) == (1500, "'# timeout:' in solve.py"), "timeout: '# timeout: 1500' header")
    (c / "timeout.txt").write_text("900\n")
    check(V.run_timeout(2, lv_of(2), c)[0] == 900, "timeout: cand timeout.txt wins over the header")
    (c / "timeout.txt").write_text("99999")
    check(V.run_timeout(2, lv_of(2), c)[0] == V.TIMEOUT_MAX, "timeout: override capped at 3600 s")

    # end to end: a 2 s solve.py with a 1 s override times out (with the hint), then a 20 s override re-runs it
    make_level(4, mode="EXACT")
    c = level_dir(4) / "cand" / "w2-fast"
    c.mkdir(parents=True)
    (c / "solve.py").write_text("import sys, time\ntime.sleep(2)\nprint(open(sys.argv[1]).read().strip())\n")
    (c / "timeout.txt").write_text("1")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = V.cmd_run(4, "w2-fast", "all", 1)
    out = buf.getvalue()
    check(rc == 1 and "TIMEOUT" in out and "cand/w2-fast/timeout.txt" in out and "(timeout 1 s: cand timeout.txt)" in out,
          "run: 2 s solve.py times out at its 1 s override; the hint names timeout.txt")
    (c / "timeout.txt").write_text("20")
    rt = V.run_cand(4, "w2-fast", {"input"}, 1, lv_of(4), only_stale=True)
    r = next(iter(rt["results"].values()))
    check(r["rc"] == 0 and not r["timeout"] and rt["timeout_s"] == 20,
          "verify path: a changed timeout re-runs the timed-out job (stamp), now ok")


def test_dispatch_guard() -> None:
    n = 7
    make_level(n)

    def kinds(res):
        return [(w, k, str(r)) for w, k, _, r in res]

    res = level.dispatch(n, no_send=True)
    check(any(k == "task" and r.startswith("not sent") for _, k, r in kinds(res)), "dispatch: renders tasks before a pass")
    ev = events.emit("level.passed", level=n, reason="all files correct")
    events.emit("level.passed", level=n + 1, reason="other level")
    res = level.dispatch(n, no_send=True)
    check(len(res) == 1 and str(res[0][3]).startswith(f"SKIPPED: L{n} already passed (level.passed seq {ev['seq']}"),
          f"dispatch: duplicate level.ready after level.passed is ignored ({str(res[0][3])[:70]})")
    check(any(k == "task" and r.startswith("not sent") for _, k, r in kinds(level.dispatch(n, no_send=True, force=True))),
          "dispatch --force: renders tasks anyway")
    check(any(k == "wrapup" for _, k, _ in kinds(level.dispatch(n, wrapup=True, no_send=True))),
          "dispatch --wrapup still works on a passed level")
    check(any(k == "msg" for _, k, _ in kinds(level.dispatch(n, msg="fix final paths", only=["w2-fast"], no_send=True))),
          "dispatch --msg still works on a passed level")

    write_json(RUN / "bridge-state.json", {"epoch": {"id": "e2", "since_seq": events.last_seq()}})
    check(not str(level.dispatch(n, no_send=True)[0][3]).startswith("SKIPPED"),
          "dispatch: a level.passed from an earlier contest epoch does not count")
    (RUN / "bridge-state.json").unlink()
    det = lv_of(n)["detected_at"]
    update_level(n, detected_at="2099-01-01T00:00:00Z")
    check(not str(level.dispatch(n, no_send=True)[0][3]).startswith("SKIPPED"),
          "dispatch: a level.passed older than the level's detected_at does not count")
    update_level(n, detected_at=det)  # not now_iso(): a later second would make the pass look older than the detection

    env = {k: v for k, v in os.environ.items()}
    cp = subprocess.run([str(ROOT / "ccc"), "dispatch", str(n)], cwd=ROOT, env=env, capture_output=True, text=True,
                        timeout=60)
    check(cp.returncode == 0 and "SKIPPED" in cp.stdout, "./ccc dispatch N on a passed level: exit 0, prints SKIPPED")
    update_level(n, detected_at="2099-01-01T00:00:00Z")  # free level 7 for the probes scenario's own events


def test_platform_value() -> None:
    cases = [("Top-50 accuracy = 0.3193 (threshold 0.50).", 0.3193), ("RMSE = 2.5603 (limit 6.00).", 2.5603),
             ("macro-F1 = 0.9610 (threshold 0.90).", 0.961), ("Ordering does not match (1062/2171 positions correct).",
                                                             1062 / 2171), ("Score: 12.5", 12.5), ("Correct ordering.", None)]
    bad = [(m, probes.platform_value({"message": m})) for m, want in cases
           if (probes.platform_value({"message": m}) is None) != (want is None)
           or (want is not None and abs(probes.platform_value({"message": m}) - want) > 1e-9)]
    check(not bad and probes.platform_value({"score": 7, "message": "x = 1"}) == 7,
          f"probes: platform value parsed from verdict messages {bad or ''}")
    r = [{"cand": "a", "file_id": "1", "local": 2.55, "platform": 2.56}, {"cand": "b", "file_id": "1", "local": 2.7,
                                                                           "platform": 2.71}]
    check(probes.trust(r)[0] is True, "probes: local within 25 % and same order → TRUSTED")
    r = [{"cand": "a", "file_id": "1", "local": 0.60, "platform": 0.58}, {"cand": "b", "file_id": "1", "local": 0.55,
                                                                           "platform": 0.59}]
    t, why = probes.trust(r)
    check(t is False and "order flips" in why, f"probes: small gaps but the order flips → NOT TRUSTED ({why[:60]})")
    check(probes.line_dist("731,1 2 3", "731,3 2 1") == 0.0 and probes.line_dist("1,2.0", "1,2.0") == 0.0
          and 0 < probes.line_dist("1,2.0", "1,2.2") < 0.1 and probes.line_dist("731,1 2", "731,8 9") > 0.6,
          "probes: line distance (id sets as multisets, floats relative)")


def test_probes() -> None:
    """Rehearsal T9 L5 in miniature: A (ratio·occ) is best locally, C (flow-only) worst locally but best on the judge."""
    n = 5
    L = make_level(n)
    name = f"out_level-{n}_1-main.txt"
    outs = {"w2-fast": [range(1, 51)] * 30, "w3-model": [list(range(1, 49)) + [99, 98]] * 30,
            "w4-detective.f10": [range(200, 250)] * 30}
    local = {"w2-fast": 0.62, "w3-model": 0.55, "w4-detective.f10": 0.17}
    for c, rows in outs.items():
        (L / "cand" / c).mkdir(parents=True)
        (L / "cand" / c / "solve.py").write_text("print()\n")
        (L / "out" / c).mkdir(parents=True)
        (L / "out" / c / name).write_text("".join(f"{731 + i},{' '.join(map(str, r))}\n" for i, r in enumerate(rows)))
        ok = local[c] >= 0.5
        write_json(L / "verify" / f"gate-{c}.json", {
            "pass": ok, "metric": local[c], "example": "n/a", "sanity": "PASS", "oracle": "n/a",
            "code_mtime": V.code_mtime(L / "cand" / c), "per_file": {name: {"metric": local[c]}},
            "reasons": [] if ok else [f"metric {local[c]} below threshold 0.5"]})

    r = probes.report(n)
    check(r["trusted"] is None and [s["cand"] for s in r["next"]][:2] == ["w2-fast", "w4-detective.f10"],
          f"probes: nothing probed → best local first, then the most different ({[s['cand'] for s in r['next']]})")
    pack.pack(n, "w2-fast")
    events.emit("submit.result", level=n, file=f"levels/l{n}/submit/{name}", file_id="1-main", correct=False,
                score=None, message="Top-50 accuracy = 0.3193 (threshold 0.50).")
    r = probes.report(n)
    nxt = [s["cand"] for s in r["next"]]
    check(len(r["rows"]) == 1 and r["rows"][0]["cand"] == "w2-fast" and r["rows"][0]["local"] == 0.62
          and r["rows"][0]["platform"] == 0.3193, "probes: verdict joined with the pack that made the file (cand, local)")
    check(r["trusted"] is False and "local 0.62 vs platform 0.3193" in r["why"],
          f"probes: local 0.62 vs platform 0.32 → NOT TRUSTED ({r['why']})")
    check(nxt == ["w4-detective.f10", "w3-model"] and "--force" in probes.submit_cmd(n, r["next"][0]),
          f"probes: next = most different first, gate-failing (local metric) candidate packed with --force ({nxt})")
    md = r["path"].read_text()
    check("NOT TRUSTED" in md and "| w2-fast | 0.62 | 0.3193 | WRONG" in md and "## Notes" in md,
          f"probes: {r['path'].relative_to(L)} has the verdict table and a Notes section")
    r["path"].write_text(md.replace("(orchestrator: what each probe taught us)", "- local eval anti-correlated"))

    pack.pack(n, "w4-detective.f10", force=True)
    events.emit("submit.result", level=n, file=f"levels/l{n}/submit/{name}", file_id="1-main", correct=True,
                score=None, message="Top-50 accuracy = 0.6553 (threshold 0.50).")
    r = probes.report(n)
    msg = probes.steer_msg(r) or ""
    check([x["cand"] for x in r["rows"]] == ["w2-fast", "w4-detective.f10"]
          and msg.startswith("Platform probes (verify/probes.md): w4-detective.f10=0.6553 (local 0.17), w2-fast=0.3193"),
          f"probes: second probe logged; steer line ranks by platform score ({msg[:80]})")
    check("- local eval anti-correlated" in r["path"].read_text(), "probes: the orchestrator's Notes survive a rebuild")
    write_json(RUN / "bridge-state.json", {"epoch": {"id": "e3", "since_seq": events.last_seq()}})
    check(probes.probe_rows(n) == [], "probes: verdicts from an earlier contest epoch are ignored")
    (RUN / "bridge-state.json").unlink()


def test_threshold_gate() -> None:
    """rv-autopilot #2: a metric AT the bar must pass when the statement says >= / 'at least' / a 100 % bar."""
    b = V.beats
    check(b(1.0, 1.0, "max", "accuracy") == (True, True), "beats: accuracy 1.0 at a 100 % bar → raw pass + margin pass")
    check(b(1.0, 1.0, "max", "accuracy", ">") == (True, True), "beats: a 100 % bar is never strict ('more than 100 %')")
    check(b(0.8, 0.8, "max", "accuracy") == (True, False), "beats: 'at least 80 %' with exactly 0.80 → raw pass, THIN")
    check(b(0.8, 0.8, "max", "accuracy", ">")[0] is False, "beats: 'more than 80 %' with exactly 0.80 → fails")
    check(b(0.9, 0.9, "max", "f1", ">=") == (True, False) and b(0.95, 0.9, "max", "f1")[1] is True,
          "beats: F1 ≥ 0.9 at 0.9 → THIN; 0.95 clears the margin")
    check(b(3.0, 3.0, "min", "rmse")[0] is True and b(3.0, 3.0, "min", "rmse", "<")[0] is False
          and b(2.85, 3.0, "min", "rmse") == (True, True), "beats: RMSE 3.0 at bar 3: inclusive pass, strict '<' fails")
    check(b(0.1 + 0.2, 0.3, "max", "accuracy")[0] is True, "beats: float noise at the bar (0.1 + 0.2 vs 0.3) passes")
    lv = {"metric": "accuracy", "threshold": 0.8,
          "threshold_candidates": [{"metric": "accuracy", "cmp": "more than", "value": 0.8}]}
    check(V.threshold_cmp(lv) == ">", "threshold_cmp: intake's 'more than' → strict '>'")
    lv["thresholds_guess"] = {"1-main": {"metric": "accuracy", "value": 0.8, "cmp": ">="}}
    check(V.threshold_cmp(lv) == ">=", "threshold_cmp: thresholds_guess cmp wins over threshold_candidates")
    lv["threshold_cmp"] = "<"
    check(V.threshold_cmp(lv) == "<", "threshold_cmp: level.json threshold_cmp (orchestrator) wins")
    check(V.threshold_cmp({"threshold_cmp": {"1-a": "at least"}, "upload": {}}, "in/in_level-2_1-a.txt") == ">=",
          "threshold_cmp: per-file dict matched by file id")
    check(V.threshold_cmp({}) is None, "threshold_cmp: unknown → None (inclusive by default)")
    t, per = V.thresholds_for({"threshold": 3.0, "thresholds": {"1-a": 6.0, "2-b": 3.0, "3-c": {"value": 3.0}}})
    check(t == 3.0 and per == {"1-a": 6.0, "2-b": 3.0, "3-c": 3.0}, f"thresholds_for: intake per-file values merge ({per})")
    t, per = V.thresholds_for({"threshold": {"1-a": 4.0, "overall": 3.0}, "thresholds": {"1-a": 6.0, "2-b": 3.0}})
    check(t == 3.0 and per == {"1-a": 4.0, "2-b": 3.0}, "thresholds_for: the brief's per-file dict wins over intake's")

    # end to end: a perfect candidate on a 100 % THRESHOLD level is SUBMIT-READY; exactly 0.8 on 'at least 80 %' is THIN
    n = 8
    L = make_level(n)
    update_level(n, threshold=1.0)
    name = f"out_level-{n}_1-main.txt"
    (L / "tests").mkdir()
    (L / "tests" / "eval.py").write_text(  # the candidate prints its own "metric": eval.py reports it per file
        "import sys\nfrom pathlib import Path\n"
        f"m = (Path(sys.argv[1]) / '{name}').read_text().strip()\n"
        f"print('{name} METRIC=' + m + ' PASS=1')\nprint('overall METRIC=' + m + ' PASS=1')\n")
    c = L / "cand" / "w2-fast"
    c.mkdir(parents=True)
    (c / "solve.py").write_text("print('1.0')\n")
    rep = V.verify_level(n, quiet=True)
    r = rep["cands"][0]
    check(r["metric"] == 1.0 and r["metric_pass"] is True and not r["metric_thin"] and r["gate_pass"]
          and rep["verdict"] == "SUBMIT-READY",
          f"gate: metric 1.0 at threshold 1.0 → SUBMIT-READY ({rep['verdict']}: {r['reasons']})")
    check(r["per_file"][name].get("sha1") and r["per_file"][name]["sha1"] == V._sha1(L / "out" / "w2-fast" / name),
          "gate: per_file sha1 of the judged output is recorded")
    update_level(n, threshold=0.8)
    (c / "solve.py").write_text("print('0.8')\n")
    rep = V.verify_level(n, quiet=True)
    r = rep["cands"][0]
    check(r["metric_pass"] is True and r["metric_thin"] and rep["verdict"] == "THIN",
          f"gate: exactly 0.8 on 'at least 80 %' → passes the bar, THIN ({rep['verdict']}: {r['reasons']})")
    update_level(n, threshold_cmp=">")
    rep = V.verify_level(n, quiet=True)
    r = rep["cands"][0]
    check(r["metric_pass"] is False and rep["verdict"] == "WAIT" and "does not beat" in " ".join(r["reasons"]),
          f"gate: 'more than 80 %' (threshold_cmp '>') with 0.8 → fails ({rep['verdict']}: {r['reasons']})")


def test_atomic_outputs() -> None:
    """rv-autopilot #3: a re-run never truncates out/<cand>/<name> in place; fx-ml #1/#2: solver env."""
    n = 9
    L = make_level(n, mode="EXACT", text="hello\n")
    name = f"out_level-{n}_1-main.txt"
    c = L / "cand" / "w2-fast"
    c.mkdir(parents=True)
    (c / "solve.py").write_text("import sys\nprint(open(sys.argv[1]).read().strip() * 3)\n")
    rt = V.run_cand(n, "w2-fast", {"input"}, 1, lv_of(n))
    out = L / "out" / "w2-fast" / name
    good = out.read_bytes()
    r = next(iter(rt["results"].values()))
    check(r["rc"] == 0 and good == b"hellohellohello\n", f"run: output written ({good!r})")
    (c / "solve.py").write_text("import sys\nprint('half'); sys.stdout.flush(); sys.exit(1)\n")
    rt = V.run_cand(n, "w2-fast", {"input"}, 1, lv_of(n))
    r = next(iter(rt["results"].values()))
    check(r["rc"] == 1 and out.read_bytes() == good,
          f"run: a failed re-run (rc 1) keeps the previous complete output ({out.read_bytes()!r})")
    (c / "solve.py").write_text("import sys, time\nprint('partial'); sys.stdout.flush(); time.sleep(5)\n")
    (c / "timeout.txt").write_text("1")
    rt = V.run_cand(n, "w2-fast", {"input"}, 1, lv_of(n))
    r = next(iter(rt["results"].values()))
    check(r["timeout"] and out.read_bytes() == good, "run: a timed-out re-run keeps the previous complete output")
    leftovers = [p.name for p in out.parent.iterdir() if p.name.startswith(f".{name}.")]
    check(not leftovers, f"run: no temp files left next to the output ({leftovers})")
    (c / "timeout.txt").unlink()
    (c / "solve.py").write_text("import sys\nprint('new')\n")
    V.run_cand(n, "w2-fast", {"input"}, 1, lv_of(n))
    check(out.read_bytes() == b"new\n", "run: a successful re-run replaces the output")
    update_level(n, batch=True)  # --batch mode copies the solver's files into place atomically too
    (c / "solve.py").write_text("import sys\nfrom pathlib import Path\ni, o = Path(sys.argv[2]), Path(sys.argv[3])\n"
                                "for f in i.iterdir():\n    (o / ('out_' + f.name[3:])).write_text('batch ' + f.read_text())\n")
    rt = V.run_cand(n, "w2-fast", {"input"}, 1, lv_of(n))
    r = next(iter(rt["results"].values()))
    check(r["rc"] == 0 and out.read_bytes() == b"batch hello\n"
          and not [p.name for p in out.parent.iterdir() if p.name.startswith(f".{name}.")],
          f"run --batch: output copied into place, no temp files ({out.read_bytes()!r})")
    update_level(n, batch=False)

    cpu = os.cpu_count() or 4
    env = V._env(n, 8)
    check(all(env[k] == str(max(1, cpu // 8)) for k in V.THREAD_VARS) and V._env(n)["OMP_NUM_THREADS"] == str(cpu),
          f"env: thread caps = cores / concurrent solvers ({env['OMP_NUM_THREADS']} for 8 of {cpu})")
    check(env["HF_HUB_OFFLINE"] == "1" and env["TRANSFORMERS_OFFLINE"] == "1", "env: models load offline (HF_HUB_OFFLINE=1)")
    pe = V.pane_env()
    check(pe["OMP_NUM_THREADS"] == str(max(1, cpu // V.PANE_SHARE)) and pe["HF_HUB_OFFLINE"] == "1",
          f"env: pane_env() for team.py / burst.py ({pe['OMP_NUM_THREADS']} threads, offline)")


def main() -> int:
    test_timeout()
    test_dispatch_guard()
    test_platform_value()
    test_probes()
    test_threshold_gate()
    test_atomic_outputs()
    print(f"\nlevel flow: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_FLOW_TMP"], ignore_errors=True)
    sys.exit(rc)
