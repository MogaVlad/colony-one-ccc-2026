"""Mock L2 reference: least squares on rows with a score; temp_c > 40 is really °F. Usage: python l2.py INPUT"""
import csv
import sys

import numpy as np

rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8-sig")))


def feats(r):
    t = float(r["temp_c"])
    if t > 40:  # Fahrenheit loggers
        t = (t - 32) * 5 / 9
    return [1.0, t, float(r["humidity"]), float(r["wind_kmh"])]


train = [r for r in rows if r["score"].strip()]
test = [r for r in rows if not r["score"].strip()]
X = np.array([feats(r) for r in train])
y = np.array([float(r["score"]) for r in train])
coef, *_ = np.linalg.lstsq(X, y, rcond=None)
for r in test:
    print(f"{r['id']},{float(np.dot(coef, feats(r))):.2f}")
