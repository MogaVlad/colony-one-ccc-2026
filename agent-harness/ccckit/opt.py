"""Time-boxed heuristic search: greedy start + simulated annealing with pluggable moves. Score-maximising."""
import math
import random
import time


def anneal(state, score_fn, move_fn, seconds=30.0, t0=None, t1=1e-3, seed=0, log_every=0):
    """state: any object; move_fn(state, rng) -> new state (copy!); score_fn(state) -> float to MAXIMISE.
    Temperature decays geometrically from t0 to t1 over the time budget."""
    rng = random.Random(seed)
    cur, cur_s = state, score_fn(state)
    best, best_s = cur, cur_s
    if t0 is None:  # calibrate: typical |delta| of random moves
        ds = [abs(score_fn(move_fn(cur, rng)) - cur_s) for _ in range(30)]
        t0 = max(sum(ds) / len(ds), 1e-9)
    start, it = time.time(), 0
    while True:
        el = (time.time() - start) / seconds
        if el >= 1:
            break
        T = t0 * (t1 / t0) ** el
        cand = move_fn(cur, rng)
        s = score_fn(cand)
        if s >= cur_s or rng.random() < math.exp((s - cur_s) / T):
            cur, cur_s = cand, s
            if s > best_s:
                best, best_s = cand, s
        it += 1
        if log_every and it % log_every == 0:
            print(f"it={it} T={T:.4g} cur={cur_s:.4f} best={best_s:.4f}")
    return best, best_s, it


def swap_move(perm, rng):
    p = list(perm)
    i, j = rng.randrange(len(p)), rng.randrange(len(p))
    p[i], p[j] = p[j], p[i]
    return p


def two_opt_move(perm, rng):
    p = list(perm)
    i, j = sorted(rng.sample(range(len(p)), 2))
    p[i:j + 1] = reversed(p[i:j + 1])
    return p


def greedy_order(items, key):
    return sorted(items, key=key)
