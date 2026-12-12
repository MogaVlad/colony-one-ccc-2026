"""Solver memory caps with real systemd --user scopes (temp run/levels dirs; tiny caps, safe for the machine).

    .venv/bin/python -m harness.orch.tests.test_mem      (also a step of ./ccc selftest --offline; SKIP without systemd)

solver_mem = 256M, swap 0: a solve.py allocating 600 MB is OOM-killed inside its own ccc-solve-* scope and reported as
"killed: memory cap 256M" by `./ccc run` and the gate (not a crash, not a hang); a normal solver in the same run is
fine and really ran inside a ccc-solve scope; a timeout stays a timeout; final's smoke run reports the cap too.
"""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import sys
import tempfile

if __name__ == "__main__" and not os.environ.get("CCC_TEST_MEM_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-mem-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_MEM_TMP=tmp, CCC_NO_HERDR="1", CCC_LIMIT_SOLVER_MEM="256M", CCC_LIMIT_SWAP_MAX="0")
    os.environ.pop("CCC_NO_SYSTEMD", None)
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_mem"])

from harness.orch import sysd  # noqa: E402
from harness.orch import verify as V  # noqa: E402
from harness.orch.common import level_dir, now_iso, read_json, write_json  # noqa: E402

FAILS: list[str] = []
HOG = "import sys\ns = b'x' * (600 * 2**20)\nprint(len(s))\n"
OK = ("import sys\nsys.stderr.write(open('/proc/self/cgroup').read())\n"
      "print(open(sys.argv[1]).read().strip().upper())\n")
SLOW = "import time\ntime.sleep(5)\n"


def check(cond: bool, what: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def main() -> int:
    if not sysd.scope_ok():
        print("SKIP  systemd-run --user --scope not available here")
        print("\nmem caps: all PASS (skipped)")
        return 0
    n = 2
    L = level_dir(n)
    for d in ("in", "expected"):
        (L / d).mkdir(parents=True, exist_ok=True)
    (L / "in" / "in_level-2_0-example.txt").write_text("abc\n")
    (L / "expected" / "out_level-2_0-example.txt").write_text("ABC\n")
    (L / "in" / "in_level-2_1-a.txt").write_text("xyz\n")
    write_json(L / "level.json", {"level": n, "mode": "EXACT", "detected_at": now_iso(),
                                  "examples": [["in/in_level-2_0-example.txt", "expected/out_level-2_0-example.txt"]],
                                  "inputs": ["in/in_level-2_1-a.txt"],
                                  "upload": {"in/in_level-2_1-a.txt": {"name": "out_level-2_1-a.txt", "file_id": "1-a"}}})
    for c, code in (("w2-fast", OK), ("w3-model.brute", HOG), ("w4-detective.slow", SLOW)):
        (L / "cand" / c).mkdir(parents=True)
        (L / "cand" / c / "solve.py").write_text(code)
    (L / "cand" / "w4-detective.slow" / "timeout.txt").write_text("1")

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = V.cmd_run(n, "w3-model.brute", "all", 1)
    out = buf.getvalue()
    print("    " + out.strip().replace("\n", "\n    "))
    rt = V.load_runtime(n, "w3-model.brute")
    r = rt["results"]["in/in_level-2_1-a.txt"]
    check(rc == 1 and r["oom"] and r["mem_cap"] == "256M" and r["rc"] in (137, -9) and not r["timeout"]
          and "OOM" in out and "killed: memory cap 256M" in out,
          f"run: a 600 MB solver under solver_mem 256M → 'killed: memory cap 256M' (rc {r['rc']}, not a timeout)")
    g = V.evaluate(n, read_json(L / "level.json"), "w3-model.brute")
    check(not g["gate_pass"] and any("killed: memory cap 256M" in x for x in g["reasons"]),
          f"gate: the reason says killed: memory cap ({[x for x in g['reasons'] if 'memory' in x][:1]})")

    with contextlib.redirect_stdout(io.StringIO()):
        rc = V.cmd_run(n, "w2-fast", "all", 1)
    rt = V.load_runtime(n, "w2-fast")
    err = (V.out_dir(n, "w2-fast") / "stderr" / "out_level-2_1-a.txt.txt").read_text()
    check(rc == 0 and all(not x["oom"] and x["rc"] == 0 for x in rt["results"].values())
          and "/ccc-solve-solve-" in err and (V.out_dir(n, "w2-fast") / "out_level-2_1-a.txt").read_text() == "XYZ\n",
          f"run: a normal solver passes, inside its own scope ({err.strip().rsplit('/', 1)[-1][:40]})")

    with contextlib.redirect_stdout(io.StringIO()):
        V.cmd_run(n, "w4-detective.slow", "all", 1)
    r = V.load_runtime(n, "w4-detective.slow")["results"]["in/in_level-2_1-a.txt"]
    check(r["timeout"] and not r["oom"], "run: a timeout stays a timeout (not reported as a memory kill)")

    from harness.orch import pack
    (L / "cand" / "w2-fast" / "solve.py").write_text(HOG)
    sm = pack.smoke_final(n, read_json(L / "level.json"), L / "cand" / "w2-fast", "w2-fast")
    check(not sm["ok"] and any("killed: memory cap 256M" in x for x in sm["problems"]),
          "final smoke: an OOM-killed final/solve.py is reported as killed: memory cap")
    # a pool worker OOM-killed while the solver itself recovers and writes complete output: not an OOM
    (L / "cand" / "w5-judge.pool").mkdir(parents=True)
    (L / "cand" / "w5-judge.pool" / "solve.py").write_text(
        "import subprocess, sys\n"
        "r = subprocess.run([sys.executable, '-c', \"s = b'x' * (600 * 2**20)\"])\n"
        "print(open(sys.argv[1]).read().strip().upper())\n")
    with contextlib.redirect_stdout(io.StringIO()):
        rc = V.cmd_run(n, "w5-judge.pool", "all", 1)
    rr = V.load_runtime(n, "w5-judge.pool")["results"]["in/in_level-2_1-a.txt"]
    check(rc == 0 and rr["rc"] == 0 and not rr["oom"], "a killed pool worker, solver exits 0 with full output → not OOM")
    # staleness: a .cpp edit or a rebuilt binary changes the code stamp (./ccc run re-runs)
    cd = L / "cand" / "w2-fast"
    m0 = V.code_mtime(cd)
    import time as _t
    _t.sleep(0.02)
    (cd / "solve.cpp").write_text("int main(){}\n")
    m1 = V.code_mtime(cd)
    _t.sleep(0.02)
    (cd / "solve_bin").write_bytes(b"\x7fELF")
    m2 = V.code_mtime(cd)
    _t.sleep(0.02)
    (cd / "notes.txt").write_text("x")
    check(m1 > m0 and m2 > m1 and V.code_mtime(cd) == m2, "code stamp: .cpp and solve_bin count, a notes.txt does not")
    check(sysd.parallel_cap() >= 1 and sysd.to_bytes("3G") == 3 * 2**30 and sysd.to_bytes("512M") == 512 * 2**20,
          f"parallel solvers capped by MemAvailable / solver_mem ({sysd.parallel_cap()} now)")
    # an orphaned solver (its caller was killed) dies with its scope's RuntimeMaxSec, not never
    import subprocess as _sp
    argv, _ = sysd.solver_argv(["sleep", "30"], "rtmax-test", runtime_s=2)
    t0 = _t.monotonic()
    rr = _sp.run(argv, capture_output=True, timeout=40)
    took = _t.monotonic() - t0
    check("RuntimeMaxSec=2" in argv and took < 15 and rr.returncode != 0 and "RuntimeMaxSec" not in
          " ".join(sysd.solver_argv(["true"], "x")[0]),
          f"solver scope RuntimeMaxSec: a 30 s solver capped at 2 s ends after {took:.1f}s (rc {rr.returncode}); "
          "no cap unless asked")
    print(f"\nmem caps: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_MEM_TMP"], ignore_errors=True)
    sys.exit(rc)
