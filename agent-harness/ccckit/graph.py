"""Paths / sequences / graphs: structural features that beat ML when the statement describes behaviour in prose."""
from collections import Counter

import networkx as nx
import numpy as np


def parse_path(s):
    return [int(x) for x in str(s).split()]


def path_features(p):
    """Rule-friendly features of one route (palindrome = 'flies back the same way', closed loop, revisits...)."""
    n = len(p)
    return {
        "len": n,
        "unique": len(set(p)),
        "closed": float(n > 1 and p[0] == p[-1]),
        "palindrome": float(p == p[::-1]),
        "revisit_ratio": 1 - len(set(p)) / max(n, 1),
        "max_repeat": max(Counter(p).values()) if p else 0,
    }


def group_features(paths):
    """Features of a group (flock) of paths: shared prefix/suffix, identical routes, pairwise overlap."""
    sets = [set(p) for p in paths]
    inter = set.intersection(*sets) if sets else set()
    union = set.union(*sets) if sets else set()
    pref = 0
    while paths and all(len(p) > pref for p in paths) and len({p[pref] for p in paths}) == 1:
        pref += 1
    feats = {"n": len(paths), "jaccard_all": len(inter) / max(len(union), 1),
             "identical": float(len({tuple(p) for p in paths}) == 1), "shared_prefix": pref,
             "same_start": float(len({p[0] for p in paths}) == 1) if paths else 0.0}
    pf = [path_features(p) for p in paths]
    for k in pf[0] if pf else []:
        v = [d[k] for d in pf]
        feats[f"{k}_mean"], feats[f"{k}_std"] = float(np.mean(v)), float(np.std(v))
    return feats


def edges_of(p):
    return set(zip(p, p[1:])) | set(zip(p[1:], p))


def overlap_with(reference_paths, p):
    """Share of p's undirected edges lying on any reference path (e.g. predator on prey routes)."""
    ref = set().union(*(edges_of(r) for r in reference_paths)) if reference_paths else set()
    e = edges_of(p)
    return len(e & ref) / max(len(e), 1)


def build_graph(paths, directed=True):
    G = nx.DiGraph() if directed else nx.Graph()
    for p in paths:
        for a, b in zip(p, p[1:]):
            w = G[a][b]["weight"] + 1 if G.has_edge(a, b) else 1
            G.add_edge(a, b, weight=w)
    return G


def node_features(G):
    pr = nx.pagerank(G, weight="weight")
    return {n: {"in": G.in_degree(n) if G.is_directed() else G.degree(n),
                "out": G.out_degree(n) if G.is_directed() else G.degree(n),
                "pagerank": pr[n]} for n in G.nodes}
