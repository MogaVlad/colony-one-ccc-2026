"""Tabular baselines: always run the linear model AND the GBDT; submit whichever passes first."""
import re

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression, RidgeCV
from sklearn.model_selection import GroupKFold, KFold, StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from ccckit._optional import N_JOBS


def split_known(df, target):
    known = df[target].notna()
    return df[known].reset_index(drop=True), df[~known].reset_index(drop=True)


def _prep(X):
    cats = [c for c in X.columns if not pd.api.types.is_numeric_dtype(X[c])]
    nums = [c for c in X.columns if c not in cats]
    return ColumnTransformer([
        ("n", make_pipeline(SimpleImputer(strategy="median"), StandardScaler()), nums),
        ("c", make_pipeline(SimpleImputer(strategy="most_frequent"),
                            OneHotEncoder(handle_unknown="ignore", min_frequency=5)), cats)])


def cv_predict(train, test, target, features=None, task="reg", model="lgbm", folds=5, seed=0, metric=None,
               groups=None, splitter=None, return_proba=False, params=None):
    """K-fold CV -> (oof, test_pred averaged over folds, cv_score). task: 'reg' | 'clf'.
    model: 'lgbm' | 'hgb' (sklearn HistGradientBoosting: NaN + categories natively) | 'xgb' | 'linear'.
    groups: column name or array -> GroupKFold (entity panels: no entity in both train and validation rows).
    splitter: any sklearn splitter used as is, e.g. TimeSeriesSplit(5) on time-sorted rows; rows no fold validates get
    NaN in oof and are left out of the score. return_proba (clf): (oof_proba (n, C), test_proba (m, C), score, classes)
    instead of labels (threshold tuning, blending). params: extra model keyword arguments, e.g.
    {"class_weight": "balanced"} (lgbm / linear) or {"n_estimators": 2000}."""
    features = features or [c for c in train.columns if c != target and c != groups]
    X, y, Xt = train[features].copy(), train[target].values, test[features].copy()
    g = np.asarray(train[groups]) if isinstance(groups, str) else (None if groups is None else np.asarray(groups))
    safe = [re.sub(r"[^0-9A-Za-z_]+", "_", str(c)).strip("_") or f"f{i}" for i, c in enumerate(features)]
    safe = [f"{c}_{i}" if safe.count(c) > 1 else c for i, c in enumerate(safe)]  # LightGBM rejects [ ] " : , etc.
    X.columns, Xt.columns = safe, safe
    for c in X.columns:  # LightGBM / HGB / XGB want category dtype for strings (same categories in train and test)
        if not pd.api.types.is_numeric_dtype(X[c]):
            cat = pd.CategoricalDtype(sorted(set(X[c].dropna()) | set(Xt[c].dropna())))
            X[c], Xt[c] = X[c].astype(cat), Xt[c].astype(cat)
    classes = np.unique(y) if task == "clf" else None
    y_fit = np.searchsorted(classes, y) if task == "clf" else y  # integer codes: predict_proba columns line up for every model
    if splitter is None:
        if g is not None:
            try:
                splitter = GroupKFold(folds, shuffle=True, random_state=seed)
            except TypeError:  # older sklearn: no shuffle
                splitter = GroupKFold(folds)
        else:
            splitter = (StratifiedKFold if task == "clf" else KFold)(folds, shuffle=True, random_state=seed)
    oof = np.full((len(X), len(classes)) if task == "clf" else len(X), np.nan)
    tp = np.zeros((len(Xt), len(classes)) if task == "clf" else len(Xt))
    nf = 0
    for tr, va in splitter.split(X, y_fit, groups=g):
        m = _make(model, task, X, seed, params)
        m.fit(X.iloc[tr], y_fit[tr])
        nf += 1
        if task == "clf":
            cols = np.asarray(m.classes_, int)  # a fold may lack a rare class: fill only the columns it knows
            oof[va] = 0.0
            oof[np.ix_(va, cols)] = m.predict_proba(X.iloc[va])
            tp[:, cols] += m.predict_proba(Xt)
        else:
            oof[va] = m.predict(X.iloc[va])
            tp += m.predict(Xt)
    tp /= max(nf, 1)
    seen = ~np.isnan(oof[:, 0] if task == "clf" else oof)
    if task == "clf":
        oof_lab = classes[np.nan_to_num(oof).argmax(1)]
        tp_lab = classes[tp.argmax(1)]
        score = metric(y[seen], oof_lab[seen]) if metric else float(np.mean(oof_lab[seen] == y[seen]))
        return (oof, tp, score, classes) if return_proba else (oof_lab, tp_lab, score)
    score = metric(y[seen], oof[seen]) if metric else float(np.sqrt(np.mean((oof[seen] - y[seen]) ** 2)))
    return oof, tp, score


def _make(model, task, X, seed=0, params=None):
    p = dict(params or {})
    if model == "linear":
        est = RidgeCV(alphas=np.logspace(-3, 3, 13), **p) if task == "reg" else LogisticRegression(max_iter=2000, C=1.0, **p)
        return make_pipeline(_prep(X), est)
    if model == "lgbm":
        import lightgbm as lgb
        kw = dict(n_estimators=600, learning_rate=0.03, num_leaves=31, subsample=0.8, subsample_freq=1,
                  colsample_bytree=0.8, min_child_samples=10, verbose=-1, n_jobs=N_JOBS, random_state=seed, **p)
        return lgb.LGBMRegressor(**kw) if task == "reg" else lgb.LGBMClassifier(**kw)
    if model == "hgb":  # no extra package; NaN and pandas categories handled natively
        from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
        kw = dict(max_iter=400, learning_rate=0.05, categorical_features="from_dtype", random_state=seed, **p)
        return HistGradientBoostingRegressor(**kw) if task == "reg" else HistGradientBoostingClassifier(**kw)
    if model == "xgb":
        import xgboost as xgb
        kw = dict(n_estimators=600, learning_rate=0.03, max_depth=6, subsample=0.8, colsample_bytree=0.8,
                  tree_method="hist", enable_categorical=True, n_jobs=N_JOBS, random_state=seed, **p)
        return xgb.XGBRegressor(**kw) if task == "reg" else xgb.XGBClassifier(**kw)
    raise ValueError(f"model {model!r}: use 'lgbm', 'hgb', 'xgb' or 'linear'")


def quick_compare(train, test, target, task="reg", metric=None, **kw):
    """Runs linear + lgbm, prints CV, returns dict name -> (oof, test_pred, score)."""
    out = {}
    for name in ("linear", "lgbm"):
        out[name] = cv_predict(train, test, target, task=task, model=name, metric=metric, **kw)
        print(f"{name:7s} CV = {out[name][2]:.4f}")
    return out
