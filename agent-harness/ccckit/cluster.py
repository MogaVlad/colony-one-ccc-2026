"""Unsupervised: scale -> several clusterers -> pick by silhouette / known k; PCA & projections for 'look at it' levels."""
import numpy as np
from sklearn.cluster import DBSCAN, HDBSCAN, AgglomerativeClustering, KMeans
from sklearn.decomposition import PCA
from sklearn.metrics import silhouette_score
from sklearn.mixture import GaussianMixture
from sklearn.preprocessing import StandardScaler


def pca_report(X, n=2, scale=False):
    """Returns (projection, std of each component, explained ratio). CCC 2023a L1 asked for component stds."""
    Xs = StandardScaler().fit_transform(X) if scale else np.asarray(X, float)
    p = PCA(n_components=n).fit(Xs)
    Z = p.transform(Xs)
    return Z, np.sqrt(p.explained_variance_), p.explained_variance_ratio_


def try_clusterers(X, k=None, ks=range(2, 11), seed=0, max_rows=10_000):
    """Scale → KMeans / GMM / Ward for each k (+ HDBSCAN) → best silhouette. Returns (best key, labels for every row,
    {key: (silhouette, labels)}). Above max_rows the search runs on a random subsample (Ward and the silhouette are
    O(n²): 15k rows = 2 GB and a minute, 50k would exceed the 4 GB solver cap) and the winner labels all rows
    (KMeans / GMM: predict; Ward / HDBSCAN: nearest subsample-cluster centroid). `res` labels are the subsample's."""
    Xall = StandardScaler().fit_transform(np.asarray(X, float))
    sub = len(Xall) > max_rows
    idx = np.random.default_rng(seed).choice(len(Xall), max_rows, replace=False) if sub else None
    Xs = Xall[idx] if sub else Xall
    if sub:
        print(f"try_clusterers: {len(Xall)} rows → selecting on a {max_rows}-row subsample (max_rows)")
    sil = dict(sample_size=min(5000, len(Xs)), random_state=seed)
    res, ests = {}, {}
    for kk in ([k] if k else ks):
        for name, est in (("kmeans", KMeans(kk, n_init=10, random_state=seed)),
                          ("gmm", GaussianMixture(kk, random_state=seed)),
                          ("ward", AgglomerativeClustering(kk))):
            lab = est.fit_predict(Xs)
            res[(name, kk)] = (silhouette_score(Xs, lab, **sil) if len(set(lab)) > 1 else -1, lab)
            ests[(name, kk)] = est
    hd = HDBSCAN(min_cluster_size=max(5, len(Xs) // 100))
    lab = hd.fit_predict(Xs)
    if len(set(lab) - {-1}) > 1:
        key = ("hdbscan", len(set(lab) - {-1}))
        res[key], ests[key] = (silhouette_score(Xs, lab, **sil), lab), hd
    best = max(res, key=lambda r: res[r][0])
    for key in sorted(res, key=lambda r: -res[r][0])[:6]:
        print(key, round(res[key][0], 3))
    labels = res[best][1]
    if sub:
        est = ests[best]
        labels = est.predict(Xall) if hasattr(est, "predict") else _nearest_centroid(Xall, Xs, labels)
    return best, labels, res


def _nearest_centroid(Xall, Xs, lab):
    """Label every row of Xall by the nearest centroid of the clusters found on the subsample Xs (noise -1 ignored)."""
    ids = sorted(set(lab) - {-1})
    C = np.stack([Xs[lab == i].mean(0) for i in ids])
    d = (Xall ** 2).sum(1)[:, None] - 2 * Xall @ C.T + (C ** 2).sum(1)[None, :]  # (n, k), no n×n matrix
    return np.asarray(ids)[d.argmin(1)]


def scatter_png(Z, path="scatter.png", labels=None, s=2):
    """Save a 2-D scatter as PNG so an agent can LOOK at it (passwords/shapes hide in plots)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.figure(figsize=(8, 8))
    plt.scatter(Z[:, 0], Z[:, 1], s=s, c=labels if labels is not None else "k")
    plt.gca().set_aspect("equal", "datalim")
    plt.savefig(path, dpi=80)
    plt.close("all")
    return path


def vector_as_image(v, path="as_image.png"):
    """Reshape a 1-D prediction vector into every plausible 2-D grid and save them (CCC 2023a L7: 2500 -> 50x50)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    v = np.asarray(v, float)
    n = len(v)
    shapes = [(h, n // h) for h in range(2, int(np.sqrt(n)) + 1) if n % h == 0][-4:]
    if not shapes:  # no divisor (prime n, or a few junk rows): near-square grids, padded with blanks
        h = max(2, int(np.sqrt(n)))
        shapes = [(hh, -(-n // hh)) for hh in (h - 1, h, h + 1) if hh >= 2]
    fig, ax = plt.subplots(1, len(shapes) * 2, figsize=(5 * len(shapes) * 2, 5))
    for i, (h, w) in enumerate(shapes):
        a = np.full(h * w, np.nan)
        a[:n] = v
        ax[2 * i].imshow(a.reshape(h, w), cmap="gray"); ax[2 * i].set_title(f"{h}x{w}")
        ax[2 * i + 1].imshow(a.reshape(w, h), cmap="gray"); ax[2 * i + 1].set_title(f"{w}x{h}")
    plt.savefig(path, dpi=60)
    plt.close("all")
    return path
