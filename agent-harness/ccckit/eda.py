"""Two-minute EDA: prints what an agent needs to decide the approach, saves plots to look at."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd


def report(df, target=None, out_dir="eda", max_cat=20):
    out = Path(out_dir)
    out.mkdir(exist_ok=True)
    print(f"shape={df.shape}")
    print("dtypes:", dict(df.dtypes.astype(str)))
    na = df.isna().mean()
    print("NaN share:", {c: round(v, 3) for c, v in na.items() if v > 0})
    print("duplicate rows:", int(df.duplicated().sum()))
    for c in df.columns:
        s = df[c]
        if pd.api.types.is_numeric_dtype(s):
            q = s.quantile([0, .01, .5, .99, 1]).round(4).tolist()
            gaps = _gap(s.dropna())
            print(f"[num] {c}: q0/1/50/99/100={q} nunique={s.nunique()}{gaps}")
        else:
            vc = s.value_counts(dropna=False)
            print(f"[cat] {c}: nunique={s.nunique()} top={vc.head(max_cat).to_dict()}")
    if target is not None and target in df:
        y = df[target]
        known = y.notna()
        print(f"target {target}: known={int(known.sum())} missing={int((~known).sum())}")
        num = df.select_dtypes("number").drop(columns=[target], errors="ignore")
        if pd.api.types.is_numeric_dtype(y) and len(num.columns):
            corr = num[known].corrwith(y[known]).sort_values(key=abs, ascending=False)
            print("corr with target:", corr.round(3).head(15).to_dict())
    _plots(df, out, target)


def _gap(s):
    """Flags bimodal unit bugs (e.g. Celsius vs Fahrenheit, C vs K): largest gap between sorted values."""
    if len(s) < 20:
        return ""
    v = np.sort(s.values)
    d = np.diff(v)
    i = int(d.argmax())
    rng = v[-1] - v[0]
    if rng > 0 and d[i] > 0.08 * rng:
        return f"  <-- GAP between {v[i]:.3g} and {v[i+1]:.3g} (units/outliers? {i+1} vs {len(v)-i-1} rows)"
    return ""


def _plots(df, out, target):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    num = df.select_dtypes("number")
    if num.shape[1]:
        num.hist(bins=50, figsize=(min(4 * num.shape[1], 20), 3 * ((num.shape[1] + 4) // 5)))
        plt.tight_layout()
        plt.savefig(out / "hist.png", dpi=70)
        plt.close("all")
    if target in num and num.shape[1] > 1:
        cols = [c for c in num.columns if c != target][:6]
        fig, ax = plt.subplots(1, len(cols), figsize=(3 * len(cols), 3))
        for a, c in zip(np.atleast_1d(ax), cols):
            a.scatter(num[c], num[target], s=2)
            a.set_title(c)
        plt.tight_layout()
        plt.savefig(out / "vs_target.png", dpi=70)
        plt.close("all")
    print(f"plots -> {out}/ (open the PNGs: hidden messages and unit bugs show up visually)")


if __name__ == "__main__":
    from ccckit.io import load
    d = load(sys.argv[1])
    report(d, target=sys.argv[2] if len(sys.argv) > 2 else None)
