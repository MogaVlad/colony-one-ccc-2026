"""Parallel variant bench + seed lottery for scored (OPTIMIZE) levels: the CPU searches, the agent steers.

    .venv/bin/python -m ccckit.bench N V1 [V2 …] [--files all|1-a,2-b] [--tl 20] [--par 4] [--seeds 1] [--pool ME]
    .venv/bin/python -m ccckit.bench N cand/<me>/solve.py --seeds 1-32 --pool <me> --nice     # seed lottery

Evidence (research 2026-10-23): on AtCoder heuristic contests, writing several variants per round and benching them
side by side beat serial edit-run loops by a wide margin (ALE-Bench: +615 performance from a 30-wide beam vs +97
from better prompts); the platform keeps each file's BEST upload, so the best of many seeds per file is free score.

VARIANT = a .py (run with this python) or an executable (a C++ build), called as `VARIANT <input>` with CCC_SEED=<seed>
(use it for randomised tie-breaks / restarts) and CCC_TL_S=<--tl> (anytime solvers stop in time; the run is killed
at tl + 10 s). Each run gets one core (OMP / CCC_PAR_WORKERS = 1); --par runs go side by side. Every output is scored
by the level's tests/check.py (exit 0 + SCORE= = valid). The table shows per variant the best score per file over
its seeds, the Δ % against the best known (pool + the board's best), and per-file wins. --pool ME drops every strict
per-file improvement over the best known into levels/lN/pool/ME/<upload name> at once (atomic; autopilot validates
it again and the 30 s upload queue sends it). Outputs stay in the printed run dir.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .paths import level_dir


def _seeds(spec: str) -> list[int]:
    out: list[int] = []
    for part in str(spec).split(","):
        part = part.strip()
        if re.fullmatch(r"\d+-\d+", part):
            a, b = map(int, part.split("-"))
            out += list(range(a, b + 1))
        elif part.isdigit():
            out.append(int(part))
    return out or [1]


def _upload_name(lv: dict, in_rel: str) -> str:
    u = (lv.get("upload") or {}).get(in_rel) or {}
    if u.get("name"):
        return u["name"]
    name = Path(in_rel).name
    return "out_" + name[3:] if name.startswith("in_") else Path(name).stem + ".out"


def _file_id(lv: dict, in_rel: str) -> str:
    u = (lv.get("upload") or {}).get(in_rel) or {}
    if u.get("file_id"):
        return str(u["file_id"])
    m = re.match(r"in_level-?\d+_(.+)\.\w+$", Path(in_rel).name)
    return m.group(1) if m else Path(in_rel).stem


def level_inputs(n: int) -> tuple[dict, list[tuple[str, str, str]]]:
    """(level.json, [(input path rel to the level, file id, upload name)]) of the scored inputs."""
    L = level_dir(n)
    lv = json.loads((L / "level.json").read_text(encoding="utf-8"))
    unscored = set(lv.get("unscored_files") or [])
    rows = []
    for i in lv.get("inputs") or []:
        fid = _file_id(lv, i)
        if fid in unscored or ((lv.get("upload") or {}).get(i) or {}).get("scored", True) is False:
            continue
        rows.append((i, fid, _upload_name(lv, i)))
    return lv, rows


def best_known(n: int, lower: bool) -> dict[str, float]:
    """Best valid score per upload name: the pool's index (every agent's drops) and the board (gates + pool)."""
    L, best = level_dir(n), {}

    def offer(name: str, v) -> None:
        if isinstance(v, (int, float)) and (name not in best or (v < best[name] if lower else v > best[name])):
            best[name] = float(v)
    try:
        for r in json.loads((L / "pool" / "index.json").read_text(encoding="utf-8")).values():
            if r.get("valid"):
                offer(r.get("name"), r.get("score"))
    except (OSError, ValueError):
        pass
    try:
        for f in json.loads((L / "board.json").read_text(encoding="utf-8")).get("files") or []:
            offer(f.get("name"), f.get("best"))
    except (OSError, ValueError):
        pass
    return best


def _check(L: Path, inp: Path, out: Path) -> tuple[bool, float | None, str]:
    try:
        cp = subprocess.run([sys.executable, str(L / "tests" / "check.py"), str(inp), str(out)], capture_output=True,
                            text=True, timeout=180, cwd=str(L / "tests"))
    except subprocess.TimeoutExpired:
        return False, None, "check.py timeout"
    text = (cp.stdout or "") + (cp.stderr or "")
    m = re.search(r"SCORE=\s*([-+]?\d+\.?\d*(?:[eE][-+]?\d+)?)", text)
    last = (text.strip().splitlines() or ["?"])[-1][:100]
    return cp.returncode == 0 and m is not None, float(m.group(1)) if m else None, last


def _run(variant: Path, inp: Path, out: Path, seed: int, tl: float, nice: bool) -> tuple[bool, float, str]:
    env = {**os.environ, "CCC_SEED": str(seed), "CCC_TL_S": str(tl), "CCC_PAR_WORKERS": "1", "OMP_NUM_THREADS": "1",
           "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "PYTHONHASHSEED": "0"}
    argv = ([sys.executable, str(variant)] if variant.suffix == ".py" else [str(variant)]) + [str(inp)]
    t0 = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "wb") as f:
        try:
            p = subprocess.run(argv, stdout=f, stderr=subprocess.PIPE, env=env, timeout=tl + 10, cwd=str(out.parent),
                               preexec_fn=(lambda: os.nice(10)) if nice else None)
            ok, err = p.returncode == 0, (p.stderr or b"").decode("utf-8", "replace").strip()[-100:]
        except subprocess.TimeoutExpired:
            ok, err = False, f"killed after {tl + 10:.0f} s"
    return ok, time.monotonic() - t0, err


def drop(n: int, agent: str, name: str, src: Path) -> Path:
    d = level_dir(n) / "pool" / agent
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / f".{name}.tmp"
    tmp.write_bytes(src.read_bytes())
    os.replace(tmp, d / name)
    return d / name


def bench(n: int, variants: list[str], files: str = "all", tl: float = 20, par: int = 4, seeds: str = "1",
          pool: str | None = None, nice: bool = False, quiet: bool = False) -> dict:
    L = level_dir(n)
    lv, rows = level_inputs(n)
    if files != "all":
        want = {x.strip() for x in files.split(",") if x.strip()}
        rows = [r for r in rows if r[1] in want or r[2] in want]
    if not (L / "tests" / "check.py").exists():
        raise SystemExit(f"no {L}/tests/check.py yet (w5-judge writes it): nothing to score with")
    lower = str(lv.get("score_dir") or "max") == "min"
    vs = [Path(v).resolve() for v in variants]
    run_dir = Path(tempfile.mkdtemp(prefix=f"ccc-bench-l{n}-"))
    jobs = [(vi, r, s) for vi in range(len(vs)) for r in rows for s in _seeds(seeds)]

    def one(job):
        vi, (inp, fid, name), s = job
        out = run_dir / f"v{vi}" / f"s{s}" / name
        ok, secs, err = _run(vs[vi], L / inp, out, s, tl, nice)
        valid, score, why = _check(L, L / inp, out) if ok and out.stat().st_size else (False, None, err or "empty")
        return {"v": vi, "file_id": fid, "name": name, "seed": s, "valid": valid, "score": score, "secs": round(secs, 1),
                "why": why, "out": str(out)}
    with ThreadPoolExecutor(max_workers=max(1, int(par))) as ex:
        res = list(ex.map(one, jobs))
    known = best_known(n, lower)
    better = (lambda a, b: a < b) if lower else (lambda a, b: a > b)
    best: dict[tuple[int, str], dict] = {}
    for r in res:
        if r["valid"]:
            k = (r["v"], r["name"])
            if k not in best or better(r["score"], best[k]["score"]):
                best[k] = r
    drops = []
    for _, fid, name in rows:
        top = None
        for vi in range(len(vs)):
            r = best.get((vi, name))
            if r and (top is None or better(r["score"], top["score"])):
                top = r
        if top and (name not in known or better(top["score"], known[name])):
            if pool:
                drop(n, pool, name, Path(top["out"]))
            drops.append({"file_id": fid, "score": top["score"], "was": known.get(name), "variant": vs[top["v"]].name,
                          "seed": top["seed"]})
    if not quiet:
        print(f"L{n} bench: {len(vs)} variant(s) × {len(rows)} file(s) × {len(_seeds(seeds))} seed(s), tl {tl:g} s, "
              f"par {par}; score {'lower' if lower else 'higher'} is better; outputs in {run_dir}")
        print(f"{'file':10s} {'best known':>12s}  " + "  ".join(f"{'v' + str(i):>18s}" for i in range(len(vs))))
        for _, fid, name in rows:
            cells = []
            for vi in range(len(vs)):
                r = best.get((vi, name))
                if not r:
                    bad = next((x for x in res if x["v"] == vi and x["name"] == name), {})
                    cells.append(f"{'INVALID':>18s}" if bad else f"{'-':>18s}")
                    continue
                d = ((r["score"] - known[name]) / abs(known[name]) * 100 * (1 if lower else -1)
                     if known.get(name) else None)
                cells.append(f"{r['score']:>10.6g} {('%+.2f%%' % d) if d is not None else '':>7s}")
            kb = f"{known[name]:.6g}" if name in known else "-"
            print(f"{fid:10s} {kb:>12s}  " + "  ".join(cells))
        for vi, v in enumerate(vs):
            wins = sum(1 for d in drops if d["variant"] == v.name)
            bad = sum(1 for x in res if x["v"] == vi and not x["valid"])
            print(f"  v{vi} = {v}  ({wins} file(s) beat the best known; {bad} invalid/crashed run(s))")
        for vi, v in enumerate(vs):
            errs = {x["why"] for x in res if x["v"] == vi and not x["valid"]}
            if errs:
                print(f"  v{vi} errors: {'; '.join(sorted(errs))[:200]}")
        print(("dropped into pool/" + pool + "/: " if pool else "would improve (add --pool <you> to drop): ")
              + (", ".join(f"{d['file_id']} {d['score']:.6g} (was {d['was'] if d['was'] is not None else '-'}, "
                           f"{d['variant']} seed {d['seed']})" for d in drops) or "nothing"))
    return {"run_dir": str(run_dir), "results": res, "drops": drops, "known": known}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ccckit.bench", description=__doc__.split("\n\n")[0])
    ap.add_argument("level", type=int)
    ap.add_argument("variants", nargs="+", help="solve.py files or executables, each called as VARIANT <input>")
    ap.add_argument("--files", default="all", help="file ids or upload names, comma-separated (default all)")
    ap.add_argument("--tl", type=float, default=20, help="seconds per run (CCC_TL_S; killed at tl + 10)")
    ap.add_argument("--par", type=int, default=int(os.environ.get("CCC_PAR_WORKERS") or 4),
                    help="runs side by side, one core each (default CCC_PAR_WORKERS or 4)")
    ap.add_argument("--seeds", default="1", help="e.g. 1 / 1-32 / 3,7,9 (CCC_SEED per run)")
    ap.add_argument("--pool", metavar="ME", help="drop strict per-file improvements into levels/lN/pool/ME/")
    ap.add_argument("--nice", action="store_true", help="nice 10 (a background lottery yields to active benches)")
    a = ap.parse_args(argv)
    bench(a.level, a.variants, a.files, a.tl, a.par, a.seeds, a.pool, a.nice)
    return 0


if __name__ == "__main__":
    sys.exit(main())
