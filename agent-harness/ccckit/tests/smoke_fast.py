"""Smoke test for the speed tools: ccckit.native through ./ccc run in a temp level, ccckit.par on 500 synthetic cases,
ccckit.search. .venv/bin/python ccckit/tests/smoke_fast.py  ->  SMOKE_FAST OK (about 30 s)."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
import numpy as np  # noqa: E402

from ccckit import native, par, search as S  # noqa: E402

T = Path(tempfile.mkdtemp(prefix="ccckit-fast-"))
rng = np.random.default_rng(0)


def gen(n_cases, n):
    cases = [rng.integers(-1000, 1001, size=int(rng.integers(1, n + 1))) for _ in range(n_cases)]
    text = f"{n_cases}\n" + "".join(f"{len(c)}\n{' '.join(map(str, c.tolist()))}\n" for c in cases)
    return cases, text


def ref_case(c):
    """Python reference: max subarray sum (Kadane), positives, mean with 3 decimals."""
    best = cur = int(c[0])
    for x in c[1:].tolist():
        cur = max(x, cur + x)
        best = max(best, cur)
    return f"{best} {int((c > 0).sum())} {int(c.sum()) / len(c):.3f}\n"


KADANE = """    ll best = c.v[0], cur = c.v[0], pos = c.v[0] > 0, sum = c.v[0];
    for (size_t k = 1; k < c.v.size(); ++k) {
        cur = max(c.v[k], cur + c.v[k]); best = max(best, cur); pos += c.v[k] > 0; sum += c.v[k];
    }
    out.prec = 3;
    out << best << ' ' << pos + BUMP << ' ' << (double)sum / (double)c.v.size() << '\\n';
"""
PLACEHOLDER = """    ll sum = 0;                           // TODO: the algorithm
    for (ll x : c.v) sum += x;
    out << (ll)c.v.size() << ' ' << sum << '\\n';
"""


PAR_CAND = '''import sys
import numpy as np
from ccckit.par import map_cases


def ref_case(c):
    print("debug from a worker: must not reach the output", flush=True)
    best = cur = int(c[0])
    for x in c[1:].tolist():
        cur = max(x, cur + x)
        best = max(best, cur)
    return f"{best} {int((c > 0).sum())} {int(c.sum()) / len(c):.3f}\\n"


def solve(text):
    tok, p, cases = text.split(), 1, []
    for _ in range(int(tok[0])):
        n = int(tok[p])
        cases.append(np.array(tok[p + 1:p + 1 + n], dtype=np.int64))
        p += 1 + n
    return "".join(map_cases(ref_case, cases, timeout=60))


if __name__ == "__main__":
    sys.stdout.write(solve(open(sys.argv[1]).read()))
'''


def ccc(*args, env):
    r = subprocess.run([str(ROOT / "ccc"), *args], capture_output=True, text=True, env=env, timeout=600)
    return r.returncode, r.stdout + r.stderr


def test_native():
    if not shutil.which(native.CXX):
        print(f"SKIP native: {native.CXX} not installed")
        return
    L = T / "levels" / "l1"
    (L / "in").mkdir(parents=True)
    (L / "expected").mkdir()
    ex_cases, ex_text = gen(6, 12)
    (L / "in" / "level1_example.in").write_text(ex_text)
    (L / "expected" / "level1_example.out").write_text("".join(ref_case(c) for c in ex_cases))
    big_cases, big_text = gen(500, 5000)
    (L / "in" / "level1_1.in").write_text(big_text)
    (L / "level.json").write_text('{"level": 1, "mode": "EXACT"}\n')
    env = {**os.environ, "CCC_LEVELS_DIR": str(T / "levels"), "CCC_RUN_DIR": str(T / "run")}

    # map_cases on the 500 big cases = the expected output (and Python's time for comparison)
    t = time.time()
    want = "".join(par.map_cases(ref_case, big_cases, progress=False))
    t_par = time.time() - t
    t = time.time()
    seq = [ref_case(c) for c in big_cases[:50]]
    t_seq = (time.time() - t) * 10
    assert "".join(seq) == want[:len("".join(seq))]
    print(f"python reference: sequential ~{t_seq:.1f}s, map_cases {t_par:.1f}s "
          f"({par.last_stats['workers_max']} workers)")

    C = L / "cand" / "t-native"
    rc = subprocess.run([sys.executable, "-m", "ccckit.native", "init", str(C)], cwd=ROOT, capture_output=True,
                        text=True)
    assert rc.returncode == 0 and (C / "solve.cpp").exists() and (C / "solve.py").exists(), rc.stdout + rc.stderr
    src = (C / "solve.cpp").read_text()
    assert PLACEHOLDER in src
    (C / "solve.cpp").write_text(src.replace(PLACEHOLDER, KADANE.replace("BUMP", "0")))
    t = time.time()
    b = native.build(C / "solve.cpp")
    print(f"build {time.time() - t:.1f}s -> {b.name}")
    t = time.time()
    rc, out = ccc("run", "1", "t-native", env=env)
    print(out.strip())
    assert rc == 0 and "example level1_example.in: PASS" in out, out
    got = (L / "out" / "t-native" / "level1_1.out").read_text()
    assert got == want, "native output differs from the Python reference"
    print(f"./ccc run (example + 500 cases x <=5000): {time.time() - t:.1f}s, output == Python reference")

    # a Python candidate with map_cases inside ./ccc run's memory-capped solver scope
    P = L / "cand" / "t-par"
    P.mkdir(parents=True)
    (P / "solve.py").write_text(PAR_CAND)
    t = time.time()
    rc, out = ccc("run", "1", "t-par", env=env)
    assert rc == 0 and "example level1_example.in: PASS" in out, out
    assert (L / "out" / "t-par" / "level1_1.out").read_text() == want, "map_cases candidate output differs"
    err = (L / "out" / "t-par" / "stderr" / "level1_1.out.txt").read_text()
    summary = next(ln for ln in err.splitlines() if ln.startswith("[par] 500 cases"))
    assert "debug from a worker" in err, err[-500:]
    print(f"./ccc run t-par (map_cases, 500 cases): {time.time() - t:.1f}s, output == reference, worker prints went "
          f"to stderr; {summary}")

    # editing solve.cpp + build re-runs (build touches solve.py; ./ccc run only watches .py files)
    (C / "solve.cpp").write_text(src.replace(PLACEHOLDER, KADANE.replace("BUMP", "1")))
    native.build(C / "solve.cpp", quiet=True)
    rc, out = ccc("run", "1", "t-native", env=env)
    assert rc != 0 and "FAIL" in out and (L / "out" / "t-native" / "level1_1.out").read_text() != want, out
    (C / "solve.cpp").write_text(src.replace(PLACEHOLDER, KADANE.replace("BUMP", "0")))
    assert native.build(C / "solve.cpp", quiet=True) and native.is_fresh(C / "solve.cpp")
    # missing binary: the wrapper builds it inside the temp copy
    (C / "solve_bin").unlink()
    (C / "solve.py").touch()
    rc, out = ccc("run", "1", "t-native", env=env)
    assert rc == 0 and (L / "out" / "t-native" / "level1_1.out").read_text() == want, out
    print("rebuild-on-edit and build-on-missing-binary through ./ccc run: ok")

    # compile errors are readable; the old binary stays
    native.build(C / "solve.cpp", quiet=True)
    (C / "solve.cpp").write_text(src.replace(PLACEHOLDER, "    oops;\n"))
    try:
        native.build(C / "solve.cpp")
        raise AssertionError("broken source built")
    except native.BuildError as exc:
        msg = str(exc)
        assert "solve.cpp:" in msg and "error" in msg and "(1 error(s))" in msg, msg
        print("compile error report:", next(ln for ln in msg.splitlines() if "error:" in ln).strip())
    (C / "solve.cpp").write_text(src.replace(PLACEHOLDER, KADANE.replace("BUMP", "0")))

    # solve(text) for importers, --batch, sanitizer build
    sys.path.insert(0, str(C))
    import solve as wrapper  # noqa: E402
    assert wrapper.solve(ex_text) == (L / "expected" / "level1_example.out").read_text()
    bo = T / "batch-out"
    r = subprocess.run([sys.executable, str(C / "solve.py"), "--batch", str(L / "in"), str(bo)],
                       env={**env, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True)
    assert r.returncode == 0 and (bo / "level1_1.in").read_text() == want, r.stderr
    t = time.time()
    sb = native.build(C / "solve.cpp", san=True, quiet=True)
    r = subprocess.run([str(sb), str(L / "in" / "level1_example.in")], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == (L / "expected" / "level1_example.out").read_text(), r.stderr
    print(f"solve(text), --batch, --san build+run ({time.time() - t:.1f}s): ok")


def test_par():
    cases = [rng.integers(0, 1000, size=5000) for _ in range(500)]
    slow, bad, die = {7, 123}, {42}, {300}

    def fn(i):
        if i in slow:
            time.sleep(60)
        if i in bad:
            raise ValueError("bad case")
        if i in die:
            os._exit(3)
        c = cases[i]
        return i, int(np.sort(c)[::7].sum())

    print("map_cases: the case 42 traceback and 'case 300: worker died' below are on purpose")
    t = time.time()
    out = par.map_cases(fn, range(500), timeout=2, fallback=lambda i: ("fallback", i), progress=False)
    st = par.last_stats
    for i, r in enumerate(out):
        assert r == ("fallback", i) if i in slow | bad | die else r == (i, int(np.sort(cases[i])[::7].sum())), (i, r)
    assert (st["timeout"], st["error"], st["crash"], st["fallback"]) == (2, 1, 1, 4), st
    assert time.time() - t < 10
    print(f"map_cases 500 cases: order kept, 2 timeouts + 1 error + 1 crash -> fallback, {st['secs']}s, "
          f"{st['workers_max']} workers, cap {st['cap_mb']} MB ({st['cap_why']})")

    def search(i, deadline):
        best, k = 10 ** 9, 0
        while time.monotonic() < deadline:
            k += 1
            v = (i * 7919 + k * 104729) % 1000 + 1000 // k
            if v < best:
                best = v
                yield best

    t = time.time()
    res = par.anytime(search, list(range(100)), deadline_s=3, progress=False)
    assert len(res) == 100 and all(isinstance(r, int) for r in res) and time.time() - t < 3.6, (res, time.time() - t)
    print(f"anytime 100 cases, deadline 3 s: {time.time() - t:.2f}s, all answered")

    def heavy(i):  # 300 MB per case under a 1 GB cap: the pool must shrink instead of hitting the cap
        a = np.ones((300 << 20) // 8)
        time.sleep(0.3)
        return i + int(a[0])

    os.environ["CCC_LIMIT_SOLVER_MEM"] = "1G"
    try:
        cap, why, cg = par.mem_limit()
        out = par.map_cases(heavy, range(12), progress=False)
        st = par.last_stats
        assert out == [i + 1 for i in range(12)], out
        if cg is None:  # no tighter cgroup cap here: the 1G budget applies
            assert st["workers_max"] <= 3 and st["est_mb"] >= 290, st
        print(f"memory budget: 12 x 300 MB cases under a {cap >> 20} MB cap -> up to {st['workers_max']} workers "
              f"(~{st['est_mb']} MB each measured), {st['mem_kill']} guard kills, {st['retried']} retried")
    finally:
        del os.environ["CCC_LIMIT_SOLVER_MEM"]


def test_search():
    pas = rng.random((200, 300)) > 0.3
    pas[0, 0] = True
    d = S.grid_bfs(pas, [(0, 0)])
    far = np.unravel_index(np.argmax(d), d.shape)
    p = S.grid_path(d, far)
    assert len(p) == d[far] + 1 and p[0] == (0, 0)
    cost = np.where(pas, 1.0, np.inf)
    c, path = S.grid_astar(cost, (0, 0), far)
    assert c == d[far] and len(path) == len(p)
    goal = (1, 2, 3, 4, 5, 6, 7, 8, 0)

    def nbrs(s):
        z = s.index(0)
        r, c = divmod(z, 3)
        for a, b, mv in ((-1, 0, "U"), (1, 0, "D"), (0, -1, "L"), (0, 1, "R")):
            if 0 <= r + a < 3 and 0 <= c + b < 3:
                lst, j = list(s), (r + a) * 3 + c + b
                lst[z], lst[j] = lst[j], lst[z]
                yield tuple(lst), 1, mv

    def h(s):
        return sum(abs(i // 3 - (v - 1) // 3) + abs(i % 3 - (v - 1) % 3) for i, v in enumerate(s) if v)

    r = S.astar((8, 6, 7, 2, 5, 4, 3, 0, 1), nbrs, h, lambda s: s == goal, moves=True)
    assert r.found and r.cost == 31 and len(r.moves) == 31, r
    r = S.bfs((8, 6, 7, 2, 5, 4, 3, 0, 1), lambda s: (t for t, _, _ in nbrs(s)), lambda s: s == goal, max_states=5000)
    assert r.reason == "max_states" and not r.found, r
    vals = rng.integers(0, 100, (30, 3))
    r = S.beam((), lambda s: [s + (k,) for k in range(3)] if len(s) < 30 else [],
               lambda s: sum(vals[i, k] for i, k in enumerate(s)), width=4, maximize=True)
    assert r.cost == vals.max(1).sum(), r
    os.environ["CCC_LIMIT_SOLVER_MEM"] = "1G"
    try:  # unbounded state space with fat states: stops on its own (memory or the derived state cap)
        r = S.bfs(0, lambda s: (s * 2 + 1, s * 2 + 2), key=lambda s: (s, "x" * 200), max_states=10 ** 9)
        assert r.reason == "memory", r
    finally:
        del os.environ["CCC_LIMIT_SOLVER_MEM"]
    B = S.BitSet(10 ** 9)
    assert B.add(123456789) and 123456789 in B and not B.add(123456789)
    P = S.Packer((200, 300, 4))
    assert P.unpack(P.pack((5, 7, 3))) == (5, 7, 3)
    print(f"search: grid_bfs/grid_path/grid_astar agree, A* 8-puzzle 31 moves, caps stop BFS (max_states, memory "
          f"after {r.stored} states), beam optimal, BitSet(1e9) {len(B.b) >> 20} MB")


if __name__ == "__main__":
    t0 = time.time()
    try:
        test_par()
        test_search()
        test_native()
    finally:
        shutil.rmtree(T, ignore_errors=True)
    print(f"SMOKE_FAST OK ({time.time() - t0:.0f}s)")
