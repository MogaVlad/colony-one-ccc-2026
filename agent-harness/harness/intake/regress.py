"""Intake regression on real past levels: `.venv/bin/python -m harness.intake.regress [--keep] [--only birds25,...]`.

Builds raw/ folders the way the bridge would (zip/7z + PDF) from research/_sources in a temp dir
(CCC_LEVELS_DIR / CCC_RUN_DIR per dataset), runs `./ccc intake N` on every level and prints one row per level.
Datasets: real 2026-platform downloads (fixtures/birds-l1 loose files, fixtures/birds-l2/level-2.zip: Birds L2 as served
live, ids 1-a/2-b/3-c, slide "RMSE < 6 for level_2_a"), 2025 Migratory Birds L1-6, 2023 spring spy_mission (AI) L1-11,
2023 autumn smart_farming (AI, images) L1-6, 2023 autumn Linz classic L1-6. Missing sources are skipped (fixtures/ and
research/_sources/ are gitignored, local only). Exit 1 when an expectation fails.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
S = ROOT / "research/_sources"
BIRDS = S / "01-format-and-problems/repos/goncalogalante_CCContest-2025-AI-solution/levels"
SPY_PDF = S / "05-data-ai/repo-sheilateozy-ai2023/competition-tasks"
SPY_DATA = S / "winners/repos/DeepSmeag_CCC2023AI"
FARM = S / "winners/repos/eduardhogea_CCC_AI_2023"
LINZ = S / "winners/repos/blu3r4y_ccc-linz-oct2023/data"
FIX = ROOT / "fixtures"


def datasets() -> dict[str, dict[int, list[Path]]]:
    out: dict[str, dict[int, list[Path]]] = {}
    live = {}
    if (FIX / "birds-l1").is_dir():
        live[1] = sorted(p for p in (FIX / "birds-l1").iterdir() if p.suffix in (".txt", ".pdf"))
    if (FIX / "birds-l2/level-2.zip").is_file():
        live[2] = [FIX / "birds-l2/level-2.zip"]
    if live:
        out["live26"] = live
    if BIRDS.is_dir():
        out["birds25"] = {n: [BIRDS / f"level_{n}.zip", BIRDS / f"Level {n}.pdf"] for n in range(1, 7)}
    if SPY_PDF.is_dir() and SPY_DATA.is_dir():
        spy = {1: [SPY_PDF / "level_1.pdf", SPY_DATA / "input.zip"], 2: [SPY_PDF / "level_2.pdf", SPY_DATA / "data.csv"]}
        for n in range(3, 12):
            spy[n] = [SPY_PDF / f"level_{n}.pdf", SPY_DATA / "train_data.csv", SPY_DATA / "test_data.csv"]
        out["spy23"] = spy
    if FARM.is_dir():
        out["farm23"] = {n: [FARM / f"lvl{n}/level_0{n}.7z", FARM / f"lvl{n}/level_0{n}.pdf"] for n in range(1, 7)}
    if LINZ.is_dir():
        out["linz23"] = {n: sorted(LINZ.glob(f"level{n}_*.in")) + [LINZ / f"level{n}_0.out", LINZ / f"Level {n}.pdf"]
                         for n in range(1, 7)}
    return out


# expectations: (dataset, level) -> {key: value | callable}
EXPECT = {
    ("live26", 1): {"inputs": 5, "examples": 1, "mode": "EXACT", "flags": 0},
    ("live26", 2): {"inputs": 3, "examples": 1, "aux": 1, "mode": "THRESHOLD", "metric": "rmse", "thr": 3.0,
                    "thresholds": {"1-a": 6.0, "2-b": 3.0, "3-c": 3.0}},
    ("birds25", 1): {"inputs": 5, "examples": 1, "mode": "EXACT", "flags": 0},
    ("birds25", 3): {"inputs": 3, "examples": 1, "aux": 2, "flags": 0},
    ("birds25", 2): {"inputs": 3, "examples": 1, "mode": "THRESHOLD", "metric": "rmse", "aux": 1, "thr": 3.0,
                     "thresholds": {"level_2_a": 6.0, "level_2_b": 3.0, "level_2_c": 3.0}},
    ("birds25", 4): {"inputs": 1, "examples": 1, "mode": "THRESHOLD", "metric": "f1_macro", "aux": 2},
    ("birds25", 5): {"inputs": 1, "unpaired": 1, "mode": "THRESHOLD", "metric": "accuracy", "aux": 1},
    ("birds25", 6): {"inputs": 1, "unpaired": 1, "aux": 1},
    ("spy23", 1): {"mode": "EXACT", "encrypted": 1},
    ("spy23", 5): {"mode": "THRESHOLD", "metric": "rmse", "inputs": 1, "aux": 1},
    ("farm23", 1): {"mode": "THRESHOLD", "metric": "accuracy", "image_dirs": 2, "inputs": 1},
    ("farm23", 4): {"metric": "msed", "thr": 150.0, "inputs": 1},
    ("farm23", 5): {"image_dirs": 1, "inputs": 1, "metric": "chamfer"},
    ("linz23", 1): {"inputs": 5, "examples": 1},
    ("linz23", 3): {"inputs": 5, "examples": 1, "review": 0},
}


def run_level(env: dict, n: int) -> tuple[int, float, str]:
    t = time.time()
    r = subprocess.run([str(ROOT / ".venv/bin/python"), "-m", "harness.intake", "intake", str(n)], cwd=ROOT,
                       capture_output=True, text=True, env=env, timeout=900)
    return r.returncode, time.time() - t, r.stdout + r.stderr


def main() -> int:
    keep = "--keep" in sys.argv
    only = None
    if "--only" in sys.argv:
        only = set(sys.argv[sys.argv.index("--only") + 1].split(","))
    tmp = Path(tempfile.mkdtemp(prefix="intake-regress-"))
    print(f"regression dir: {tmp}")
    rows, fails = [], []
    for ds, levels in datasets().items():
        if only and ds not in only:
            continue
        base = tmp / ds
        env = {**os.environ, "CCC_LEVELS_DIR": str(base / "levels"), "CCC_RUN_DIR": str(base / "run")}
        for n, files in levels.items():
            raw = base / "levels" / f"l{n}" / "raw"
            raw.mkdir(parents=True)
            missing = [f for f in files if not f.exists()]
            for f in files:
                if f.exists():
                    shutil.copy2(f, raw / f.name)
            rc, el, out = run_level(env, n)
            lj_path = base / "levels" / f"l{n}" / "level.json"
            j = json.loads(lj_path.read_text()) if lj_path.exists() else {}
            prof = json.loads((base / "levels" / f"l{n}" / "profile.json").read_text()) if (base / "levels" / f"l{n}" / "profile.json").exists() else []
            enc = sum(1 for p in prof for w in p.get("warnings", []) if "ENCRYPTED" in w)
            row = {"ds": ds, "n": n, "rc": rc, "s": round(el, 1), "mode": j.get("mode"), "metric": j.get("metric"),
                   "thr": j.get("threshold"), "thresholds": j.get("thresholds") or None, "inputs": len(j.get("inputs", [])), "examples": len(j.get("examples", [])),
                   "unpaired": len(j.get("expected_unpaired", [])), "aux": len(j.get("aux", [])),
                   "image_dirs": len(j.get("image_dirs", [])), "pages": sum(1 for x in j.get("statement", []) if x.startswith("statement/pages/")),
                   "flags": j.get("flags"), "review": j.get("flags_review"), "errors": len(j.get("intake_errors", [])),
                   "encrypted": enc, "missing": [m.name for m in missing],
                   "files": {"inputs": j.get("inputs"), "aux": j.get("aux"), "examples": j.get("examples"),
                             "unpaired": j.get("expected_unpaired"), "image_dirs": j.get("image_dirs"), "other": j.get("other")}}
            rows.append(row)
            exp = EXPECT.get((ds, n), {})
            for k, v in exp.items():
                if row.get(k) != v:
                    fails.append(f"{ds} L{n}: {k} = {row.get(k)!r}, expected {v!r}")
            if rc != 0 or row["errors"]:
                fails.append(f"{ds} L{n}: rc={rc} errors={j.get('intake_errors')}\n{out[-600:]}")
            print(f"{ds:8s} L{n:<2d} rc={rc} {el:5.1f}s mode={str(row['mode']):<9s} metric={str(row['metric']):<9s} thr={str(row['thr']) + (' ' + json.dumps(row['thresholds']) if row['thresholds'] else ''):<40.40s} "
                  f"in={row['inputs']} ex={row['examples']} unp={row['unpaired']} aux={row['aux']} img={row['image_dirs']} "
                  f"pages={row['pages']} flags={row['flags']} review={row['review']} enc={enc}", flush=True)
    (tmp / "regress.json").write_text(json.dumps(rows, indent=1))
    print(f"\n{len(rows)} levels, {len(fails)} expectation failure(s); details: {tmp / 'regress.json'}")
    for f in fails:
        print("  FAIL", f)
    if not keep and not fails:
        shutil.rmtree(tmp, ignore_errors=True)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
