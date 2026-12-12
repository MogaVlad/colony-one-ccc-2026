"""C++ fast path for a candidate, for when Python is too slow (live Spaceship L7: 500 cases x 5000 asteroids per file,
Python planners took 3-4 min per file and left 42/500 cases unsolved).

    .venv/bin/python -m ccckit.native init levels/lN/cand/<you>/ [--from levels/l<N-1>/final/solve.cpp]
    .venv/bin/python -m ccckit.native build levels/lN/cand/<you>/solve.cpp [--san]
    ./ccc run N <you>

init writes solve.cpp (fast whole-file reader, buffered writer, per-case loop over all cores, timer) and solve.py, a
wrapper that execs solve_bin (next to itself) on the input path. It never overwrites existing files.
build runs g++ -O2 -march=native -std=c++20 -pthread into solve_bin inside the cand dir (./ccc run executes a temp copy
of the cand dir, so the binary must live there). It is skipped when solve_bin.key matches: sha1 of the dir's
.cpp/.h sources, the flags and the g++ version. A rebuild touches solve.py, because ./ccc run re-runs only when a .py file
changed. Errors come out as `solve.cpp:LINE:COL: error: …` (first 30 lines) with exit code 1.
--san builds solve_bin_san (-O1 -g, AddressSanitizer + UBSan) for crashes: `levels/lN/cand/<you>/solve_bin_san in.txt`.
If solve_bin is missing or stale at run time (solve.cpp edited without build, final/ without the binary), the wrapper
builds it first (needs g++; a lock keeps parallel runs from compiling twice).
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

CXX = os.environ.get("CXX", "g++")
FLAGS = ["-O2", "-march=native", "-std=c++20", "-pthread"]
SAN_FLAGS = ["-O1", "-g", "-std=c++20", "-pthread", "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
             "-D_GLIBCXX_ASSERTIONS"]
SOURCES = (".cpp", ".cc", ".cxx", ".h", ".hpp")
MAX_ERR_LINES = 30


class BuildError(RuntimeError):
    pass


def binary_for(src: Path, san: bool = False) -> Path:
    """solve.cpp -> solve_bin (other.cpp -> other_bin); the sanitizer build gets a _san suffix."""
    src = Path(src)
    return src.with_name((src.stem + "_bin") + ("_san" if san else ""))


def _cxx_version() -> str:
    try:
        r = subprocess.run([CXX, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(f"{CXX} not found ({exc}); install build-essential or set CXX") from exc
    return (r.stdout.splitlines() or ["?"])[0]


def build_key(src: Path, flags: list[str]) -> str:
    """sha1 of the compiler version, the flags and every C++ source/header next to src (headers are #included)."""
    src = Path(src)
    h = hashlib.sha1(("\0".join([_cxx_version(), *flags]) + "\0").encode())
    for p in sorted(src.parent.iterdir()):
        if p.is_file() and p.suffix in SOURCES:
            h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()


def is_fresh(src: Path, san: bool = False) -> bool:
    b = binary_for(src, san)
    key = b.with_name(b.name + ".key")
    try:
        return os.access(b, os.X_OK) and key.read_text().strip() == build_key(src, SAN_FLAGS if san else FLAGS)
    except OSError:
        return False


def _errors(text: str) -> str:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    first = next((i for i, ln in enumerate(lines) if ": error" in ln or ": fatal error" in ln), 0)
    keep = lines[max(0, first - 2):][:MAX_ERR_LINES]
    more = len(lines) - max(0, first - 2) - len(keep)
    n_err = sum(": error" in ln or ": fatal error" in ln for ln in lines)
    return "\n".join(keep) + (f"\n… {more} more lines" if more > 0 else "") + f"\n({n_err} error(s))"


def build(src: str | Path, san: bool = False, quiet: bool = False) -> Path:
    """Compile src into its binary next to it; returns the binary. No-op when the key matches. Raises BuildError."""
    src = Path(src).resolve()
    if src.is_dir():
        src = src / "solve.cpp"
    if not src.is_file():
        raise BuildError(f"no C++ source {src} (python -m ccckit.native init {src.parent} writes a template)")
    flags = SAN_FLAGS if san else FLAGS
    b = binary_for(src, san)
    key = build_key(src, flags)
    keyf = b.with_name(b.name + ".key")
    try:
        if os.access(b, os.X_OK) and keyf.read_text().strip() == key:
            if not quiet:
                print(f"native: {b.name} up to date ({src.name} unchanged)", file=sys.stderr)
            return b
    except OSError:
        pass
    tmp = b.with_name(f".{b.name}.{os.getpid()}.tmp")
    cmd = [CXX, *flags, "-fdiagnostics-color=never", "-o", tmp.name, src.name]
    try:
        r = subprocess.run(cmd, cwd=src.parent, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
        tmp.unlink(missing_ok=True)
        raise BuildError(f"{' '.join(cmd)}: compiler timed out after 600 s") from exc
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise BuildError(f"build FAILED: {' '.join(cmd)} (in {src.parent})\n" + _errors(r.stderr + r.stdout))
    os.replace(tmp, b)
    keyf.write_text(key + "\n")
    if not san:  # ./ccc run re-runs only when a .py file in the cand dir changed
        for py in (src.parent / "solve.py",):
            if py.exists():
                py.touch()
    if not quiet:
        warn = [ln for ln in r.stderr.splitlines() if "warning:" in ln]
        print(f"native: built {b} ({b.stat().st_size // 1024} KB; {' '.join(flags)})"
              + (f"; {len(warn)} warning(s), first: {warn[0].strip()}" if warn else ""), file=sys.stderr)
    return b


def ensure(src: str | Path) -> Path:
    """The binary for src, built first if missing or stale (file lock: parallel runs compile once)."""
    src = Path(src).resolve()
    b = binary_for(src)
    if is_fresh(src):
        return b
    if not src.exists():
        if os.access(b, os.X_OK):  # binary shipped without its source: run it as is
            return b
        raise BuildError(f"neither {b.name} nor {src.name} in {src.parent}")
    with open(src.parent / f".{b.name}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if not is_fresh(src):
            print(f"native: {b.name} missing or older than {src.name}: building it now "
                  f"(run `python -m ccckit.native build {src}` after each edit)", file=sys.stderr)
            build(src, quiet=True)
    return b


def run_text(src: str | Path, text: str, timeout: float | None = None) -> str:
    """Run the binary with `text` on stdin (no argv), return its stdout; RuntimeError with the stderr tail on failure."""
    b = ensure(src)
    r = subprocess.run([str(b)], input=text.encode(), capture_output=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{b.name} exited {r.returncode}: {r.stderr.decode(errors='replace')[-1500:]}")
    return r.stdout.decode()


def wrapper_main(src: str | Path, args: list[str]) -> int:
    """solve.py's entry point: `solve.py <input>` execs the binary (its stdout is the output);
    `solve.py --batch <in_dir> <out_dir>` runs it once per input file into out_dir/<input name>."""
    try:
        b = ensure(src)
    except BuildError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args[:1] == ["--batch"] and len(args) >= 3:
        out = Path(args[2])
        out.mkdir(parents=True, exist_ok=True)
        rc = 0
        for p in sorted(x for x in Path(args[1]).iterdir() if x.is_file()):
            with open(out / p.name, "wb") as f:
                r = subprocess.run([str(b), str(p)], stdout=f)
            rc = rc or r.returncode
        return rc
    sys.stdout.flush()
    os.execv(str(b), [str(b), *args])  # no Python in between: the binary writes straight into the output file


WRAPPER = '''"""Native candidate (ccckit.native): runs solve_bin, compiled from solve.cpp next to this file, on the input path.
Edit solve.cpp, then: .venv/bin/python -m ccckit.native build {rel}/solve.cpp   (also touches this file so ./ccc run
re-runs). A missing or stale solve_bin is built on the fly. As base.py of the next level: the source is solve.cpp in
the previous level's final/ dir."""
import sys
from pathlib import Path

from ccckit import native

SRC = Path(__file__).parent / "solve.cpp"


def solve(text: str) -> str:
    return native.run_text(SRC, text)


if __name__ == "__main__":
    sys.exit(native.wrapper_main(SRC, sys.argv[1:]))
'''

TEMPLATE = r'''// solve.cpp: native candidate (template from `python -m ccckit.native init`).
// Build: .venv/bin/python -m ccckit.native build {rel}/solve.cpp   then ./ccc run N <cand>
// Contract: argv[1] = input path (stdin when absent); the whole output on stdout; deterministic (seeded per case).
// Threads: CCC_THREADS (default: all cores). solve_case must only touch its own case (no shared mutable globals).
#include <bits/stdc++.h>
using namespace std;
using ll = long long;

// ---------------------------------------------------------------- input: whole file in memory, tokens on demand
struct Reader {
    vector<char> buf; size_t p = 0;
    explicit Reader(const char* path) {
        FILE* f = path ? fopen(path, "rb") : stdin;
        if (!f) { fprintf(stderr, "cannot open %s\n", path); exit(2); }
        char tmp[1 << 16]; size_t k;
        while ((k = fread(tmp, 1, sizeof tmp, f)) > 0) buf.insert(buf.end(), tmp, tmp + k);
        if (path) fclose(f);
        buf.push_back('\0');
    }
    void skip() { while (p + 1 < buf.size() && (unsigned char)buf[p] <= ' ') ++p; }
    bool eof() { skip(); return p + 1 >= buf.size(); }
    ll i64() {
        skip(); bool neg = buf[p] == '-'; if (neg || buf[p] == '+') ++p;
        ll v = 0; while (buf[p] >= '0' && buf[p] <= '9') v = v * 10 + (buf[p++] - '0');
        return neg ? -v : v;
    }
    int i32() { return (int)i64(); }
    double f64() {
        skip(); if (buf[p] == '+') ++p;
        double v = 0; auto r = from_chars(&buf[p], &buf.back(), v); p = r.ptr - buf.data(); return v;
    }
    string_view tok() { skip(); size_t s = p; while ((unsigned char)buf[p] > ' ') ++p; return {&buf[s], p - s}; }
    string_view line() {  // rest of the current line (without \r\n); call after the tokens before it
        if (p < buf.size() && buf[p] == '\n') ++p;
        size_t s = p; while (p + 1 < buf.size() && buf[p] != '\n') ++p;
        size_t e = p; if (e > s && buf[e - 1] == '\r') --e; if (p + 1 < buf.size()) ++p;
        return {&buf[s], e - s};
    }
};

// ---------------------------------------------------------------- output: one buffer per case, written in order
struct Out {
    string s; int prec = 6;  // digits after the point for doubles: match the example output
    Out& operator<<(string_view v) { s.append(v); return *this; }
    Out& operator<<(char c) { s.push_back(c); return *this; }
    template <class T> requires is_integral_v<T> Out& operator<<(T v) {
        char b[24]; auto r = to_chars(b, b + sizeof b, v); s.append(b, r.ptr); return *this;
    }
    Out& operator<<(double v) {
        char b[64]; auto r = to_chars(b, b + sizeof b, v, chars_format::fixed, prec); s.append(b, r.ptr); return *this;
    }
};

// ---------------------------------------------------------------- time + threads
struct Timer {
    chrono::steady_clock::time_point t0 = chrono::steady_clock::now();
    double s() const { return chrono::duration<double>(chrono::steady_clock::now() - t0).count(); }
};
static const Timer CLOCK;

static int n_threads(int n) {
    const char* e = getenv("CCC_THREADS");
    int t = e && atoi(e) > 0 ? atoi(e) : (int)max(1u, thread::hardware_concurrency());
    return max(1, min(t, n));
}

// f(i) for i in [0, n) on n_threads(n) threads, dynamic scheduling; progress on stderr every 5 s
template <class F> void par_for(int n, F&& f) {
    atomic<int> next{0}, done{0}; mutex mu; double last = CLOCK.s();
    auto work = [&] {
        for (int i; (i = next++) < n;) {
            f(i);
            int d = ++done;
            if (CLOCK.s() - last > 5) {
                lock_guard g(mu);
                if (CLOCK.s() - last > 5) { last = CLOCK.s(); fprintf(stderr, "[native] %d/%d cases, %.1fs\n", d, n, last); }
            }
        }
    };
    int t = n_threads(n);
    if (t == 1) { work(); return; }
    vector<jthread> pool;
    for (int k = 0; k < t; ++k) pool.emplace_back(work);
}

// Anytime search: an equal share of the wall-clock budget per case (budget_s: keep well under ./ccc run's timeout).
static double case_budget(double budget_s, int n_cases) {
    return max(0.01, (budget_s - CLOCK.s()) * n_threads(n_cases) / max(1, n_cases));
}

// ---------------------------------------------------------------- the problem (TODO: replace the placeholder)
struct Case {
    vector<ll> v;                         // TODO: the fields of one case
};

static Case read_case(Reader& in) {
    Case c;
    int n = in.i32();                     // TODO: the case format from the statement
    c.v.resize(n);
    for (auto& x : c.v) x = in.i64();
    return c;
}

static void solve_case(const Case& c, int idx, Out& out) {
    mt19937_64 rng(1234567u + idx);       // per-case seed: same output for any thread count
    (void)rng;
    ll sum = 0;                           // TODO: the algorithm
    for (ll x : c.v) sum += x;
    out << (ll)c.v.size() << ' ' << sum << '\n';
}

int main(int argc, char** argv) {
    Reader in(argc > 1 ? argv[1] : nullptr);
    int T = in.i32();                     // TODO: header line(s) of the input
    vector<Case> cases(T);
    for (auto& c : cases) c = read_case(in);
    vector<Out> outs(T);
    par_for(T, [&](int i) { solve_case(cases[i], i, outs[i]); });
    for (auto& o : outs) fwrite(o.s.data(), 1, o.s.size(), stdout);
    fprintf(stderr, "[native] %d cases in %.2fs on %d thread(s)\n", T, CLOCK.s(), n_threads(T));
}
'''


def _rel(d: Path) -> str:
    try:
        return str(d.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        return str(d)


def init(cand_dir: str | Path, from_src: str | Path | None = None) -> list[Path]:
    """Write solve.cpp (template, or a copy of from_src) and the solve.py wrapper; existing files are kept."""
    d = Path(cand_dir)
    d.mkdir(parents=True, exist_ok=True)
    rel = _rel(d)
    wrote = []
    cpp, py = d / "solve.cpp", d / "solve.py"
    if not cpp.exists():
        cpp.write_text(Path(from_src).read_text() if from_src else TEMPLATE.replace("{rel}", rel))
        wrote.append(cpp)
    if not py.exists():
        py.write_text(WRAPPER.replace("{rel}", rel))
        wrote.append(py)
    return wrote


def main(argv: list[str] | None = None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if len(a) >= 2 and a[0] == "init":
        frm = a[a.index("--from") + 1] if "--from" in a else None
        d = Path(a[1])
        wrote = init(d, frm)
        for name in ("solve.cpp", "solve.py"):
            print(f"native: {'wrote' if d / name in wrote else 'kept existing'} {d / name}")
        print(f"next: edit {d / 'solve.cpp'}, then .venv/bin/python -m ccckit.native build {d / 'solve.cpp'}")
        if not shutil.which(CXX):
            print(f"native: WARNING {CXX} not on PATH", file=sys.stderr)
            return 1
        return 0
    if len(a) >= 2 and a[0] == "build":
        try:
            b = build(a[1], san="--san" in a)
        except BuildError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(b)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
