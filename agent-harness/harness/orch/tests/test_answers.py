"""level.json answers: "many" (construct-a-solution levels) through the real gates (temp levels dir; real solver runs).

    .venv/bin/python -m harness.orch.tests.test_answers    (also a step of ./ccc selftest --offline)

Toy level "output ANY two numbers of the list that sum to the target". tests/check.py validates and prints SCORE=
(the smaller first number scores higher). Covers: unique (default) still needs the exact example; many: a different but
valid example output passes Gate A, an invalid one fails with check.py's reason; two different valid candidates →
SUBMIT-READY (no DISAGREE), best SCORE preferred; no check.py → WAIT (autopilot never submits); generated cases are
validated by check.py (brute.py not used); `pack best` takes per file any check.py-valid output, best SCORE first;
brief.md `answers: many …` parses.
"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile
import time

if __name__ == "__main__" and not os.environ.get("CCC_TEST_ANS_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-ans-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_ANS_TMP=tmp, CCC_NO_HERDR="1", CCC_CDP_PORT="9389")
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_answers"])

from harness.orch import pack, level  # noqa: E402
from harness.orch import verify as V  # noqa: E402
from harness.orch.common import level_dir, now_iso, read_json, update_level, write_json  # noqa: E402

FAILS: list[str] = []
N = 5
CHECK = '''import sys
target, *nums = [int(x) for x in open(sys.argv[1]).read().split()]
try:
    a, b = [int(x) for x in open(sys.argv[2]).read().split()]
except ValueError:
    print("need exactly two integers"); sys.exit(1)
pool = list(nums)
for x in (a, b):
    if x not in pool:
        print(f"{x} is not in the list"); sys.exit(1)
    pool.remove(x)
if a + b != target:
    print(f"{a}+{b} != {target}"); sys.exit(1)
print(f"ok SCORE={100 - min(a, b)}")
'''
# solve.py variants: smallest-first pair, largest-first pair, a wrong pair, one that is valid on file 1 only
SOLVERS = {
    "w2-fast": "lo",
    "w3-model": "hi",
    "w4-detective.bad": "bad",
    "w1-forensics.half": "half",
}
SOLVE = '''import sys
target, *nums = [int(x) for x in open(sys.argv[1]).read().split()]
pairs = sorted((min(a, b), max(a, b)) for i, a in enumerate(nums) for b in nums[i + 1:] if a + b == target)
how = {how!r}
if how == "lo":
    a, b = pairs[0]
elif how == "hi":
    a, b = pairs[-1]
elif how == "bad":
    a, b = nums[0], nums[1] + 1
else:
    a, b = pairs[0] if "file1" in open(sys.argv[1]).read() or len(nums) == 6 else (nums[0], nums[0])
print(a, b)
'''


def check(cond, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return bool(cond)


def setup() -> None:
    L = level_dir(N)
    for d in ("in", "expected", "tests"):
        (L / d).mkdir(parents=True, exist_ok=True)
    (L / "in" / "in_level-5_0-example.txt").write_text("10\n1 9 3 7 5\n")
    (L / "expected" / "out_level-5_0-example.txt").write_text("3 7\n")  # one valid answer; 1 9 is valid too
    (L / "in" / "in_level-5_1-a.txt").write_text("12\n2 10 4 8 5 7\n")
    (L / "in" / "in_level-5_2-b.txt").write_text("20\n1 19 5 15 9 11 2\n")
    write_json(L / "level.json", {
        "level": N, "mode": "EXACT", "detected_at": now_iso(),
        "examples": [["in/in_level-5_0-example.txt", "expected/out_level-5_0-example.txt"]],
        "inputs": ["in/in_level-5_1-a.txt", "in/in_level-5_2-b.txt"],
        "upload": {"in/in_level-5_1-a.txt": {"name": "out_level-5_1-a.txt", "file_id": "1-a"},
                   "in/in_level-5_2-b.txt": {"name": "out_level-5_2-b.txt", "file_id": "2-b"}}})
    for c, how in SOLVERS.items():
        (L / "cand" / c).mkdir(parents=True)
        (L / "cand" / c / "solve.py").write_text(SOLVE.format(how=how))


def rows_by_cand(rep: dict) -> dict:
    return {r["cand"]: r for r in rep["cands"]}


def verify() -> dict:
    with contextlib.redirect_stdout(io.StringIO()):
        return V.verify_level(N, quiet=True)


def main() -> int:
    setup()
    L = level_dir(N)
    rep = verify()
    r = rows_by_cand(rep)
    check(r["w3-model"]["example"] == "PASS" and r["w2-fast"]["example"] == "FAIL" and rep["verdict"] == "SUBMIT-READY"
          and rep["cand"] == "w3-model", "answers unique (default): the example must match exactly (w2-fast's valid 1 9 fails)")

    update_level(N, answers="many")
    rep = verify()
    r = rows_by_cand(rep)
    check(rep["verdict"] == "WAIT" and "no tests/check.py yet" in rep["note"] and r["w2-fast"]["example"] == "PASS",
          f"many, no check.py yet → WAIT ('{rep['note'][:60]}…'): format-only Gate A, nothing submittable")

    (L / "tests" / "check.py").write_text(CHECK)
    rep = verify()
    r = rows_by_cand(rep)
    ex_w2 = V.example_report(N, read_json(L / "level.json"), "w2-fast")
    check(r["w2-fast"]["example"] == "PASS" and ex_w2[0][2] == "valid (check.py)",
          "many: w2-fast's different but valid example output (1 9, expected 3 7) passes Gate A (valid (check.py))")
    check(r["w4-detective.bad"]["example"] == "FAIL"
          and any("check.py:" in x and "is not in the list" in x for x in r["w4-detective.bad"]["reasons"]),
          "many: an invalid example output fails Gate A with check.py's reason")
    check(rep["verdict"] == "SUBMIT-READY" and rep["cand"] == "w2-fast" and "2 valid candidate(s)" in rep["note"],
          f"many: two different valid candidates → SUBMIT-READY, not DISAGREE; best SCORE first ({rep['note'][:90]})")
    check(r["w2-fast"]["score_total"] > r["w3-model"]["score_total"], "SCORE totals from check.py (lo pairs score higher)")

    # pack best: per file any valid output, best SCORE first; w1-forensics.half is valid on 1-a only (gate FAIL)
    g_half = read_json(L / "verify" / "gate-w1-forensics.half.json")
    check(not g_half["pass"] and g_half["per_file"]["out_level-5_1-a.txt"].get("valid") is True
          and g_half["per_file"]["out_level-5_2-b.txt"].get("valid") is False,
          "gate per_file records check.py validity per input file")
    lv = read_json(L / "level.json")
    only_half = pack._pick_valid(N, lv, ["in/in_level-5_1-a.txt", "in/in_level-5_2-b.txt"], {"w1-forensics.half": g_half})
    check(set(only_half) == {"in/in_level-5_1-a.txt"},
          "pack best: a candidate failing its gate elsewhere still supplies the file it got valid")
    man = pack.pack(N, "best")
    src = {f["file_id"]: (f["source_cand"], f["metric"]) for f in man["files"]}
    check(man["gate_pass"] and src["2-b"][0] == "w2-fast" and src["2-b"][1] == 99 and src["1-a"][1] == 98
          and src["1-a"][0] in ("w2-fast", "w1-forensics.half"),
          f"pack best: per file the best-SCORE check.py-valid output (SCORE 98 / 99, not w3-model's 95 / 91) {src}")
    # pack best runs no solver: a candidate edited since its gate (stale) is left out, its outputs untouched
    sp, gp, op = L / "cand" / "w2-fast" / "solve.py", L / "verify" / "gate-w2-fast.json", L / "out" / "w2-fast" / "out_level-5_2-b.txt"
    out_before, gate_before = op.read_bytes(), gp.read_bytes()
    sp.write_text(SOLVE.format(how="hi"))
    os.utime(sp, (time.time() + 5, time.time() + 5))
    man = pack.pack(N, "best")
    src = {f["file_id"]: f["source_cand"] for f in man["files"]}
    check(src["2-b"] != "w2-fast" and op.read_bytes() == out_before and gp.read_bytes() == gate_before,
          f"pack best: a stale candidate (code edited after its gate) is skipped, not re-run inside pack {src}")
    sp.write_text(SOLVE.format(how="lo"))
    os.utime(sp, (time.time() + 10, time.time() + 10))

    # generated cases: validated by check.py, brute.py ignored
    (L / "tests" / "cases").mkdir(parents=True)
    (L / "tests" / "cases" / "c1.in").write_text("8\n1 7 3 5\n")
    (L / "tests" / "cases" / "c1.ans").write_text("3 5\n")  # brute's answer differs from w2-fast's 1 7: irrelevant
    (L / "tests" / "brute.py").write_text("raise SystemExit('brute must not run for answers: many')\n")
    rep = verify()
    r = rows_by_cand(rep)
    check(r["w2-fast"]["oracle"] == "1/1 valid" and not r["w2-fast"]["oracle_fail"] and r["w4-detective.bad"]["oracle_fail"],
          f"cases: check.py validates each one, brute's answer is not compared ({r['w2-fast']['oracle']})")

    check(level.parse_brief("mode: EXACT\nanswers: many (any valid route)\n").get("answers") == "many"
          and level.parse_brief("answers: unique\n").get("answers") == "unique", "brief.md answers: many|unique parses")
    print(f"\nanswers: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_ANS_TMP"], ignore_errors=True)
    sys.exit(rc)
