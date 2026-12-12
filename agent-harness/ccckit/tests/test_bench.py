"""ccckit.bench in a temp levels dir: variants × files × seeds scored by check.py, invalid runs, pool drops only on
strict improvements over the best known.    .venv/bin/python -m ccckit.tests.test_bench"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

FAILS: list[str] = []


def check(cond, what: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-test-bench-"))
    os.environ["CCC_LEVELS_DIR"] = str(tmp / "levels")
    from ccckit import bench as Bn
    try:
        L = tmp / "levels" / "l7"
        (L / "in").mkdir(parents=True)
        (L / "tests").mkdir()
        for fid in ("1-a", "2-b"):
            (L / "in" / f"in_level-7_{fid}.txt").write_text("x\n")
        (L / "level.json").write_text(json.dumps({"level": 7, "mode": "OPTIMIZE", "score_dir": "min", "inputs": [
            "in/in_level-7_1-a.txt", "in/in_level-7_2-b.txt"]}))
        (L / "tests" / "check.py").write_text('import sys\nout = open(sys.argv[2]).read()\nif "BAD" in out:\n'
                                              '    print("invalid"); sys.exit(1)\nprint(f"SCORE={sum(int(x) for x in out.split())}")\n')
        V = tmp / "v"
        V.mkdir()
        (V / "a.py").write_text("print(5)\n")
        (V / "b.py").write_text("import os\nprint(int(os.environ['CCC_SEED']) % 3 + 1)\n")
        (V / "bad.py").write_text("print('BAD')\n")
        res = Bn.bench(7, [str(V / "a.py"), str(V / "b.py"), str(V / "bad.py")], seeds="1-3", tl=5, par=4, pool="x9")
        drops = {d["file_id"]: d for d in res["drops"]}
        p = L / "pool" / "x9" / "out_level-7_1-a.txt"
        check(set(drops) == {"1-a", "2-b"} and drops["1-a"]["score"] == 1.0 and drops["1-a"]["variant"] == "b.py"
              and drops["1-a"]["seed"] == 3 and p.read_text().strip() == "1"
              and sum(1 for r in res["results"] if r["v"] == 2 and not r["valid"]) == 6,
              "bench: best over seeds per file (b.py seed 3 → 1), invalid runs counted, drops into pool/x9/")
        (L / "pool" / "index.json").write_text(json.dumps({"x8/out_level-7_1-a.txt": {"name": "out_level-7_1-a.txt",
                                                                                      "valid": True, "score": 1.0}}))
        p.unlink()
        res = Bn.bench(7, [str(V / "b.py")], seeds="1-3", tl=5, par=2, pool="x9", quiet=True)
        check([d["file_id"] for d in res["drops"]] == ["2-b"] and not p.exists(),
              "bench: no drop when only equal to the best known (1-a = 1 in the pool index)")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nbench: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
