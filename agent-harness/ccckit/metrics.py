"""Re-implemented contest metrics. Check each against the statement's definition before trusting it."""
import numpy as np
from scipy.optimize import linear_sum_assignment
from sklearn import metrics as skm


def rmse(y, p):
    return float(np.sqrt(np.mean((np.asarray(y, float) - np.asarray(p, float)) ** 2)))


def mae(y, p):
    return float(np.mean(np.abs(np.asarray(y, float) - np.asarray(p, float))))


def accuracy(y, p):
    return float(np.mean(np.asarray(y) == np.asarray(p)))


def f1_macro(y, p):
    return float(skm.f1_score(y, p, average="macro"))


def topk_set_accuracy(true_lists, pred_lists, k=50):
    """Mean over rows of |pred[:k] & true[:k]| / k (e.g. CCC 2025 L5 'top 50 BOPs per day')."""
    return float(np.mean([len(set(p[:k]) & set(t[:k])) / k for t, p in zip(true_lists, pred_lists)]))


def mean_sq_euclid(y_xy, p_xy):
    """Mean squared Euclidean distance between (N,2) arrays (CCC 2023b L4)."""
    d = np.asarray(y_xy, float) - np.asarray(p_xy, float)
    return float(np.mean((d ** 2).sum(axis=1)))


def chamfer(true_pts, pred_pts):
    """Symmetric squared chamfer for one sample: mean min sq-dist both ways (check if statement sums or averages)."""
    a, b = np.asarray(true_pts, float), np.asarray(pred_pts, float)
    d = ((a[:, None, :] - b[None, :, :]) ** 2).sum(-1)
    return float(d.min(1).mean() + d.min(0).mean())


def mean_chamfer(true_sets, pred_sets):
    return float(np.mean([chamfer(t, p) for t, p in zip(true_sets, pred_sets)]))


def hits_at_k(true, ranked, k=10):
    return float(np.mean([t in r[:k] for t, r in zip(true, ranked)]))


def ndcg_at_k_single(true, ranked, k=10):
    """One relevant item per query: 1/log2(rank+1) if hit."""
    out = []
    for t, r in zip(true, ranked):
        r = list(r[:k])
        out.append(1.0 / np.log2(r.index(t) + 2) if t in r else 0.0)
    return float(np.mean(out))


def map_at_k(true_sets, ranked, k=10):
    res = []
    for t, r in zip(true_sets, ranked):
        t, hits, s = set(t), 0, 0.0
        for i, x in enumerate(r[:k]):
            if x in t:
                hits += 1
                s += hits / (i + 1)
        res.append(s / min(len(t), k) if t else 0.0)
    return float(np.mean(res))


def iou(mask_true, mask_pred):
    a, b = np.asarray(mask_true, bool), np.asarray(mask_pred, bool)
    u = np.logical_or(a, b).sum()
    return float(np.logical_and(a, b).sum() / u) if u else 1.0


def best_label_mapping(y_true, clusters):
    """Hungarian match cluster ids -> labels; returns (mapping, accuracy). For 'which flock is which species'."""
    yt, yc = np.asarray(y_true), np.asarray(clusters)
    L, C = np.unique(yt), np.unique(yc)
    M = np.array([[np.sum((yc == c) & (yt == l)) for l in L] for c in C])
    r, c = linear_sum_assignment(-M)
    mapping = {C[i]: L[j] for i, j in zip(r, c)}
    return mapping, float(M[r, c].sum() / len(yt))


def mse(y, p):
    return float(np.mean((np.asarray(y, float) - np.asarray(p, float)) ** 2))


def mape(y, p):
    """Mean absolute percentage error over the rows with y != 0 (a zero cannot be scaled; check the statement's rule)."""
    y, p = np.asarray(y, float), np.asarray(p, float)
    ok = y != 0
    return float(np.mean(np.abs((y[ok] - p[ok]) / y[ok]))) if ok.any() else float("nan")


def smape(y, p):
    """Symmetric MAPE in [0, 2]: mean of 2|y-p| / (|y|+|p|); rows with y = p = 0 count as 0 (statements differ: ×100, /2)."""
    y, p = np.asarray(y, float), np.asarray(p, float)
    d = np.abs(y) + np.abs(p)
    return float(np.mean(np.where(d == 0, 0.0, 2 * np.abs(y - p) / np.where(d == 0, 1.0, d))))


def rmsle(y, p):
    y, p = np.asarray(y, float), np.asarray(p, float)
    return float(np.sqrt(np.mean((np.log1p(y) - np.log1p(p)) ** 2)))


def spearman(y, p):
    from scipy.stats import spearmanr
    return float(spearmanr(np.asarray(y, float), np.asarray(p, float)).statistic)


def pearson(y, p):
    return float(np.corrcoef(np.asarray(y, float), np.asarray(p, float))[0, 1])


def f1_micro(y, p):
    return float(skm.f1_score(y, p, average="micro"))


def f1_weighted(y, p):
    return float(skm.f1_score(y, p, average="weighted"))


def precision(y, p):
    """MACRO-averaged precision (mean over classes). "Precision of the anomaly class" is precision_pos / f1 instead."""
    return float(skm.precision_score(y, p, average="macro", zero_division=0))


def recall(y, p):
    """MACRO-averaged recall. For one class (the positives / anomalies) use recall_pos."""
    return float(skm.recall_score(y, p, average="macro", zero_division=0))


def _pos_label(y, pos_label):
    """Default positive class: the rarer label of y_true (the anomaly, the 'yes'); give pos_label when the statement names it."""
    if pos_label is not None:
        return pos_label
    vals, cnt = np.unique(np.asarray(y), return_counts=True)
    return vals[cnt.argmin()] if len(vals) > 1 else vals[0]


def f1(y, p, pos_label=None):
    """BINARY F1 of one class (default the rarer label in y_true). f1_macro averages over classes and is a different
    number (0.80 vs 0.64 on a 90/10 split): match the statement's wording before trusting either."""
    return float(skm.f1_score(y, p, pos_label=_pos_label(y, pos_label), average="binary", zero_division=0))


def precision_pos(y, p, pos_label=None):
    return float(skm.precision_score(y, p, pos_label=_pos_label(y, pos_label), average="binary", zero_division=0))


def recall_pos(y, p, pos_label=None):
    return float(skm.recall_score(y, p, pos_label=_pos_label(y, pos_label), average="binary", zero_division=0))


def balanced_accuracy(y, p):
    return float(skm.balanced_accuracy_score(y, p))


def mcc(y, p):
    return float(skm.matthews_corrcoef(y, p))


def ari(y_true, clusters):
    """Adjusted Rand index of a clustering against labels (label names irrelevant); 1 = perfect."""
    return float(skm.adjusted_rand_score(y_true, clusters))


def nmi(y_true, clusters):
    return float(skm.normalized_mutual_info_score(y_true, clusters))


def dice(mask_true, mask_pred):
    a, b = np.asarray(mask_true, bool), np.asarray(mask_pred, bool)
    s = a.sum() + b.sum()
    return float(2 * np.logical_and(a, b).sum() / s) if s else 1.0


def set_jaccard(true_items, pred_items):
    """|A ∩ B| / |A ∪ B| of two sets of ids (top-k lists, tags); for masks use iou (= jaccard in the REGISTRY)."""
    a, b = set(true_items), set(pred_items)
    return float(len(a & b) / len(a | b)) if a | b else 1.0


# name -> (function(y_true, y_pred), "min" | "max"). Intake writes these names into level.json "metric".
# precision / recall are MACRO; f1 / precision_pos / recall_pos score one (positive) class.
REGISTRY = {"rmse": (rmse, "min"), "mse": (mse, "min"), "mae": (mae, "min"), "mape": (mape, "min"),
            "smape": (smape, "min"), "rmsle": (rmsle, "min"),
            "accuracy": (accuracy, "max"), "balanced_accuracy": (balanced_accuracy, "max"),
            "f1_macro": (f1_macro, "max"), "f1_micro": (f1_micro, "max"), "f1_weighted": (f1_weighted, "max"),
            "f1": (f1, "max"), "precision": (precision, "max"), "recall": (recall, "max"),
            "precision_pos": (precision_pos, "max"), "recall_pos": (recall_pos, "max"), "mcc": (mcc, "max"),
            "auc": (skm.roc_auc_score, "max"), "logloss": (skm.log_loss, "min"), "r2": (skm.r2_score, "max"),
            "spearman": (spearman, "max"), "pearson": (pearson, "max"), "ari": (ari, "max"), "nmi": (nmi, "max"),
            "iou": (iou, "max"), "jaccard": (iou, "max"), "dice": (dice, "max"),
            "chamfer": (mean_chamfer, "min"), "msed": (mean_sq_euclid, "min"),
            "ndcg": (ndcg_at_k_single, "max"), "map_at_k": (map_at_k, "max"), "hits_at_k": (hits_at_k, "max"),
            "topk_set_accuracy": (topk_set_accuracy, "max")}


def passes(name, value, threshold, strict=False):
    """True if value beats the level threshold, honouring direction. Inclusive by default (a value AT the bar passes:
    "at least", "≥", a 100 % bar); strict=True for statements that say "more than" / "below". Keep a margin."""
    direction = REGISTRY[name][1] if name in REGISTRY else "min"
    if direction == "min":
        return value < threshold if strict else value <= threshold
    return value > threshold if strict else value >= threshold
