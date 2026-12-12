"""Mock L3 reference: Gaussian naive Bayes on the labelled rows + the charter rule (>2000 m is alpine).
Usage: python l3.py INPUT"""
import csv
import sys

import numpy as np

COLS = ["temp_mean", "humidity_mean", "altitude_m", "wind_mean", "pressure_hpa"]


def load(path):
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
    return rows, np.array([[float(r[c]) for c in COLS] for r in rows])


def classify(rows, X):
    lab = np.array([bool(r["label"].strip()) for r in rows])
    y = np.array([r["label"].strip() for r in rows])
    classes = sorted(set(y[lab]))
    stats = []
    for c in classes:
        Xc = X[lab & (y == c)]
        stats.append((Xc.mean(0), Xc.std(0) + 1e-6, np.log(len(Xc) / lab.sum())))
    scores = np.stack([-0.5 * (((X - m) / s) ** 2 + 2 * np.log(s)).sum(1) + p for m, s, p in stats], 1)
    pred = np.array(classes)[scores.argmax(1)]
    pred[X[:, 2] > 2000] = "alpine"
    return [(r["id"], p) for r, p, l in zip(rows, pred, lab) if not l]


if __name__ == "__main__":
    for i, p in classify(*load(sys.argv[1])):
        print(f"{i},{p}")
