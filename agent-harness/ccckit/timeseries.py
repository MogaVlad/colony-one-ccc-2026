"""Panel time series (entity x time): naive baselines, lag features, recency-weighted backtests, top-K ranking."""
import numpy as np
import pandas as pd


def add_lags(df, key, time, cols, lags=(1, 2, 7), rolls=(7, 28)):
    df = df.sort_values([key, time]).copy()
    g = df.groupby(key, sort=False)
    for c in cols:
        for L in lags:
            df[f"{c}_lag{L}"] = g[c].shift(L)
        for w in rolls:
            df[f"{c}_rmean{w}"] = g[c].transform(lambda s: s.shift(1).rolling(w, min_periods=1).mean())
    return df


def backtest_windows(times, horizon, n_windows=5):
    """Most recent n_windows non-overlapping (train_end, test_range) splits. Validate on RECENT data only."""
    t = np.sort(np.unique(times))
    out = []
    for i in range(n_windows, 0, -1):
        end = len(t) - (i - 1) * horizon
        if end - horizon <= 0:
            continue
        out.append((t[end - horizon - 1], t[end - horizon:end]))
    return out


def topk_per_time(df, time, key, score, k=50, ascending=False):
    """{time: [key,...]} with ties broken by key ascending (match the statement's tie rule!)."""
    d = df.sort_values([time, score, key], ascending=[True, ascending, True])
    return {t: g[key].head(k).tolist() for t, g in d.groupby(time, sort=True)}


def rank_blend(df, time, cols_weights):
    """Average per-time percentile ranks of several signals, e.g. {'model_p': .6, 'occupancy': .4}."""
    s = 0
    for c, w in cols_weights.items():
        s = s + w * df.groupby(time)[c].rank(pct=True)
    return s


def check_time_symmetry(a, b):
    """Detect replayed/mirrored/shifted data: correlation of b against reversed and shifted a."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    res = {"same": np.corrcoef(a, b)[0, 1], "reversed": np.corrcoef(a[::-1], b)[0, 1],
           "negated": np.corrcoef(-a, b)[0, 1]}
    for s in (1, 2, 7):
        if len(a) > s + 2:
            res[f"shift{s}"] = np.corrcoef(a[:-s], b[s:])[0, 1]
    return {k: round(float(v), 4) for k, v in res.items()}
