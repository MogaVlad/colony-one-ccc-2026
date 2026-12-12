"""`run`, `verify`, `gate`, `diff`, `gen`: execute candidates and decide what is safe to upload.

Selection rule, adapted to Data/AI modes:
  EXACT/UNKNOWN  example exact (normalized, float_tol, unordered_lines) + sanity + oracle; cluster by output hash
  THRESHOLD      example format + sanity + tests/eval.py metric beating the threshold by [policy].metric_margin
  OPTIMIZE       example format + sanity; tests/check.py SCORE= per file; `pack best` picks per file
"""
from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import compare as C
from . import sysd
from .common import (LEVELS, PY, ROOT, OrchError, author_of, cfg, clock_tag, fmt_dur, level_dir, level_lock,
                     level_mode, load_level, now_iso, read_json, rel, write_atomic, write_json)

BOUNDED_MAX = {"accuracy", "f1", "f1_macro", "f1_micro", "f1_weighted", "auc", "iou", "r2", "precision",
               "recall", "map", "ndcg", "hits", "topk", "jaccard", "dice"}
MIN_METRICS = {"rmse", "mae", "mse", "logloss", "error", "mape", "chamfer", "distance", "loss"}

RUNNER = "staged-1"            # runtime.json stamp: outputs made by the temp-copy runner below
STAGE_COPY_MAX = 1_000_000     # run: bigger non-.py files are symlinked into the temp copy instead of copied
STAGE_SKIP = {"__pycache__", "out", ".ipynb_checkpoints"}
PATH_HINT = ("hint: candidates run from a temp copy of the cand dir with an empty temp cwd. Own files: "
             "Path(__file__).parent / 'x'; level data: ccckit.paths.level_file(N, 'in/...'); never '../' or cwd paths.")
TIMEOUT_BASE, TIMEOUT_PER_10MB, TIMEOUT_CAP = 120.0, 60.0, 600.0  # run: default per-input timeout, scaled by input size
TIMEOUT_CAP_LAST = 1800.0      # run: the same cap on the last levels (level.json last_level: true; no handicap)
TIMEOUT_MAX = 3600.0           # run: cap on a candidate's own timeout (cand/X/timeout.txt or '# timeout: N' in solve.py)
TIMEOUT_HINT = "slower on purpose? write the seconds into cand/{c}/timeout.txt or a '# timeout: N' line in solve.py (max 3600)"
_TIMEOUT_HDR = re.compile(r"^\s*#\s*timeout\s*[:=]\s*(\d+(?:\.\d+)?)\s*(?:s|sec|secs|seconds)?\s*$", re.I)
_PATH_SMELL = re.compile(r"""(['"])\.\.[/\\]|[/\\]\.\.([/\\'"]|$)|os\.chdir\(|Path\.cwd\(|os\.getcwd\("""
                         r"""|__file__.*\.parent\.parent|__file__.*\.parents\[[1-9]""")


@dataclass
class Job:
    kind: str          # example | input | case
    key: str           # input path relative to the level dir
    src: Path
    dst: Path
    expected: Path | None = None


# ---------------------------------------------------------------- level files

def _derive_out_name(in_name: str) -> str:
    if in_name.startswith("in_"):
        return "out_" + in_name[3:]
    if in_name.endswith(".in"):
        return in_name[:-3] + ".out"
    stem = Path(in_name).stem
    return (stem.replace("input", "output") if "input" in stem else stem + "_out") + ".txt"


def upload_name(lv: dict, in_rel: str) -> str:
    u = (lv.get("upload") or {}).get(in_rel) or {}
    return u.get("name") or _derive_out_name(Path(in_rel).name)


def file_id(lv: dict, in_rel: str) -> str:
    u = (lv.get("upload") or {}).get(in_rel) or {}
    if u.get("file_id"):
        return str(u["file_id"])
    m = re.match(r"in_level-?\d+_(.+)\.\w+$", Path(in_rel).name)
    return m.group(1) if m else Path(in_rel).stem


def level_files(n: int, lv: dict) -> tuple[list[tuple[str, str]], list[str]]:
    """(examples [(in_rel, expected_rel)], inputs [in_rel]); falls back to scanning in/ and expected/."""
    ex = [tuple(e) for e in lv.get("examples") or []]
    ins = list(lv.get("inputs") or [])
    if ex or ins:
        return ex, ins
    L = level_dir(n)
    exp = {p.name: p for p in (L / "expected").glob("*") if p.is_file()}
    for p in sorted((L / "in").glob("*")):
        if not p.is_file():
            continue
        cands = [_derive_out_name(p.name), p.name.replace("in", "out", 1), p.stem + ".out"]
        hit = next((exp[c] for c in cands if c in exp), None)
        if hit is not None:
            ex.append((rel_l(n, p), rel_l(n, hit)))
        else:
            ins.append(rel_l(n, p))
    return ex, ins


def rel_l(n: int, p: Path) -> str:
    return str(Path(p).resolve().relative_to(level_dir(n).resolve()))


def cand_dir(n: int, cand: str) -> Path:
    return level_dir(n) / "cand" / cand


def out_dir(n: int, cand: str) -> Path:
    return level_dir(n) / "out" / cand


def list_cands(n: int) -> list[str]:
    d = level_dir(n) / "cand"
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))
                  and ((p / "solve.py").exists() or _static_files(p)))


def _static_files(cdir: Path) -> list[Path]:
    """Pre-computed outputs shipped in cand/X/out/ (candidate without solve.py)."""
    if (cdir / "solve.py").exists():
        return []
    d = cdir / "out" if (cdir / "out").is_dir() else cdir
    return [p for p in d.iterdir() if p.is_file() and not p.name.endswith((".py", ".md", ".json", ".log"))]


CODE_SUFFIXES = {".py", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".rs", ".go"}


def _is_code(p: Path) -> bool:
    """Sources (.py, C/C++ …) and compiled binaries (ccckit.native's solve_bin*, .so, any executable file)."""
    if p.suffix in CODE_SUFFIXES or p.suffix == ".so" or p.name.startswith("solve_bin"):
        return True
    try:
        return p.suffix == "" and p.is_file() and bool(p.stat().st_mode & 0o111)
    except OSError:
        return False


def code_mtime(cdir: Path) -> float:
    """Newest code file in the cand dir: ./ccc run re-runs when a source or a compiled binary changed."""
    ts = [p.stat().st_mtime for p in cdir.rglob("*") if p.is_file() and not STAGE_SKIP & set(p.relative_to(cdir).parts)
          and _is_code(p)] if cdir.is_dir() else []
    ts += [p.stat().st_mtime for p in _static_files(cdir)] if cdir.is_dir() else []
    return max(ts, default=0.0)


def plan(n: int, lv: dict, cand: str, which: set[str]) -> list[Job]:
    L, O = level_dir(n), out_dir(n, cand)
    ex, ins = level_files(n, lv)
    jobs: list[Job] = []
    if "example" in which:
        jobs += [Job("example", i, L / i, O / "examples" / Path(e).name, L / e) for i, e in ex]
    if "input" in which:
        jobs += [Job("input", i, L / i, O / upload_name(lv, i)) for i in ins]
    if "case" in which:
        for p in sorted((L / "tests" / "cases").glob("*.in"))[:300]:
            ans = p.with_suffix(".ans")
            jobs.append(Job("case", rel_l(n, p), p, O / "cases" / (p.stem + ".out"), ans if ans.exists() else None))
    return jobs


def input_bytes(n: int, lv: dict) -> int:
    ex, ins = level_files(n, lv)
    L = level_dir(n)
    return sum((L / i).stat().st_size for i in [i for i, _ in ex] + ins if (L / i).is_file())


def cand_timeout(cdir: Path) -> tuple[float, str] | None:
    """A candidate's own timeout: cand/X/timeout.txt (seconds) or a '# timeout: N' line in solve.py's first 40 lines."""
    secs, why = None, None
    if (cdir / "timeout.txt").is_file():
        m = re.search(r"\d+(?:\.\d+)?", (cdir / "timeout.txt").read_text(errors="replace")[:200])
        secs, why = (m.group(), "cand timeout.txt") if m else (None, None)
    if secs is None and (cdir / "solve.py").is_file():
        with open(cdir / "solve.py", encoding="utf-8", errors="replace") as f:
            m = next((m for _, ln in zip(range(40), f) if (m := _TIMEOUT_HDR.match(ln))), None)
        secs, why = (m.group(1), "'# timeout:' in solve.py") if m else (None, None)
    return (min(TIMEOUT_MAX, max(1.0, float(secs))), why) if secs is not None else None


def run_timeout(n: int, lv: dict, cdir: Path | None = None) -> tuple[float, str]:
    """(seconds per solve.py run, why): the candidate's own value, else max(level.json timeout_s,
    120 s + 60 s per 10 MB of the level's inputs, capped at 600 s; 1800 s on a last level)."""
    own = cand_timeout(cdir) if cdir is not None else None
    if own:
        return own
    mb = input_bytes(n, lv) / 1e6
    cap = TIMEOUT_CAP_LAST if lv.get("last_level") else TIMEOUT_CAP
    auto = float(round(min(cap, TIMEOUT_BASE + TIMEOUT_PER_10MB * mb / 10)))
    base = float(lv.get("timeout_s") or TIMEOUT_BASE)
    return (base, "level.json timeout_s") if base > auto else (auto, f"120 s + 60 s per 10 MB of input, {mb:.1f} MB"
                                                                + (", last level: cap 1800 s" if cap > TIMEOUT_CAP else ""))


# ---------------------------------------------------------------- execution

# Environment every solver-side process gets (solve.py, eval.py, check.py, brute.py), and that the worker panes
# (team.py) and the headless explorers (burst.py) should export too for the agents' own experiments (pane_env()):
# - pretrained models load from the HF cache only: with the hub unreachable, timm / transformers otherwise hang for
#   minutes before giving up (review fx-ml #2: > 170 s for one resnet18); all contest models are cached
#   (scripts/dl_models.py --fetch is the download path);
# - thread caps: OpenMP / LightGBM / torch default to every core per process, and oversubscription is pathological
#   (fx-ml #1: 8 solvers x 16 threads finished no 0.8 s LightGBM fit in 60 s; 2 threads each took 1.5 s).
AGENT_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
             "TOKENIZERS_PARALLELISM": "false",
             "HIP_VISIBLE_DEVICES": "0"}  # ~/.venv-gpu (torch ROCm): the discrete GPU only, never the CPU's iGPU
THREAD_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS")
PANE_SHARE = 4  # a worker pane's own experiments get cores / 4 threads (5 workers + explorers share the machine)


def thread_cap(parallel: int = 1) -> int:
    """Threads per process when `parallel` solvers run side by side: cores / parallel, at least 1."""
    return max(1, (os.cpu_count() or 4) // max(1, int(parallel)))


def pane_env() -> dict[str, str]:
    """AGENT_ENV plus the thread caps for an agent pane / explorer (ccckit.N_JOBS follows OMP_NUM_THREADS)."""
    return {**AGENT_ENV, **{k: str(thread_cap(PANE_SHARE)) for k in THREAD_VARS}}


def _env(n: int, parallel: int = 1) -> dict:
    """Solver environment: repo on PYTHONPATH, the level, AGENT_ENV (offline models; kept when already set) and the
    thread caps for `parallel` concurrent solvers (always set: a pane's own cap is for the agent's experiments)."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.setdefault("PYTHONHASHSEED", "0")
    env["CCC_LEVEL"] = str(n)
    env["CCC_LEVELS_DIR"] = str(LEVELS.resolve())  # ccckit.paths resolves the same levels dir from any cwd
    for k, v in AGENT_ENV.items():
        env.setdefault(k, v)
    threads = thread_cap(parallel)
    try:  # FINAL level: everyone optimises at once on 16 threads; one ./ccc run gets [final] cores_per_run in total
        from . import final
        if final.final_mode(n):
            per = max(1, final.cores_per_run() // max(1, int(parallel)))
            threads = min(threads, per)
            env["CCC_PAR_WORKERS"] = str(per)  # ccckit.par / anytime worker processes
    except Exception:  # noqa: BLE001 - never block a run over the share
        pass
    for k in THREAD_VARS:
        env[k] = str(threads)
    return env


def _atomic_copy(src: Path, dst: Path) -> None:
    """Copy src over dst without a moment where dst is truncated or half-written (pack may be reading it)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    os.close(fd)
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


def _sha1(path: Path) -> str | None:
    try:
        return hashlib.sha1(Path(path).read_bytes()).hexdigest()[:10]
    except OSError:
        return None


def _stage_code(src: Path, dst: Path) -> None:
    """Mirror a cand dir: .py and small files copied, big files and code-free dirs symlinked."""
    dst.mkdir(parents=True, exist_ok=True)
    for p in src.iterdir():
        if p.name in STAGE_SKIP or p.name.endswith(".pyc") or not p.exists():
            continue
        q = dst / p.name
        if p.is_dir():
            if any(p.rglob("*.py")):
                _stage_code(p, q)
            else:
                q.symlink_to(p.resolve(), target_is_directory=True)
        elif p.suffix == ".py" or p.stat().st_size <= STAGE_COPY_MAX:
            shutil.copy2(p, q)
        else:
            q.symlink_to(p.resolve())


@contextmanager
def staged(cdir: Path):
    """(code dir, new_cwd()) for one run: the candidate executes away from levels/lN/cand/, so '../' and
    cwd-relative paths fail here instead of later in final/ or as the next level's base.py."""
    tmp = Path(tempfile.mkdtemp(prefix="ccc-run-"))
    try:
        _stage_code(cdir, tmp / "code")
        yield tmp / "code", lambda: Path(tempfile.mkdtemp(dir=tmp, prefix="cwd-"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def path_smells(cdir: Path, limit: int = 8) -> list[str]:
    """'../', cwd and __file__.parent.parent uses in a candidate's code (warnings; the staged run catches the rest)."""
    out = []
    for p in sorted(cdir.rglob("*.py")) if cdir.is_dir() else []:
        if STAGE_SKIP & set(p.relative_to(cdir).parts):
            continue
        for i, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not line.lstrip().startswith("#") and _PATH_SMELL.search(line):
                out.append(f"{p.relative_to(cdir)}:{i}: {line.strip()[:90]}")
                if len(out) >= limit:
                    return out
    return out


def path_hint(text: str) -> str | None:
    return PATH_HINT if re.search(r"FileNotFoundError|No such file|NotADirectoryError", text or "") else None


def _exec(cmd: list[str], cwd: Path, stdout_path: Path | None, timeout: float, env: dict,
          atomic: bool = False) -> dict:
    """Run one solver-side process (solve.py, eval.py, brute.py, check.py …) in its own memory-capped scope
    (sysd.solver_argv; plain process without systemd). rc/timeout/secs/stderr, plus oom + mem_cap.
    atomic: stdout goes to a temp file next to stdout_path and replaces it only when the run succeeded (rc 0, no
    timeout); a failed run leaves the previous output as it was. Solver outputs use it: pack (another process) may be
    reading out/<cand>/<name> while the author re-runs, and must never see a truncated or half-written file."""
    t0 = time.monotonic()
    tag = Path(cmd[1]).stem if len(cmd) > 1 else "x"  # solve / eval / brute / check
    argv, cap = sysd.solver_argv(cmd, tag)
    tmp_out = None
    if stdout_path and atomic:
        Path(stdout_path).parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_out = tempfile.mkstemp(dir=Path(stdout_path).parent, prefix=f".{Path(stdout_path).name}.")
        out_f = os.fdopen(fd, "wb")
    else:
        out_f = open(stdout_path, "wb") if stdout_path else subprocess.DEVNULL
    rc, to, err = None, False, b""
    try:
        p = subprocess.Popen(argv, cwd=cwd, stdout=out_f, stderr=subprocess.PIPE, env=env, start_new_session=True)
        try:
            _, err = p.communicate(timeout=timeout)
            rc, to = p.returncode, False
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            _, err = p.communicate()
            rc, to = -9, True
    finally:
        if stdout_path:
            out_f.close()
        if tmp_out:
            if rc == 0 and not to:
                os.replace(tmp_out, stdout_path)
            else:
                Path(tmp_out).unlink(missing_ok=True)
    oom, stderr = sysd.oom_killed(err.decode("utf-8", "replace") if err else "")
    return {"rc": rc, "timeout": to, "secs": round(time.monotonic() - t0, 2), "stderr": stderr[-4000:],
            "oom": oom and not to and rc != 0, "mem_cap": cap}  # a killed pool worker the solver survived: not OOM


def killed_msg(r: dict) -> str:
    return f"killed: memory cap {r.get('mem_cap') or sysd.limit('solver_mem')}"


def _record(job: Job, res: dict, O: Path) -> dict:
    size = job.dst.stat().st_size if job.dst.exists() else 0
    if res.get("stderr"):
        (O / "stderr").mkdir(parents=True, exist_ok=True)
        (O / "stderr" / (job.dst.name + ".txt")).write_text(res["stderr"], encoding="utf-8")
    return {"kind": job.kind, "out": job.dst.name if job.kind == "input" else str(job.dst.relative_to(O)),
            "rc": res["rc"], "timeout": res["timeout"], "secs": res["secs"], "bytes": size,
            "err_tail": res.get("stderr", "")[-300:], "oom": bool(res.get("oom")), "mem_cap": res.get("mem_cap")}


def run_jobs(n: int, lv: dict, cand: str, jobs: list[Job], j: int | None = None) -> dict:
    cdir, O = cand_dir(n, cand), out_dir(n, cand)
    if not cdir.is_dir():
        raise OrchError(f"no candidate dir {rel(cdir)}")
    for sub in ("examples", "cases"):
        (O / sub).mkdir(parents=True, exist_ok=True)
    timeout, _ = run_timeout(n, lv, cdir)
    results: dict[str, dict] = {}
    solve = cdir / "solve.py"

    if not solve.exists():  # static candidate: copy shipped outputs
        static = {p.name: p for p in _static_files(cdir)}
        for job in jobs:
            src = static.get(job.dst.name) or static.get(job.src.name) or static.get(Path(job.src.name).stem + ".out")
            if src:
                _atomic_copy(src, job.dst)
                results[job.key] = _record(job, {"rc": 0, "timeout": False, "secs": 0.0}, O)
            elif job.kind == "input":
                results[job.key] = {"kind": job.kind, "out": job.dst.name, "rc": None, "timeout": False,
                                    "secs": 0, "bytes": 0, "err_tail": "no shipped output"}
        return results

    with staged(cdir) as (code, new_cwd):
        solve = code / "solve.py"
        if lv.get("batch"):
            tmp = new_cwd() / "batch-out"
            tmp.mkdir()
            in_dir = (level_dir(n) / "in").resolve()
            res = _exec([PY, str(solve), "--batch", str(in_dir), str(tmp)], new_cwd(), None,
                        timeout * max(1, len(jobs)), _env(n))  # one process: all cores
            for job in jobs:
                names = [job.dst.name, job.src.name, job.src.stem + ".out"]
                hit = next((tmp / x for x in names if (tmp / x).exists()), None)
                if hit:
                    _atomic_copy(hit, job.dst)
                elif job.dst.exists():
                    job.dst.unlink()
                r = dict(res) if hit else {**res, "rc": res["rc"] or 1, "stderr": res["stderr"] + "\n(no output file)"}
                results[job.key] = _record(job, r, O)
            return results

        workers = j or max(1, min(len(jobs), (os.cpu_count() or 4) // 2, sysd.parallel_cap()))
        try:
            from . import final
            if not j and final.final_mode(n):  # FINAL level: [final] cores_per_run for the whole run
                workers = max(1, min(workers, final.cores_per_run()))
        except Exception:  # noqa: BLE001
            pass
        env = _env(n, workers)  # thread caps: cores / concurrent solvers (OpenMP oversubscription stalls LightGBM)

        def one(job: Job):
            return job.key, _record(job, _exec([PY, str(solve), str(job.src.resolve())], new_cwd(), job.dst,
                                               timeout, env, atomic=True), O)

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for key, r in ex.map(one, jobs):
                results[key] = r
    return results


def inputs_mtime(n: int, lv: dict) -> float:
    ex, ins = level_files(n, lv)
    L = level_dir(n)
    paths = [L / i for i, _ in ex] + [L / e for _, e in ex] + [L / i for i in ins]
    return max((p.stat().st_mtime for p in paths if p.exists()), default=0.0)


def load_runtime(n: int, cand: str) -> dict:
    return read_json(out_dir(n, cand) / "runtime.json", {}) or {}


def save_runtime(n: int, cand: str, rt: dict) -> None:
    write_json(out_dir(n, cand) / "runtime.json", rt)


def run_cand(n: int, cand: str, which: set[str], j: int | None = None, lv: dict | None = None,
             only_stale: bool = False) -> dict:
    """Run jobs of the given kinds; merge into out/CAND/runtime.json; return the runtime dict."""
    lv = lv or load_level(n)
    cdir = cand_dir(n, cand)
    jobs = plan(n, lv, cand, which)
    rt = load_runtime(n, cand)
    timeout, why = run_timeout(n, lv, cdir)
    stamp = {"code_mtime": code_mtime(cdir), "inputs_mtime": inputs_mtime(n, lv), "runner": RUNNER, "timeout_s": timeout}
    if any(rt.get(k) != v for k, v in stamp.items()):
        rt = {"results": {}}
    if only_stale:
        jobs = [jb for jb in jobs if jb.key not in rt.get("results", {}) or not jb.dst.exists()]
    if jobs:
        rt.setdefault("results", {}).update(run_jobs(n, lv, cand, jobs, j))
    rt.update(stamp, timeout_why=why, cand=cand, ran_at=now_iso())
    save_runtime(n, cand, rt)
    return rt


def answers_many(lv: dict) -> bool:
    """level.json answers: "many" — any output the statement's rules accept is correct (construct-a-solution levels:
    "output any route that …"). Validity comes from tests/check.py, never from an exact match."""
    return str(lv.get("answers") or "unique").lower() == "many"


def run_check(n: int, src: Path, out: Path) -> tuple[bool, str, float | None]:
    """tests/check.py <input> <output> → (valid: exit 0, its last line, SCORE= if printed)."""
    T = level_dir(n) / "tests"
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
        tmp = Path(tf.name)
    c = _exec([PY, str(T / "check.py"), str(Path(src).resolve()), str(Path(out).resolve())], T, tmp, 120, _env(n))
    text = tmp.read_text(errors="replace")
    tmp.unlink(missing_ok=True)
    m = re.search(r"SCORE=\s*([-+]?\d+\.?\d*(?:[eE][-+]?\d+)?)", text)
    why = (text.strip().splitlines() or [c["stderr"].strip()[-120:] or ("ok" if c["rc"] == 0 else "failed")])[-1]
    return c["rc"] == 0, why[:160], float(m.group(1)) if m else None


def example_report(n: int, lv: dict, cand: str) -> list[tuple[str, bool, str]]:
    """[(example key, ok, detail)] using the level's comparison mode; none on INTERACTIVE levels (the answer
    comes from playing the game, so the example gate is n/a)."""
    mode = level_mode(lv)
    if mode == "INTERACTIVE":
        return []
    many, chk = answers_many(lv), level_dir(n) / "tests" / "check.py"
    out = []
    for job in plan(n, lv, cand, {"example"}):
        got, want = C.read_text(job.dst), C.read_text(job.expected)
        if not job.dst.exists():
            out.append((job.key, False, "no output"))
            continue
        same, idx = C.compare(got, want, lv.get("float_tol"), bool(lv.get("unordered_lines")))
        if many and chk.exists():  # any valid answer counts: the validator decides, not the expected file
            ok, why, _ = run_check(n, job.src, job.dst)
            out.append((job.key, ok, ("exact match" if same else "valid (check.py)") if ok else f"check.py: {why}"))
        elif many and not same:
            ok, why = C.same_format(got, want)
            out.append((job.key, ok, why + " (answers: many, no tests/check.py yet: validity unknown)" if ok else why))
        elif same:
            out.append((job.key, True, "exact match"))
        elif mode in ("THRESHOLD", "OPTIMIZE"):
            ok, why = C.same_format(got, want)
            out.append((job.key, ok, why + " (values differ, expected for scored levels)" if ok else why))
        else:
            out.append((job.key, False, f"first difference at line {idx + 1}"))
    return out


def print_example_diff(job_dst: Path, expected: Path, limit: int = 30) -> None:
    a, b = C.norm_lines(C.read_text(expected)), C.norm_lines(C.read_text(job_dst))
    d = list(difflib.unified_diff(a, b, "expected", "got", n=1, lineterm=""))
    for ln in d[:limit]:
        print("      " + ln[:200])
    if len(d) > limit:
        print(f"      … {len(d) - limit} more diff lines")


def cmd_run(n: int, cand: str, which_flag: str, j: int | None) -> int:
    lv = load_level(n)
    which = {"example"} if which_flag == "example" else {"example", "input"}
    if which_flag == "tests":
        which = {"case"}
    rt = run_cand(n, cand, which, j, lv)
    O = out_dir(n, cand)
    jobs = {jb.key: jb for jb in plan(n, lv, cand, which)}
    print(f"{clock_tag(n, lv)} run {cand}: {len(jobs)} job(s) → {rel(O)} (timeout {rt.get('timeout_s', 0):.0f} s: "
          f"{rt.get('timeout_why')})")
    bad, hint = 0, None
    for key, jb in jobs.items():
        r = rt["results"].get(key, {})
        st = "TIMEOUT" if r.get("timeout") else "OOM" if r.get("oom") else ("ok" if r.get("rc") == 0 else f"rc={r.get('rc')}")
        bad += st != "ok"
        if st == "TIMEOUT":
            hint = hint or TIMEOUT_HINT.format(c=cand)
        if st == "OOM":
            hint = hint or (f"{killed_msg(r)} (contest.toml [limits] solver_mem): stream/chunk the input, smaller dtypes, "
                            "fewer copies; never raise the cap to fit a brute force")
        print(f"  {jb.kind:7s} {Path(key).name:40s} {st:8s} {r.get('secs', 0):7.2f}s {r.get('bytes', 0):>10,d} B"
              + (f"  {killed_msg(r)}" if st == "OOM" else ""))
        if st != "ok" and r.get("err_tail"):
            print("      stderr: " + r["err_tail"].strip().replace("\n", "\n              ")[-600:])
            hint = hint or path_hint(r["err_tail"])
    if hint:
        print("  " + hint)
    for w in path_smells(cand_dir(n, cand)):
        print(f"  path warning: {w}")
    if "example" in which:
        for key, ok, detail in example_report(n, lv, cand):
            print(f"  example {Path(key).name}: {'PASS' if ok else 'FAIL'} — {detail}")
            if not ok and level_mode(lv) not in ("THRESHOLD", "OPTIMIZE"):
                print_example_diff(jobs[key].dst, jobs[key].expected)
                bad += 1
    if which == {"case"}:
        cases = [jb for jb in jobs.values() if jb.expected]
        miss = [jb for jb in cases if not C.compare(C.read_text(jb.dst), C.read_text(jb.expected),
                                                    lv.get("float_tol"), bool(lv.get("unordered_lines")))[0]]
        print(f"  cases vs brute: {len(cases) - len(miss)}/{len(cases)} match"
              + (f"; first mismatch {Path(miss[0].key).name}" if miss else ""))
    return 1 if bad else 0


# ---------------------------------------------------------------- metrics

def metric_direction(lv: dict) -> str | None:
    if lv.get("metric_dir") in ("min", "max"):
        return lv["metric_dir"]
    name = str(lv.get("metric") or "").lower()
    if not name:
        return None
    try:
        from ccckit.metrics import REGISTRY
        if name in REGISTRY:
            return REGISTRY[name][1]
    except Exception:
        pass
    if any(k in name for k in MIN_METRICS):
        return "min"
    if any(k in name for k in BOUNDED_MAX) or "score" in name:
        return "max"
    return None


def thresholds_for(lv: dict) -> tuple[float | None, dict[str, float]]:
    """(overall threshold, per-file thresholds keyed by file id / name). Per-file values come from intake's
    level.json `thresholds` {file_id: value | {"value": v}} (the statement's "RMSE < 6 for a, < 3 for b and c") and
    from the brief's `threshold: 1-a=6.0, 2-b=3.0` dict, which wins; the scalar `threshold` is the default."""
    t = lv.get("threshold")
    per: dict[str, float] = {}
    tf = lv.get("thresholds")
    if isinstance(tf, dict):
        for k, v in tf.items():
            v = v.get("value") if isinstance(v, dict) else v
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                per[str(k)] = float(v)
    if isinstance(t, (int, float)):
        return float(t), per
    if isinstance(t, dict):
        per.update({str(k): float(v) for k, v in t.items() if isinstance(v, (int, float))})
        return per.pop("overall", None) or per.pop("all", None), per
    try:
        return (float(t), per) if t not in (None, "") else (None, per)
    except (TypeError, ValueError):
        return None, per


# statement wording -> comparator; "<" / ">" are strict (the bar itself fails), "<=" / ">=" inclusive
_CMP_WORDS = {"<": "<", "below": "<", "under": "<", "less than": "<", "lower than": "<", "smaller than": "<",
              "<=": "<=", "≤": "<=", "=<": "<=", "at most": "<=", "not exceed": "<=", "no more than": "<=", "maximum of": "<=",
              ">": ">", "above": ">", "over": ">", "greater than": ">", "higher than": ">", "bigger than": ">",
              "more than": ">", "exceed": ">", ">=": ">=", "≥": ">=", "=>": ">=", "at least": ">=", "of at least": ">=",
              "minimum of": ">=", "=": ">=", "%": ">="}


def norm_cmp(word) -> str | None:
    return _CMP_WORDS.get(str(word or "").strip().lower())


def threshold_cmp(lv: dict, in_rel: str | None = None) -> str | None:
    """The statement's comparator for the metric bar ('<', '<=', '>', '>=') or None when unknown. Sources, first wins:
    level.json `threshold_cmp` (the orchestrator: `./ccc level N --set threshold_cmp='>='`, or per file
    {"1-a": "<", …}); intake's `thresholds_guess[file].cmp`; intake's `threshold_candidates` for the level's metric."""
    own = lv.get("threshold_cmp")
    if isinstance(own, dict):
        for k, v in own.items():
            if in_rel is not None and match_label(str(k), lv, in_rel) and norm_cmp(v):
                return norm_cmp(v)
        own = own.get("overall") or own.get("all")
    if norm_cmp(own):
        return norm_cmp(own)
    tg = lv.get("thresholds_guess")
    if isinstance(tg, dict):
        for k, v in tg.items():
            if isinstance(v, dict) and norm_cmp(v.get("cmp")) and (in_rel is None or match_label(str(k), lv, in_rel)):
                return norm_cmp(v.get("cmp"))
    metric = str(lv.get("metric") or "").lower()
    for c in lv.get("threshold_candidates") or []:
        if isinstance(c, dict) and c.get("metric") in (metric, None) and norm_cmp(c.get("cmp")):
            return norm_cmp(c.get("cmp"))
    return None


def beats(value: float | None, thr: float | None, direction: str | None, metric: str | None = None,
          cmp: str | None = None) -> tuple[bool | None, bool | None]:
    """(passes the raw threshold, passes with [policy].metric_margin). The raw check is INCLUSIVE (a metric exactly
    at the bar passes: "at least 80 %", "accuracy ≥ 0.9", a 100 % bar) unless `cmp` is the strict '<' / '>' of a
    statement that says "below 3" / "more than 90 %" (threshold_cmp()). A 100 % bar on a bounded metric is always
    inclusive (nothing beats 1.0). The margin check is unchanged (the bar itself is THIN, not SUBMIT-READY)."""
    if value is None or thr is None or direction is None:
        return None, None
    margin = float(cfg().get("policy", {}).get("metric_margin", 0.05))
    name = str(metric or "").lower()
    bounded = thr <= 1 and (any(k in name for k in BOUNDED_MAX) or not name)
    strict = cmp in ("<", ">") and not (direction == "max" and bounded and thr >= 1)
    def near(a, b):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
    if direction == "min":
        raw = value < thr if strict else (value <= thr or near(value, thr))
        req = thr * (1 - margin)
        return raw, (value <= req or near(value, req)) if thr > 0 else value < thr
    req = thr * (1 + margin) if thr > 0 else thr + margin
    if bounded:
        req = min(req, thr + (1 - thr) / 2)
    raw = value > thr if strict else (value >= thr or near(value, thr))
    return raw, value >= req or near(value, req)


def match_label(label: str, lv: dict, in_rel: str) -> bool:
    lab = label.strip().lower()
    names = {Path(in_rel).name.lower(), upload_name(lv, in_rel).lower(), file_id(lv, in_rel).lower(),
             Path(in_rel).stem.lower(), Path(upload_name(lv, in_rel)).stem.lower()}
    return lab in names or any(lab.endswith(x) or x.endswith(lab) for x in names if len(x) > 2 and len(lab) > 2)


def parse_eval(text: str) -> dict:
    files, overall = {}, {}
    for line in text.splitlines():
        m = re.search(r"METRIC=\s*([-+]?(?:\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+|nan|inf))", line, re.I)
        p = re.search(r"PASS=\s*([01]|true|false)", line, re.I)
        if not m and not p:
            continue
        f = re.search(r"FILE=(\S+)", line)
        cut = min(x.start() for x in (m, p) if x)
        label = f.group(1) if f else line[:cut].strip().rstrip(":").strip()
        rec = {"metric": float(m.group(1)) if m else None,
               "pass": (p.group(1).lower() in ("1", "true")) if p else None}
        if label.lower() in ("", "overall", "all", "total", "mean", "level"):
            overall = rec
        else:
            files[label] = rec
    if not overall and files:
        ps = [r["pass"] for r in files.values() if r["pass"] is not None]
        overall = {"metric": None, "pass": all(ps) if ps else None}
    return {"overall": overall, "files": files}


def run_eval(n: int, lv: dict, cand: str, rt: dict) -> dict | None:
    ev = level_dir(n) / "tests" / "eval.py"
    if not ev.exists():
        return None
    O = out_dir(n, cand)
    key = f"{rt.get('code_mtime')}:{rt.get('inputs_mtime')}:{ev.stat().st_mtime}"
    cache = read_json(O / "eval.json", {}) or {}
    if cache.get("key") == key:
        return cache["result"]
    timeout = max(600.0, float(lv.get("timeout_s") or 120) * 3)
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tf:
        tmp = Path(tf.name)
    res = _exec([PY, str(ev), str(O)], ROOT, tmp, timeout, _env(n))
    text = tmp.read_text(encoding="utf-8", errors="replace")
    tmp.unlink(missing_ok=True)
    parsed = parse_eval(text)
    result = {"source": "tests/eval.py", "rc": res["rc"], "timeout": res["timeout"], **parsed,
              "stdout_tail": text[-1500:], "stderr_tail": res["stderr"][-800:]}
    if res["rc"] != 0 and not parsed["overall"]:
        result["error"] = f"eval.py rc={res['rc']}" + (" (timeout)" if res["timeout"] else "")
    write_json(O / "eval.json", {"key": key, "result": result})
    return result


def fallback_metric(n: int, lv: dict, cand: str) -> dict | None:
    """No eval.py: score the example output against the expected example with ccckit.metrics."""
    name = str(lv.get("metric") or "").lower()
    if not name:
        return None
    try:
        from ccckit import metrics as M
    except Exception as exc:  # ccckit missing or broken
        return {"source": "example-fallback", "error": f"ccckit.metrics: {exc}", "overall": {}, "files": {}}
    fn = M.REGISTRY.get(name, (getattr(M, name, None), None))[0]
    if fn is None:
        return {"source": "example-fallback", "error": f"unknown metric {name!r}", "overall": {}, "files": {}}
    thr, _ = thresholds_for(lv)
    cmp = threshold_cmp(lv)
    vals = []
    for job in plan(n, lv, cand, {"example"}):
        y, p = _values(C.read_text(job.expected)), _values(C.read_text(job.dst))
        if len(y) != len(p) or not y:
            return {"source": "example-fallback", "error": f"{job.dst.name}: {len(p)} values vs {len(y)} expected",
                    "overall": {}, "files": {}}
        if name in ("rmse", "mae", "r2", "mse"):
            y, p = _floats(y), _floats(p)
        try:
            vals.append(float(fn(y, p)))
        except Exception as exc:
            return {"source": "example-fallback", "error": f"{name}: {exc}", "overall": {}, "files": {}}
    if not vals:
        return None
    v = sum(vals) / len(vals)
    raw, _ = beats(v, thr, metric_direction(lv), name, cmp)
    return {"source": "example-fallback", "overall": {"metric": v, "pass": raw}, "files": {}}


def _values(text: str) -> list[str]:
    rows = [ln.split() for ln in C.norm_lines(text) if ln.strip()]
    return [r[0] if len(r) == 1 else r[-1] for r in rows]


def _floats(xs: list[str]) -> list[float]:
    out = [C.num(x) for x in xs]
    if out and out[0] is None and all(v is not None for v in out[1:]):
        out = out[1:]  # header line
    return [v if v is not None else float("nan") for v in out]


# ---------------------------------------------------------------- oracle

def ensure_brute(n: int, lv: dict) -> int:
    """Compute tests/cases/*.ans with tests/brute.py where missing. Returns the number of answered cases."""
    T = level_dir(n) / "tests"
    brute = T / "brute.py"
    cases = sorted((T / "cases").glob("*.in"))[:300]
    if not brute.exists() or not cases:
        return 0
    todo = [c for c in cases if not c.with_suffix(".ans").exists() and not c.with_suffix(".brutefail").exists()]
    env, timeout = _env(n, max(1, (os.cpu_count() or 4) // 2)), float(lv.get("timeout_s") or 120)

    def one(c: Path):
        tmp = c.with_suffix(".ans.tmp")
        r = _exec([PY, str(brute), str(c)], T, tmp, timeout, env)
        if r["rc"] == 0 and tmp.exists() and tmp.stat().st_size:
            tmp.replace(c.with_suffix(".ans"))
        else:
            tmp.unlink(missing_ok=True)
            c.with_suffix(".brutefail").write_text(r["stderr"][-500:] or "timeout")

    with ThreadPoolExecutor(max_workers=max(1, (os.cpu_count() or 4) // 2)) as ex:
        list(ex.map(one, todo))
    return sum(1 for c in cases if c.with_suffix(".ans").exists())


def cmd_gen(n: int, count: int, size: str | None, start: int = 1) -> int:
    lv = load_level(n)
    T = level_dir(n) / "tests"
    gen, val = T / "gen.py", T / "validate.py"
    if not gen.exists():
        raise OrchError(f"{rel(gen)} does not exist")
    (T / "cases").mkdir(parents=True, exist_ok=True)
    env = _env(n)
    made = rejected = 0
    for seed in range(start, start + count):
        dst = T / "cases" / f"g{seed:04d}{'-' + size if size else ''}.in"
        r = _exec([PY, str(gen), str(seed)] + (["--size", size] if size else []), T, dst, 60, env)
        if r["rc"] != 0 or not dst.exists() or not dst.stat().st_size:
            dst.unlink(missing_ok=True)
            rejected += 1
            continue
        if val.exists() and _exec([PY, str(val), str(dst)], T, None, 60, env)["rc"] != 0:
            dst.unlink()
            rejected += 1
            continue
        made += 1
    answered = ensure_brute(n, lv)
    print(f"{clock_tag(n, lv)} gen: {made} case(s) written, {rejected} rejected; brute answers: {answered}")
    return 0


# ---------------------------------------------------------------- evaluation of one candidate

def status_state(n: int, worker: str) -> str:
    st = read_json(level_dir(n) / "status" / f"{worker}.json", {}) or {}
    return str(st.get("state") or "-")


def evaluate(n: int, lv: dict, cand: str, run_stale: bool = True, j: int | None = None) -> dict:
    mode = level_mode(lv)
    L = level_dir(n)
    T = L / "tests"
    many = answers_many(lv)
    have_cases = any((T / "cases").glob("*.in"))
    # many: brute's answer is just one of the valid ones, so the cases are validated by check.py instead
    have_oracle = have_cases and ((T / "check.py").exists() if many else (T / "brute.py").exists())
    which = {"example", "input"} | ({"case"} if have_oracle else set())
    if have_oracle and not many:
        with level_lock(n, "brute"):  # evaluate() runs outside the level's verify lock (per-candidate lock only)
            ensure_brute(n, lv)
    rt = run_cand(n, cand, which, j, lv, only_stale=True) if run_stale else load_runtime(n, cand)
    res_by_key = rt.get("results", {})
    reasons: list[str] = []
    r = {"cand": cand, "author": author_of(cand), "state": status_state(n, author_of(cand)),
         "code_mtime": rt.get("code_mtime"), "at": now_iso()}

    # Gate A: example
    exr = example_report(n, lv, cand)
    if not exr:
        r["example"] = "n/a"
    else:
        ok = all(x[1] for x in exr)
        r["example"] = "PASS" if ok else "FAIL"
        r["example_exact"] = all(x[2] == "exact match" for x in exr)
        if not ok:
            reasons += [f"example {Path(k).name}: {d}" for k, ok1, d in exr if not ok1]

    # Gate B: sanity on real inputs
    inputs = plan(n, lv, cand, {"input"})
    sanity_bad, per_file, runtimes = [], {}, []
    chk = T / "check.py"
    for jb in inputs:
        rr = res_by_key.get(jb.key, {})
        runtimes.append(rr.get("secs") or 0)
        pf = {"input": jb.key, "out": jb.dst.name, "file_id": file_id(lv, jb.key), "secs": rr.get("secs")}
        if rr.get("timeout"):
            sanity_bad.append(f"{jb.dst.name}: timeout after {float(rt.get('timeout_s') or lv.get('timeout_s') or 0):.0f}s"
                              f" (more time: cand/{cand}/timeout.txt)")
        elif rr.get("oom"):
            sanity_bad.append(f"{jb.dst.name}: {killed_msg(rr)}")
        elif rr.get("rc") != 0:
            sanity_bad.append(f"{jb.dst.name}: rc={rr.get('rc')} {rr.get('err_tail', '').strip()[-120:]}")
        elif not jb.dst.exists() or not C.norm_lines(C.read_text(jb.dst)):
            sanity_bad.append(f"{jb.dst.name}: empty output")
        elif chk.exists():
            valid, why, score = run_check(n, jb.src, jb.dst)
            pf["valid"] = valid
            if score is not None:
                pf["score"] = score
            if not valid:
                sanity_bad.append(f"check.py {jb.dst.name}: {why}")
        if jb.dst.exists():  # the bytes this gate judged: pack compares before uploading (a re-run may be in progress)
            pf["sha1"] = _sha1(jb.dst)
        per_file[jb.dst.name] = pf
    if not inputs:
        reasons.append("no real inputs listed in level.json")
    r["sanity"] = "FAIL" if sanity_bad or not inputs else "PASS"
    reasons += sanity_bad
    r["runtime_max"] = max(runtimes, default=0)

    # Oracle
    r["oracle"], r["oracle_fail"] = "-", False
    if have_oracle and many:  # check.py validates each generated case (at most 60: one python start each)
        cases = [jb for jb in plan(n, lv, cand, {"case"})][:60]
        miss = [jb for jb in cases if not (jb.dst.exists() and run_check(n, jb.src, jb.dst)[0])]
        if cases:
            r["oracle"] = f"{len(cases) - len(miss)}/{len(cases)} valid"
            r["oracle_fail"] = bool(miss)
            if miss:
                r["oracle_first_miss"] = Path(miss[0].key).name
                reasons.append(f"check.py rejects the output on {len(miss)} generated case(s), first {Path(miss[0].key).name}")
    elif have_oracle:
        cases = [jb for jb in plan(n, lv, cand, {"case"}) if jb.expected]
        miss = [jb for jb in cases if not C.compare(C.read_text(jb.dst), C.read_text(jb.expected),
                                                    lv.get("float_tol"), bool(lv.get("unordered_lines")))[0]]
        if cases:
            r["oracle"] = f"{len(cases) - len(miss)}/{len(cases)}"
            r["oracle_fail"] = bool(miss)
            if miss:
                r["oracle_first_miss"] = Path(miss[0].key).name
                reasons.append(f"oracle mismatch on {len(miss)} case(s), first {Path(miss[0].key).name}")

    # Metric (THRESHOLD always; other modes when eval.py exists)
    r["metric"], r["metric_pass"], r["metric_thin"], r["metric_source"] = None, None, None, None
    ev = None
    scored = mode == "THRESHOLD" or (mode == "OPTIMIZE" and lv.get("metric"))
    if scored or (T / "eval.py").exists():
        ev = run_eval(n, lv, cand, rt) if r["sanity"] == "PASS" or not inputs else None
        if ev is None and scored:
            ev = fallback_metric(n, lv, cand)
    if ev:
        r["metric_source"] = ev.get("source")
        if ev.get("error"):
            reasons.append(f"metric: {ev['error']}")
        ov = ev.get("overall") or {}
        r["metric"] = ov.get("metric")
        thr, per_thr = thresholds_for(lv)
        direction = metric_direction(lv)
        cmp_all = threshold_cmp(lv)
        file_ok = []  # (raw pass, margin pass) per real input; a file must clear eval's PASS and our threshold
        for label, fr in (ev.get("files") or {}).items():
            for jb in inputs:
                if match_label(label, lv, jb.key):
                    pf = per_file[jb.dst.name]
                    pf["metric"], pf["pass"] = fr.get("metric"), fr.get("pass")
                    t_f = next((v for k, v in per_thr.items() if match_label(k, lv, jb.key)), thr)
                    pf["cmp"] = threshold_cmp(lv, jb.key) or cmp_all
                    fraw, fmarg = beats(fr.get("metric"), t_f, direction, lv.get("metric"), pf["cmp"])
                    pf["threshold"], pf["margin_ok"] = t_f, fmarg
                    checks = [x for x in (fr.get("pass"), fraw) if x is not None]
                    file_ok.append((all(checks) if checks else None, fmarg))
        if file_ok:
            raws = [x[0] for x in file_ok if x[0] is not None]
            raw = all(raws) if raws else None
            marg = all(x[1] is not False for x in file_ok)
            if per_thr and len(file_ok) < len(inputs):
                reasons.append(f"eval.py reported {len(file_ok)}/{len(inputs)} files; per-file thresholds unchecked for the rest")
        else:
            raw, marg = beats(r["metric"], thr, direction, lv.get("metric"), cmp_all)
        checks = [x for x in (ov.get("pass"), raw) if x is not None]
        passed = all(checks) if checks else None
        r["metric_pass"] = bool(passed) if passed is not None else None
        r["metric_thin"] = bool(passed and marg is False)
        if mode == "THRESHOLD":
            if passed is None:
                reasons.append("metric: no PASS verdict (need tests/eval.py, or level.json metric + threshold)")
            elif not passed:
                bad = [f"{nm}={pf.get('metric')}" for nm, pf in per_file.items() if pf.get("pass") is False
                       or (pf.get("threshold") is not None
                           and beats(pf.get("metric"), pf["threshold"], direction, lv.get("metric"), pf.get("cmp"))[0] is False)]
                reasons.append(f"metric {r['metric']} does not beat threshold {thr if thr is not None else per_thr}"
                               + (f" (failing: {', '.join(bad)})" if bad else ""))
            elif r["metric_thin"]:
                thin = [nm for nm, pf in per_file.items() if pf.get("margin_ok") is False]
                reasons.append(f"metric {r['metric']} passes threshold {thr if thr is not None else per_thr} but not the "
                               f"margin ({cfg()['policy'].get('metric_margin')})" + (f" on {', '.join(thin)}" if thin else ""))
            if ev.get("source") == "example-fallback":
                reasons.append("metric measured on the example only (no tests/eval.py)")
    elif mode == "THRESHOLD":
        reasons.append("metric: no tests/eval.py and no level.json metric+threshold")
    if mode == "OPTIMIZE" or many:
        scores = [pf.get("score") for pf in per_file.values()]
        r["score_total"] = sum(s for s in scores if s is not None) if any(s is not None for s in scores) else None
    r["per_file"] = per_file

    # Signature over real inputs (+ cases)
    sig_jobs = inputs + ([jb for jb in plan(n, lv, cand, {"case"})] if have_oracle else [])
    r["sig"] = C.signature([C.read_text(jb.dst) if jb.dst.exists() else f"<missing {jb.key}>" for jb in sig_jobs],
                           bool(lv.get("unordered_lines")))

    a_ok = r["example"] in ("PASS", "n/a")
    b_ok = r["sanity"] == "PASS"
    if mode == "THRESHOLD":
        gate = a_ok and b_ok and bool(r["metric_pass"]) and not r["metric_thin"]
    elif mode == "OPTIMIZE":
        gate = a_ok and b_ok and r["metric_pass"] is not False  # a stated bar must still be cleared
        if r["metric_pass"] is False:
            reasons.append(f"metric {r['metric']} does not clear the stated bar")
    else:
        gate = a_ok and b_ok and not r["oracle_fail"]
    r["gate_pass"] = bool(gate)
    r["reasons"] = reasons
    hint = path_hint(" ".join(reasons))
    r["warnings"] = ([hint] if hint else []) + [f"path: {w}" for w in path_smells(cand_dir(n, cand))]
    return r


def write_gate(n: int, r: dict) -> Path:
    p = level_dir(n) / "verify" / f"gate-{r['cand']}.json"
    write_json(p, {"pass": r["gate_pass"], "reasons": r["reasons"], "metric": r["metric"],
                   "metric_thin": r.get("metric_thin"), "sig": r["sig"], "code_mtime": r["code_mtime"],
                   "at": r["at"], "per_file": r["per_file"], "example": r["example"], "sanity": r["sanity"],
                   "oracle": r["oracle"], "warnings": r.get("warnings", [])})
    return p


# ---------------------------------------------------------------- level verdict

def _rank_key(lv: dict):
    direction = metric_direction(lv) or "max"

    def key(r):
        m = r.get("metric")
        mv = (m if direction == "min" else -m) if m is not None else float("inf")
        return (not r["gate_pass"], mv, r.get("code_mtime") or 0)
    return key


def decide(n: int, lv: dict, rows: list[dict]) -> dict:
    mode = level_mode(lv)
    ab = [r for r in rows if r["example"] in ("PASS", "n/a") and r["sanity"] == "PASS"]
    clusters: dict[str, list[dict]] = {}
    for r in rows:
        clusters.setdefault(r["sig"], []).append(r)

    def cl_key(item):
        sig, rs = item
        ok = any(x["gate_pass"] for x in rs)
        return (not ok, -len({x["author"] for x in rs}), -len(rs), min(x.get("code_mtime") or 0 for x in rs))

    ordered = sorted(clusters.items(), key=cl_key)
    labels = {sig: chr(ord("A") + i) if i < 26 else f"Z{i}" for i, (sig, _) in enumerate(ordered)}
    for r in rows:
        r["cluster"] = f"{labels[r['sig']]} ({len(clusters[r['sig']])})"

    out = {"verdict": "WAIT", "cand": None, "action": None, "note": ""}
    if mode == "OPTIMIZE":
        if ab:
            sign = -1 if str(lv.get("score_dir") or "max") == "min" else 1
            scored = [r for r in ab if r.get("score_total") is not None]
            best = max(scored, key=lambda r: sign * r["score_total"]) if scored else ab[0]
            ok = [r for r in ab if r["gate_pass"]]
            if not ok:
                return out
            top = (f"top SCORE total {best['score_total']:.6g} ({best['cand']})" if best.get("score_total") is not None
                   else f"no SCORE= yet (tests/check.py); metric {ok[0].get('metric')}")
            out.update(verdict="SUBMIT-READY", cand="best", action=f"./ccc pack {n} best",
                       note=f"{len(ok)} valid candidate(s); {top}")
        return out
    if mode == "THRESHOLD":
        passing = sorted([r for r in rows if r["gate_pass"]], key=_rank_key(lv))
        thin = sorted([r for r in ab if r.get("metric_pass") and r.get("metric_thin")], key=_rank_key(lv))
        if passing:
            out.update(verdict="SUBMIT-READY", cand=passing[0]["cand"], action=f"./ccc pack {n} {passing[0]['cand']}",
                       note=f"best metric {passing[0]['metric']} ({passing[0].get('metric_source')})")
            if len(lv.get("inputs") or []) > 1 and len(passing) > 1:
                out["note"] += f"; per-file best: ./ccc pack {n} best"
        elif thin:
            out.update(verdict="THIN", cand=thin[0]["cand"], action=f"./ccc pack {n} {thin[0]['cand']} --force",
                       note=f"passes the bar without margin (metric {thin[0]['metric']}); ask the human or keep improving")
        else:  # say why, so nobody has to dig (round 11: three silent WAITs on L3)
            why = "no tests/eval.py yet (w5-judge): no metric to gate on" if not (level_dir(n) / "tests" / "eval.py").exists() \
                else "no candidate passes the gate yet"
            out["note"] = why + "; " + ", ".join(f"{r['cand']}: metric {r.get('metric')}" for r in rows[:4])
        return out
    if answers_many(lv):  # any valid output is correct: no clusters, no DISAGREE
        if not (level_dir(n) / "tests" / "check.py").exists():
            c = ab[0]["cand"] if ab else None
            out.update(cand=c, action=f"./ccc pack {n} {c} --force" if c else None,
                       note="answers: many, but no tests/check.py yet (w5-judge) to tell valid from invalid")
            return out
        passing = [r for r in rows if r["gate_pass"]]
        if passing:
            sign = -1 if str(lv.get("score_dir") or "max") == "min" else 1
            best = min(passing, key=lambda r: (r.get("score_total") is None, -sign * (r.get("score_total") or 0),
                                               r.get("runtime_max") or 0, r.get("code_mtime") or 0))
            sc = f", SCORE total {best['score_total']:.6g}" if best.get("score_total") is not None else ""
            out.update(verdict="SUBMIT-READY", cand=best["cand"], action=f"./ccc pack {n} {best['cand']}",
                       note=f"answers: many — {len(passing)} valid candidate(s) by check.py (outputs may differ); "
                            f"{best['cand']}{sc}, {best.get('runtime_max') or 0:.1f} s"
                            + (f"; per file: ./ccc pack {n} best" if len(lv.get("inputs") or []) > 1 and len(passing) > 1 else ""))
            return out
    # EXACT / UNKNOWN / INTERACTIVE
    passing = [r for r in rows if r["gate_pass"]]
    pass_cl = [(sig, rs) for sig, rs in ordered if any(x["gate_pass"] for x in rs)]
    if pass_cl:
        sig, rs = pass_cl[0]
        top = min((x for x in rs if x["gate_pass"]), key=lambda x: x.get("code_mtime") or 0)
        authors = sorted({x["author"] for x in rs})
        if len(pass_cl) == 1:
            out.update(verdict="SUBMIT-READY", cand=top["cand"], action=f"./ccc pack {n} {top['cand']}",
                       note=f"cluster {labels[sig]}: {', '.join(authors)}")
        else:
            other = pass_cl[1][1][0]["cand"]
            out.update(verdict="DISAGREE", cand=top["cand"],
                       action=f"./ccc pack {n} {top['cand']}  +  ./ccc dispatch {n} --adjudicate {top['cand']} {other}",
                       note=f"{len(pass_cl)} gate-passing clusters differ; ./ccc diff {n} {top['cand']} {other}")
        return out
    oracle_failed = [r for r in ab if r["oracle_fail"]]
    if oracle_failed:
        # exception: two independent authors agree and both disagree with brute -> suspect brute
        for sig, rs in ordered:
            authors = {x["author"] for x in rs if x in ab}
            if len(authors) >= 2:
                c = rs[0]["cand"]
                out.update(verdict="SUBMIT-READY", cand=c, action=f"./ccc pack {n} {c} --force",
                           note=f"oracle suspect: {', '.join(sorted(authors))} agree and all disagree with brute")
                return out
        r0 = oracle_failed[0]
        out.update(verdict="ORACLE-FAIL", cand=r0["cand"],
                   action=f"./ccc dispatch {n} --repair \"oracle mismatch on {r0.get('oracle_first_miss')}\" --only {r0['author']},w5-judge",
                   note=f"{r0['cand']} fails brute on {r0['oracle']}")
    return out


def verify_level(n: int, cands: list[str] | None = None, run_stale: bool = True, j: int | None = None,
                 quiet: bool = False) -> dict:
    """Run + gate each candidate under its own lock, then decide and write the shared files under the level lock.
    School run 2026-10-23: the level lock used to cover the runs too, so a full verify re-running slow ILP candidates
    held it 160-200 s while autopilot's one-candidate OPTIMIZE gate (a 9 s run) waited behind it."""
    lv = load_level(n)
    rows = []
    for c in cands or list_cands(n):
        with level_lock(n, f"eval-{c}"):  # two verifies never run / gate the same candidate at once
            try:
                rows.append(evaluate(n, lv, c, run_stale, j))
            except OrchError as exc:
                print(f"  {c}: {exc}")
    with level_lock(n, "verify"):
        return _verify_level(n, lv, rows, quiet)


def _verify_level(n: int, lv: dict, rows: list[dict], quiet: bool) -> dict:
    for r in rows:
        write_gate(n, r)
    dec = decide(n, lv, rows) if rows else {"verdict": "WAIT", "cand": None, "action": None, "note": "no candidates yet"}
    report = {"level": n, "mode": level_mode(lv), "at": now_iso(), **dec, "cands": rows}
    V = level_dir(n) / "verify"
    write_json(V / "report.json", report)
    write_atomic(V / "report.md", render_report(n, lv, report))
    if not quiet:
        print(render_table(n, lv, report))
    return report


def _metric_s(r: dict) -> str:
    m = r.get("metric")
    s = "-" if m is None else f"{m:.4g}"
    if r.get("metric_pass") is True:
        s += "✓" if not r.get("metric_thin") else "~"
    elif r.get("metric_pass") is False:
        s += "✗"
    if r.get("score_total") is not None:
        s = f"S={r['score_total']:.6g}"
    return s


def render_table(n: int, lv: dict, rep: dict) -> str:
    tag = clock_tag(n, lv)
    pad = " " * len(tag)
    hdr = f"{tag} {'cand':18s} {'state':10s} {'example':8s} {'sanity':7s} {'oracle':8s} {'metric':11s} {'cluster':8s} {'runtime':8s} verdict"
    lines = [hdr]
    for r in rep["cands"]:
        v = "GATE-PASS" if r["gate_pass"] else (r["reasons"][0][:70] if r["reasons"] else "fail")
        if r["cand"] == rep.get("cand"):
            v = rep["verdict"] + ("" if r["gate_pass"] else f" ({v})")
        lines.append(f"{pad} {r['cand'][:18]:18s} {r['state'][:10]:10s} {r['example']:8s} {r['sanity']:7s} "
                     f"{r['oracle']:8s} {_metric_s(r):11s} {r.get('cluster', '-'):8s} {fmt_dur(r['runtime_max']) if r['runtime_max'] >= 60 else f'{r['runtime_max']:.1f}s':8s} {v}")
    lines.append(f"level verdict: {rep['verdict']}" + (f" → {rep['action']}" if rep.get("action") else "")
                 + (f"   ({rep['note']})" if rep.get("note") else ""))
    return "\n".join(lines)


def render_report(n: int, lv: dict, rep: dict) -> str:
    out = [f"# L{n} verify report — {rep['at']}", "", f"mode: {rep['mode']}  ·  verdict: **{rep['verdict']}**"
           + (f"  ·  next: `{rep['action']}`" if rep.get("action") else ""), "", "```", render_table(n, lv, rep), "```", ""]
    for r in rep["cands"]:
        out.append(f"## {r['cand']} — {'GATE-PASS' if r['gate_pass'] else 'fail'}")
        for why in r["reasons"]:
            out.append(f"- {why}")
        for w in r.get("warnings", []):
            out.append(f"- warning: {w}")
        for name, pf in r["per_file"].items():
            bits = [f"{k}={pf[k]}" for k in ("metric", "pass", "threshold", "margin_ok", "score", "secs") if pf.get(k) is not None]
            out.append(f"- `{name}`: {', '.join(bits) or 'ok'}")
        out.append("")
    return "\n".join(out)


def cmd_verify(n: int, cand: str | None, as_json: bool, no_run: bool, j: int | None) -> int:
    rep = verify_level(n, [cand] if cand else None, run_stale=not no_run, j=j, quiet=as_json)
    if as_json:
        print(json.dumps(rep, indent=2, default=str))
    elif level_mode(load_level(n)) in ("THRESHOLD", "OPTIMIZE"):
        from . import probes
        trusted, why = probes.trust(probes.probe_rows(n))
        if trusted is False:
            print(f"  ! platform probes: local validation NOT TRUSTED ({why}); the metric column above is not the "
                  f"judge's. ./ccc probes {n} → next probes; choose by platform score")
    return 0


def cmd_gate(n: int, cand: str, no_run: bool, j: int | None) -> int:
    lv = load_level(n)
    if not cand_dir(n, cand).is_dir():
        raise OrchError(f"no candidate {rel(cand_dir(n, cand))}")
    r = evaluate(n, lv, cand, run_stale=not no_run, j=j)
    p = write_gate(n, r)
    print(f"{clock_tag(n, lv)} gate {cand}: {'PASS' if r['gate_pass'] else 'FAIL'}  example={r['example']} "
          f"sanity={r['sanity']} oracle={r['oracle']} metric={_metric_s(r)}")
    for why in r["reasons"]:
        print(f"  - {why}")
    for w in r.get("warnings", []):
        print(f"  ! {w}")
    print(f"  → {rel(p)}")
    return 0 if r["gate_pass"] else 1


def cmd_diff(n: int, a: str, b: str, input_: str | None, first: bool) -> int:
    lv = load_level(n)
    tol, unord = lv.get("float_tol"), bool(lv.get("unordered_lines"))
    ja = {jb.key: jb for jb in plan(n, lv, a, {"example", "input"})}
    jb_ = {jb.key: jb for jb in plan(n, lv, b, {"example", "input"})}
    keys = [k for k in ja if (not input_ or input_ in k or input_ in ja[k].dst.name)]
    if not keys:
        raise OrchError(f"no input matches {input_!r}")
    differing = []
    print(f"{clock_tag(n, lv)} diff {a} vs {b}")
    for k in keys:
        ta, tb = C.read_text(ja[k].dst), C.read_text(jb_[k].dst)
        same, idx = C.compare(ta, tb, tol, unord)
        na, nb = C.norm_lines(ta), C.norm_lines(tb)
        ndiff = sum(1 for x, y in zip(na, nb) if not C.tokens_equal(x, y, tol)) + abs(len(na) - len(nb))
        print(f"  {Path(k).name:40s} {'same' if same else f'DIFFER at line {idx + 1} ({ndiff} lines differ, {len(na)} vs {len(nb)} lines)'}")
        if not same:
            differing.append((k, idx, na, nb))
    for k, idx, na, nb in differing[:1 if first or not input_ else 3]:
        print(f"\n== {Path(k).name}: first difference at line {idx + 1}")
        print(f"-- {a}:")
        print("\n".join(C.context(na, idx)))
        print(f"-- {b}:")
        print("\n".join(C.context(nb, idx)))
        src = C.norm_lines(C.read_text(ja[k].src))
        if src:
            j0 = min(idx, len(src) - 1)
            print(f"-- input {Path(k).name} around line {j0 + 1} (same index; +1 if the input has a header):")
            print("\n".join(C.context(src, j0, 2)))
    return 0
