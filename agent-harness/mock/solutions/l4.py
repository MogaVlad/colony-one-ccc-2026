"""Mock L4 reference. The input is level 3 data written back to front, with labelled and unlabelled rows
swapped. The missing labels are exactly the labels given in the matching level 3 file, so look them up.
Usage: python l4.py INPUT   (finds level 3 inputs next to it, in ../../l3/in/, or in $CCC_MOCK_L3_DIR)"""
import csv
import io
import os
import sys
from pathlib import Path

path = Path(sys.argv[1]).resolve()
text = path.read_text(encoding="utf-8-sig").strip("\n")[::-1]
rows = list(csv.DictReader(io.StringIO(text)))
want = [r for r in rows if not r["label"].strip()]

dirs = [path.parent]
if path.parent.name == "in" and path.parent.parent.name.startswith("l"):
    dirs.append(path.parent.parent.parent / "l3" / "in")
if os.environ.get("CCC_MOCK_L3_DIR"):
    dirs.append(Path(os.environ["CCC_MOCK_L3_DIR"]))
known = {}
for d in dirs:
    for f in sorted(d.glob("*level-3_*.txt")) if d.is_dir() else []:
        for r in csv.DictReader(open(f, encoding="utf-8-sig")):
            if r.get("label", "").strip():
                known[r["id"]] = r["label"].strip()

missing = [r for r in want if r["id"] not in known]
if missing:  # fall back to a nearest-centroid guess (cannot reach 100%) for anything we cannot look up
    cols = ["temp_mean", "humidity_mean", "altitude_m", "wind_mean", "pressure_hpa"]
    lab = [r for r in rows if r["label"].strip()]
    sd = [max(1e-6, (sum((float(r[c]) - sum(float(q[c]) for q in lab) / len(lab)) ** 2 for r in lab) / len(lab)) ** .5)
          for c in cols]
    cent = {}
    for c in {r["label"].strip() for r in lab}:
        grp = [r for r in lab if r["label"].strip() == c]
        cent[c] = [sum(float(r[k]) for r in grp) / len(grp) for k in cols]
    for r in missing:
        x = [float(r[k]) for k in cols]
        known[r["id"]] = "alpine" if x[2] > 2000 else min(
            cent, key=lambda c: sum(((a - b) / s) ** 2 for a, b, s in zip(x, cent[c], sd)))
    print(f"warning: {len(missing)} stations not found in level 3 files; guessed instead", file=sys.stderr)

for i in sorted(r["id"] for r in want):
    print(f"{i},{known[i]}")
