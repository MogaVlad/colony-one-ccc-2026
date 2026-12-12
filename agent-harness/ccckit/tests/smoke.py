import os, sys, time, random
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from ccckit import io, metrics as M, eda, tabular, timeseries as ts, cluster, graph, opt, image
import tempfile
os.chdir(os.environ.get("WORK") or tempfile.mkdtemp(prefix="ccckit-smoke-"))
rng = np.random.default_rng(0)
# --- io: L1/L2-style CSV with spelled numbers, F-temperatures, 'missing' target
n = 600
temp = rng.uniform(15, 40, n); hum = rng.uniform(5, 90, n); veg = rng.uniform(0, 100, n)
score = 1.5 * temp + 0.05 * veg + rng.normal(0, 1, n)
tcol = temp.round(1).astype(object); tcol[:40] = (temp[:40] * 9 / 5 + 32).round(1)   # Fahrenheit bug
tcol[50] = "seventeen"; temp[50] = 17; score[50] = 1.5 * 17 + 0.05 * veg[50]
sc = score.round(2).astype(object); sc[-120:] = "missing"
pd.DataFrame({"BOP": range(1, n + 1), "Temperature": tcol, "Humidity": hum.round(1), "Veg": veg.round(2), "Score": sc}).to_csv("l2.in", index=False)
df = io.load("l2.in")
assert df["Temperature"].iloc[50] == 17.0 and df["Score"].isna().sum() == 120, df.dtypes
eda.report(df, target="Score", out_dir="eda")
df.loc[df.Temperature > 50, "Temperature"] = (df.Temperature - 32) * 5 / 9   # the fix EDA's GAP flag points to
tr, te = tabular.split_known(df, "Score")
res = tabular.quick_compare(tr, te, "Score", features=["Temperature", "Humidity", "Veg"])
assert res["linear"][2] < 1.3, res["linear"][2]
io.write_lines("l1.out", [list(df.sort_values(["Temperature", "Humidity", "BOP"], ascending=[False, True, True]).BOP)])
open("sample.out", "w").write("2 3 4 1\n"); print(io.compare_format("l1.out", "sample.out"))
# --- classification + macro F1
y = (veg > 50).astype(int) + (temp > 20).astype(int)
cdf = pd.DataFrame({"a": temp, "b": veg, "c": rng.choice(["x", "y", "z"], n), "y": y})
_, _, f1 = tabular.cv_predict(cdf, cdf.head(5), "y", task="clf", model="lgbm", metric=M.f1_macro); print("clf f1", round(f1, 3)); assert f1 > .9
# --- metrics sanity
assert M.topk_set_accuracy([[1, 2, 3]], [[3, 2, 9]], k=3) == 2 / 3
assert abs(M.chamfer([[0, 0]], [[1, 1]]) - 4.0) < 1e-9
mp, acc = M.best_label_mapping([0, 0, 1, 1, 2], [5, 5, 7, 7, 9]); assert acc == 1.0
assert M.passes("rmse", 0.7, 0.75) and not M.passes("accuracy", 0.79, 0.8)
assert abs(M.ndcg_at_k_single([3], [[1, 3, 2]]) - 1 / np.log2(3)) < 1e-9
# binary (one class) vs macro, zeros in MAPE, clustering agreement, smape: the names a statement may mean
yb, pb = [0] * 90 + [1] * 10, [0] * 85 + [1] * 5 + [1] * 7 + [0] * 3
assert abs(M.f1(yb, pb) - 0.6364) < 1e-3 and abs(M.f1_macro(yb, pb) - 0.796) < 1e-3, (M.f1(yb, pb), M.f1_macro(yb, pb))
assert abs(M.precision_pos(yb, pb) - 7 / 12) < 1e-9 and abs(M.recall_pos(yb, pb) - 0.7) < 1e-9
assert abs(M.mape([0, 1, 2], [0.1, 1.1, 2.1]) - 0.075) < 1e-9 and M.ari([0, 0, 1, 1], [5, 5, 7, 7]) == 1.0
assert M.smape([1, 0], [1, 0]) == 0.0 and abs(M.smape([100], [50]) - 2 / 3) < 1e-9 and M.REGISTRY["f1"][1] == "max"
assert M.passes("accuracy", 0.8, 0.8) and not M.passes("accuracy", 0.8, 0.8, strict=True)
# --- io.load keeps dates / times / zero-padded ids as strings (to_num would make them 2024.0 / 11.0 / 1)
open("dates.csv", "w").write("id,date,time,value\n" + "".join(f"00{i},2024-01-0{i},1{i}:30:00,{i}.5\n" for i in range(1, 6)))
dd = io.load("dates.csv")
assert dd["date"].iloc[0] == "2024-01-01" and dd["time"].iloc[0] == "11:30:00" and dd["id"].iloc[0] == "001", dd.head(2)
assert dd["value"].dtype == float and not pd.api.types.is_numeric_dtype(io.load("dates.csv", keep=["value"])["value"])
# --- cv_predict: hgb / xgb, probabilities, group split, time-ordered split (NaN oof for never-validated rows)
oofp, tpp, sc, cls = tabular.cv_predict(cdf, cdf.head(5), "y", task="clf", model="hgb", metric=M.f1_macro, return_proba=True)
assert oofp.shape == (n, 3) and tpp.shape == (5, 3) and list(cls) == [0, 1, 2] and abs(oofp.sum(1) - 1).max() < 1e-6 and sc > .9, (oofp.shape, sc)
_, _, sx = tabular.cv_predict(cdf, cdf.head(5), "y", task="clf", model="xgb", metric=M.f1_macro); print("xgb f1", round(sx, 3)); assert sx > .9
cdf["ent"] = np.arange(n) % 20
_, _, sg = tabular.cv_predict(cdf, cdf.head(5), "y", task="clf", model="lgbm", groups="ent"); assert sg > .9, sg
from sklearn.model_selection import TimeSeriesSplit
o_ts, _, s_ts = tabular.cv_predict(tr, te, "Score", features=["Temperature", "Humidity", "Veg"], model="hgb", splitter=TimeSeriesSplit(4))
assert np.isnan(o_ts[:50]).all() and not np.isnan(o_ts[-50:]).any() and s_ts < 2.0, (o_ts[:3], s_ts)
# --- cluster / PCA / hidden image
X = np.vstack([rng.normal(c, .3, (100, 5)) for c in (0, 3, 6)])
Z, sd, ev = cluster.pca_report(X); print("pca std", sd.round(2))
best, lab, _ = cluster.try_clusterers(X, ks=range(2, 6)); print("best", best); assert best[1] == 3
cluster.scatter_png(Z, "scatter.png", lab)
X2 = np.vstack([rng.normal(c, .3, (1000, 5)) for c in (0, 3, 6)])  # big: selection on a subsample, labels for all rows
best2, lab2, _ = cluster.try_clusterers(X2, ks=range(2, 5), max_rows=600)
assert best2[1] == 3 and len(lab2) == 3000 and M.ari(np.repeat([0, 1, 2], 1000), lab2) > 0.95, (best2, len(lab2))
img = np.zeros((50, 50)); img[10:40, 20:30] = 1
cluster.vector_as_image(img.ravel() + rng.normal(0, .1, 2500), "pred_img.png")
cluster.vector_as_image(np.zeros(2503), "prime.png")  # prime length: near-square padded grids instead of a crash
# --- time series panel: 60 days x 200 entities, top-10 by arrivals
days, ents = 60, 200
base = rng.uniform(50, 500, ents)
rows = [(d, e, base[e] * (1 + .3 * np.sin(d / 7 + e)) + rng.normal(0, 10)) for d in range(1, days + 1) for e in range(ents)]
p = pd.DataFrame(rows, columns=["day", "bop", "arr"]); p["occ"] = p.arr * 3 + rng.normal(0, 30, len(p))
p = ts.add_lags(p, "bop", "day", ["arr"], lags=(1,), rolls=(7,))
wins = ts.backtest_windows(p.day, horizon=5, n_windows=3); print("windows", [(int(a), list(map(int, b))) for a, b in wins])
truth = ts.topk_per_time(p, "day", "bop", "arr", k=10); pred = ts.topk_per_time(p, "day", "bop", "occ", k=10)
print("occ-only top10 acc", round(M.topk_set_accuracy([truth[d] for d in truth], [pred[d] for d in truth], 10), 3))
p["blend"] = ts.rank_blend(p, "day", {"occ": .6, "arr_rmean7": .4})
a = rng.normal(size=30); print("symmetry", ts.check_time_symmetry(a, a[::-1]))
# --- graph features on routes
pal = [1, 2, 3, 2, 1]; loop = [4, 5, 6, 4]
print(graph.path_features(pal), graph.group_features([loop, loop])["identical"], graph.overlap_with([pal], [2, 3, 9]))
G = graph.build_graph([pal, loop, [1, 4, 5]]); nf = graph.node_features(G); assert 1 in nf
# --- optimisation: TSP-ish on 60 points in 3 seconds
pts = rng.uniform(0, 100, (60, 2))
L = lambda perm: -sum(np.hypot(*(pts[perm[i]] - pts[perm[i - 1]])) for i in range(len(perm)))
start = opt.greedy_order(list(range(60)), key=lambda i: pts[i][0])
t = time.time(); best, s, it = opt.anneal(start, L, opt.two_opt_move, seconds=3)
print(f"anneal: start {-L(start):.0f} -> {-s:.0f} in {it} iters"); assert s > L(start)
# --- classical CV on synthetic 'cloud' pairs
A = np.full((200, 200, 3), 30, np.uint8); A[50:60, 70:80] = (200, 10, 10); A[120:130, 20:30] = (200, 10, 10)
B = A.copy(); A[45:65, 65:85] = 255; B[110:140, 10:40] = 255
merged = image.merge_occluded(A, B); bl = image.blobs(image.color_mask(merged, (200, 10, 10)))
print("blobs", bl); assert len(bl) == 2
print("dominant", image.dominant_colors(merged, 3))
# --- holdout: a candidate that trains through level_file() sees the REDUCED train file, the real one is untouched
from pathlib import Path
from ccckit import holdout
os.environ["CCC_LEVELS_DIR"] = os.path.abspath("levels")
Ld = Path("levels/l9"); (Ld / "in").mkdir(parents=True); (Ld / "cand" / "x").mkdir(parents=True)
pd.DataFrame({"a": [1, 2, 3], "y": [1, 2, 3]}).to_csv(Ld / "in" / "train.csv", index=False)
(Ld / "in" / "test.csv").write_text("a\n4\n")
(Ld / "cand" / "x" / "solve.py").write_text("import sys, pandas as pd\nfrom ccckit.paths import level_file\n"
                                            "print(len(pd.read_csv(level_file(9, 'in/train.csv'))), open(sys.argv[1]).read().split()[-1])\n")
sh = holdout.make(9, {"in/train.csv": pd.read_csv(Ld / "in" / "train.csv").head(2)})
got = holdout.run(9, "x", Ld / "in" / "test.csv").split()
assert got == ["2", "4"], got
assert (sh / "l9" / "in" / "test.csv").is_symlink() and (sh / "l9" / "cand").is_symlink() and len(pd.read_csv(Ld / "in" / "train.csv")) == 3
print("holdout", got)
print("SMOKE OK")
