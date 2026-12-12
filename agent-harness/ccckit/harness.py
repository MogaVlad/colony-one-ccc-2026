"""Local gate before anything is uploaded. (Level folders are created by `./ccc intake N`; the contest
harness gate is `./ccc verify` / `./ccc gate`. This standalone gate stays for quick checks.)

`init` is legacy (the old research layout); use `./ccc intake N` instead.

Gate: `python -m ccckit.harness gate levels/L4/out/level_4__w3__0.93.csv --sample levels/L4/in/level_4_sample.out
       --metric f1_macro --threshold 0.90 --cv 0.93 --margin 0.02`
"""
import argparse
import sys
from pathlib import Path

from ccckit.io import compare_format


def init(n, root="levels"):
    d = Path(root) / f"L{n}"
    for sub in ["in", "out", "w1", "w2", "w3", "w4", "w5"]:
        (d / sub).mkdir(parents=True, exist_ok=True)
    spec = d / "SPEC.md"
    if not spec.exists():
        spec.write_text("# Level %d\n\n## Task\n\n## Input files\n\n## Output format (paste sample verbatim)\n\n"
                        "## Metric + threshold per file\n\n## Tie / ordering rules\n\n## Hints & suspicious wording\n" % n)
    Path("state").mkdir(exist_ok=True)
    print(d)


def gate(path, sample=None, metric=None, threshold=None, cv=None, margin=0.0):
    ok = True
    p = Path(path)
    lines = p.read_text().splitlines()
    print(f"{p.name}: {len(lines)} lines")
    if sample:
        for msg in compare_format(p, sample):
            print("format:", msg)
            ok &= msg.startswith("format looks")
    if metric and threshold is not None and cv is not None:
        lower_better = metric in ("rmse", "mae", "logloss", "mse", "chamfer", "msed")
        target = threshold - margin if lower_better else threshold + margin
        good = (cv <= target) if lower_better else (cv >= target)
        print(f"cv {cv} vs threshold {threshold} (+margin {margin}) -> {'PASS' if good else 'TOO CLOSE / FAIL'}")
        ok &= good
    print("GATE", "OK" if ok else "BLOCKED")
    return ok


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd")
    a = sp.add_parser("init"); a.add_argument("n", type=int)
    g = sp.add_parser("gate"); g.add_argument("path"); g.add_argument("--sample"); g.add_argument("--metric")
    g.add_argument("--threshold", type=float); g.add_argument("--cv", type=float); g.add_argument("--margin", type=float, default=0.0)
    args = ap.parse_args()
    if args.cmd == "init":
        init(args.n)
    elif args.cmd == "gate":
        sys.exit(0 if gate(args.path, args.sample, args.metric, args.threshold, args.cv, args.margin) else 1)
