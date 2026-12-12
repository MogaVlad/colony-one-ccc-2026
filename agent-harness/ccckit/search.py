"""Memory-safe search templates. Every search stops on its own and returns a Result instead of dying to the OOM killer.

    from ccckit.search import bfs, astar, beam, grid_bfs, grid_path, grid_astar, BitSet, Packer
    r = astar(start, neighbors, h, is_goal, deadline_s=20)  # neighbors(s) yields (s2, cost) [or (s2, cost, move)]
    r.found, r.path (states, start..goal), r.moves (moves=True), r.cost, r.reason, r.best (closest state so far)
    r.reason: goal | exhausted | max_states | memory | deadline | depth

Caps: max_states (default: the memory room / ~300 B per stored state), deadline_s, and a memory check (RSS growth
against mem_frac of the room left under our memory cap, see ccckit.par.mem_room; inside a map_cases worker the room
is split between the workers). Visited sets hold keys only (`key(state)` makes them small: tuples of ints, bytes);
paths come from parent links on the frontier nodes. For dense state spaces encode states as ints (Packer) and use
BitSet (1 bit per state) or numpy arrays instead of dicts: ~1/300 of the memory.

Grids (numpy, numba when installed): grid_bfs (multi-source distances, int32), grid_path (walk back), grid_astar
(weighted, cost of entering a cell; inf = wall).

numba tips (numba 0.68 is installed):
- @numba.njit(cache=True) on functions of numpy arrays, ints, floats, tuples. No pandas, no dicts/lists of Python
  objects, no strings in hot code. Preallocate arrays (queue = np.empty(n, np.int64)); int32/float32 halve memory.
- The first call compiles (~1 s per function); `./ccc run` uses a temp copy, so expect that once per run.
- @numba.njit(parallel=True) + numba.prange(n) for independent iterations (threads share memory; no process copies).
- Errors are cryptic: test on a tiny input without @njit first (same code runs as plain Python).
"""
from __future__ import annotations

import heapq
import time
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import count

import numpy as np

from .par import mem_room

BYTES_PER_STATE = 300  # CPython 3.12: set entry of a 3-int tuple ~150 B, dict entry ~210 B, + frontier/heap nodes


@dataclass
class Result:
    found: bool
    reason: str
    path: list = field(default_factory=list)
    moves: list = field(default_factory=list)
    cost: float | None = None
    best: object = None          # goal state, or the closest state seen (lowest h / best score)
    best_path: list = field(default_factory=list)
    expanded: int = 0
    stored: int = 0
    secs: float = 0.0

    def __repr__(self) -> str:
        return (f"Result(found={self.found}, reason={self.reason!r}, cost={self.cost}, len={len(self.path)}, "
                f"expanded={self.expanded}, stored={self.stored}, secs={self.secs:.2f})")


def _rss() -> int:
    try:
        for ln in open("/proc/self/status"):
            if ln.startswith("VmRSS:"):
                return int(ln.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


class Guard:
    """Stops a search: check(n_stored) returns None or the reason (max_states | deadline | memory)."""

    def __init__(self, max_states: int | None = None, deadline_s: float | None = None, mem_frac: float = 0.6):
        import os
        room, _ = mem_room()
        room = room * mem_frac / max(1, int(os.environ.get("CCC_PAR_SHARE") or 1))
        self.rss_limit = _rss() + room
        self.max_states = int(max_states or max(10_000, room // BYTES_PER_STATE))
        self.t0 = time.monotonic()
        self.end = self.t0 + deadline_s if deadline_s else None
        self.k = 0

    def check(self, n_stored: int) -> str | None:
        if n_stored >= self.max_states:
            return "max_states"
        self.k += 1
        if self.k & 1023:
            return None
        if self.end is not None and time.monotonic() >= self.end:
            return "deadline"
        if not self.k & 16383 and _rss() > self.rss_limit:
            return "memory"
        return None

    def secs(self) -> float:
        return time.monotonic() - self.t0


def _chain(node) -> tuple[list, list]:
    """(states, moves) from the start to node; node = (state, parent_node, move)."""
    states, moves = [], []
    while node is not None:
        states.append(node[0])
        moves.append(node[2])
        node = node[1]
    states.reverse()
    moves.reverse()
    return states, moves[1:]


def _ident(s):
    return s


def bfs(start, neighbors, is_goal=None, key=None, max_states: int | None = None, deadline_s: float | None = None,
        moves: bool = False, max_depth: int | None = None, mem_frac: float = 0.6) -> Result:
    """Breadth-first search (fewest moves). start: a state or a list of states (multi-source).
    neighbors(s) yields s2, or (s2, move) with moves=True. key(s): hashable visited key (default: the state).
    Without is_goal it explores everything reachable (r.stored = count) up to the caps."""
    key = key or _ident
    g = Guard(max_states, deadline_s, mem_frac)
    starts = start if isinstance(start, list) else [start]
    seen = {key(s) for s in starts}
    q = deque(((s, None, None), 0) for s in starts)
    expanded, reason = 0, "exhausted"
    while q:
        node, d = q.popleft()
        if is_goal is not None and is_goal(node[0]):
            p, m = _chain(node)
            return Result(True, "goal", p, m, float(d), node[0], p, expanded, len(seen), g.secs())
        if max_depth is not None and d >= max_depth:
            reason = "depth"
            continue
        expanded += 1
        for nb in neighbors(node[0]):
            s2, mv = nb if moves else (nb, None)
            k = key(s2)
            if k in seen:
                continue
            seen.add(k)
            q.append(((s2, node, mv), d + 1))
        why = g.check(len(seen))
        if why:
            reason = why
            break
    return Result(False, reason, expanded=expanded, stored=len(seen), secs=g.secs())


def astar(start, neighbors, h, is_goal, key=None, max_states: int | None = None, deadline_s: float | None = None,
          weight: float = 1.0, moves: bool = False, mem_frac: float = 0.6) -> Result:
    """A* (Dijkstra with h=lambda s: 0). neighbors(s) yields (s2, cost) or (s2, cost, move) with moves=True; costs >= 0.
    h must not overestimate for an optimal answer; weight > 1 (weighted A*) trades optimality for speed (cost at
    most weight x optimal). On a cap, r.best / r.best_path is the expanded state with the lowest h."""
    key = key or _ident
    g = Guard(max_states, deadline_s, mem_frac)
    tie = count()
    h0 = h(start)
    best_g = {key(start): 0.0}
    heap = [(weight * h0, h0, next(tie), 0.0, (start, None, None))]
    closest = (h0, heap[0][4])
    expanded, reason = 0, "exhausted"
    while heap:
        _, hn, _, gn, node = heapq.heappop(heap)
        s = node[0]
        if gn > best_g.get(key(s), float("inf")):
            continue  # stale entry
        if is_goal(s):
            p, m = _chain(node)
            return Result(True, "goal", p, m, gn, s, p, expanded, len(best_g), g.secs())
        if hn < closest[0]:
            closest = (hn, node)
        expanded += 1
        for nb in neighbors(s):
            s2, c = nb[0], nb[1]
            g2 = gn + c
            k = key(s2)
            if g2 < best_g.get(k, float("inf")):
                best_g[k] = g2
                h2 = h(s2)
                heapq.heappush(heap, (g2 + weight * h2, h2, next(tie), g2, (s2, node, nb[2] if moves else None)))
        why = g.check(len(best_g) + len(heap) // 2)
        if why:
            reason = why
            break
    bp, _ = _chain(closest[1])
    return Result(False, reason, best=closest[1][0], best_path=bp, expanded=expanded, stored=len(best_g), secs=g.secs())


def beam(start, expand, score, width: int, depth: int | None = None, is_goal=None, key=None,
         deadline_s: float | None = None, maximize: bool = False, moves: bool = False, score_many=None) -> Result:
    """Beam search: keep the `width` best states per level (lower score is better; maximize=True flips it).
    expand(s) yields s2, or (s2, move) with moves=True. score_many(list_of_states) -> array scores a whole level at
    once (numpy). Stops at the first level with a goal (best goal returned), at `depth` levels, when nothing expands,
    or at the deadline; r.best is the best state seen. Memory: O(width x branching) per level."""
    key = key or _ident
    g = Guard(None, deadline_s)
    sign = -1.0 if maximize else 1.0
    level = [(start, None, None)]
    s0 = score_many([start])[0] if score_many else score(start)
    best = (sign * s0, level[0])
    expanded, d, reason = 0, 0, "exhausted"
    while level:
        if depth is not None and d >= depth:
            reason = "depth"
            break
        kids = []
        for node in level:
            expanded += 1
            for nb in expand(node[0]):
                s2, mv = nb if moves else (nb, None)
                kids.append((s2, node, mv))
        if not kids:
            break
        d += 1
        sc = (np.asarray(score_many([k[0] for k in kids]), dtype=float) if score_many
              else np.fromiter((score(k[0]) for k in kids), float, len(kids))) * sign
        order = np.argsort(sc, kind="stable")
        level, lsc, seen = [], [], set()
        for i in order:  # best first, dedupe by key
            k = key(kids[i][0])
            if k in seen:
                continue
            seen.add(k)
            level.append(kids[i])
            lsc.append(sc[i])
            if len(level) >= width:
                break
        if lsc[0] < best[0]:
            best = (lsc[0], level[0])
        if is_goal is not None:
            gi = next((i for i, nd in enumerate(level) if is_goal(nd[0])), None)
            if gi is not None:  # the best-scored goal of the shallowest level that has one
                p, m = _chain(level[gi])
                return Result(True, "goal", p, m, float(sign * lsc[gi]), level[gi][0], p, expanded, len(level),
                              g.secs())
        if g.end is not None and time.monotonic() >= g.end:
            reason = "deadline"
            break
    p, m = _chain(best[1])
    return Result(is_goal is None, reason, p, m, float(sign * best[0]), best[1][0], p, expanded, len(level), g.secs())


# ---------------------------------------------------------------- compact state sets

class BitSet:
    """1 bit per state for int-encoded states in [0, n): 1e9 states = 125 MB. `bs.add(i)` -> True when new."""

    def __init__(self, n: int):
        self.n = int(n)
        self.b = bytearray((self.n + 7) >> 3)

    def __contains__(self, i: int) -> bool:
        return bool(self.b[i >> 3] & (1 << (i & 7)))

    def add(self, i: int) -> bool:
        m, j = 1 << (i & 7), i >> 3
        if self.b[j] & m:
            return False
        self.b[j] |= m
        return True

    def add_many(self, idx) -> np.ndarray:
        """Vectorised: mark idx (int array, no duplicates needed); returns the mask of those that were new."""
        a = np.frombuffer(self.b, np.uint8)
        idx = np.asarray(idx, np.int64)
        m = (np.uint8(1) << (idx & 7).astype(np.uint8))
        new = (a[idx >> 3] & m) == 0
        np.bitwise_or.at(a, idx >> 3, m)
        _, first = np.unique(idx, return_index=True)  # a duplicate in idx counts as new once
        once = np.zeros(len(idx), bool)
        once[first] = True
        return new & once

    def count(self) -> int:
        return int(np.unpackbits(np.frombuffer(self.b, np.uint8)).sum())


class Packer:
    """Mixed-radix int encoding of tuples of small ints: Packer((W, H, 4)).pack((x, y, d)) in [0, W*H*4)."""

    def __init__(self, dims):
        self.dims = tuple(int(x) for x in dims)
        self.n = int(np.prod(self.dims, dtype=object))
        self.mul = []
        m = 1
        for d in reversed(self.dims):
            self.mul.append(m)
            m *= d
        self.mul.reverse()

    def pack(self, t) -> int:
        return sum(int(v) * m for v, m in zip(t, self.mul))

    def unpack(self, i: int) -> tuple:
        out = []
        for d in reversed(self.dims):
            i, r = divmod(i, d)
            out.append(r)
        return tuple(reversed(out))

    def pack_many(self, arr) -> np.ndarray:
        """(k, len(dims)) int array -> (k,) int64 codes."""
        return np.asarray(arr, np.int64) @ np.asarray(self.mul, np.int64)


# ---------------------------------------------------------------- grids

_N4 = ((-1, 0), (1, 0), (0, -1), (0, 1))
_N8 = _N4 + ((-1, -1), (-1, 1), (1, -1), (1, 1))


@lru_cache(maxsize=1)
def _nb():
    """numba kernels (compiled on first use), or None without numba."""
    try:
        import numba
    except ImportError:
        return None

    @numba.njit(cache=True)
    def bfs_k(pas, srcs, dr, dc):
        H, W = pas.shape
        dist = np.full((H, W), -1, np.int32)
        q = np.empty(H * W, np.int64)
        head = tail = 0
        for k in range(srcs.shape[0]):
            r, c = srcs[k, 0], srcs[k, 1]
            if pas[r, c] and dist[r, c] < 0:
                dist[r, c] = 0
                q[tail] = r * W + c
                tail += 1
        while head < tail:
            v = q[head]
            head += 1
            r, c = v // W, v % W
            for k in range(dr.shape[0]):
                r2, c2 = r + dr[k], c + dc[k]
                if 0 <= r2 < H and 0 <= c2 < W and pas[r2, c2] and dist[r2, c2] < 0:
                    dist[r2, c2] = dist[r, c] + 1
                    q[tail] = r2 * W + c2
                    tail += 1
        return dist

    @numba.njit(cache=True)
    def astar_k(cost, sr, sc, gr, gc, dr, dc, step, hmul, diag):
        H, W = cost.shape
        g = np.full(H * W, np.inf)
        par = np.full(H * W, -1, np.int64)
        done = np.zeros(H * W, np.bool_)
        s, goal = sr * W + sc, gr * W + gc
        g[s] = 0.0
        heap = [(0.0, s)]
        while len(heap) > 0:
            f, v = heapq.heappop(heap)
            if done[v]:
                continue
            done[v] = True
            if v == goal:
                break
            r, c = v // W, v % W
            for k in range(dr.shape[0]):
                r2, c2 = r + dr[k], c + dc[k]
                if 0 <= r2 < H and 0 <= c2 < W:
                    w = cost[r2, c2]
                    if not np.isfinite(w):
                        continue
                    v2 = r2 * W + c2
                    g2 = g[v] + w * step[k]
                    if g2 < g[v2]:
                        g[v2] = g2
                        par[v2] = v
                        ar, ac = abs(r2 - gr), abs(c2 - gc)
                        hh = (max(ar, ac) + (np.sqrt(2.0) - 1.0) * min(ar, ac)) if diag else (ar + ac)
                        heapq.heappush(heap, (g2 + hmul * hh, v2))
        return g, par

    return bfs_k, astar_k


def _dirs(diag: bool):
    d = _N8 if diag else _N4
    return np.array([x for x, _ in d], np.int64), np.array([y for _, y in d], np.int64)


def grid_bfs(passable, sources, diag: bool = False) -> np.ndarray:
    """Fewest-step distances on a grid from one or more (row, col) sources; int32 array, -1 = unreachable/wall.
    O(H*W) with numba (~50M cells/s); numpy frontier fallback otherwise."""
    pas = np.ascontiguousarray(passable, dtype=np.bool_)
    srcs = np.array(sources, np.int64).reshape(-1, 2)
    dr, dc = _dirs(diag)
    k = _nb()
    if k is not None:
        return k[0](pas, srcs, dr, dc)
    H, W = pas.shape
    dist = np.full((H, W), -1, np.int32)
    front = np.zeros((H, W), bool)
    front[srcs[:, 0], srcs[:, 1]] = True
    front &= pas
    d = 0
    while front.any():
        dist[front] = d
        nxt = np.zeros_like(front)
        for a, b in zip(dr, dc):
            src = front[max(0, -a):H - max(0, a), max(0, -b):W - max(0, b)]
            nxt[max(0, a):H - max(0, -a), max(0, b):W - max(0, -b)] |= src
        front = nxt & pas & (dist < 0)
        d += 1
    return dist


def grid_path(dist: np.ndarray, target, diag: bool = False) -> list[tuple[int, int]]:
    """Shortest path source..target as (row, col) cells, walking down grid_bfs distances; [] if unreachable."""
    r, c = target
    if dist[r, c] < 0:
        return []
    H, W = dist.shape
    path = [(r, c)]
    while dist[r, c] > 0:
        for a, b in (_N8 if diag else _N4):
            r2, c2 = r + a, c + b
            if 0 <= r2 < H and 0 <= c2 < W and dist[r2, c2] == dist[r, c] - 1:
                r, c = r2, c2
                break
        path.append((r, c))
    return path[::-1]


def grid_astar(cost, start, goal, diag: bool = False) -> tuple[float, list[tuple[int, int]]]:
    """Cheapest path on a weighted grid: cost[r, c] = price of entering the cell (> 0; np.inf = wall); diagonal steps
    cost sqrt(2) x. Returns (total cost, cells start..goal), (inf, []) when unreachable. numba when installed."""
    cost = np.ascontiguousarray(cost, dtype=np.float64)
    H, W = cost.shape
    dr, dc = _dirs(diag)
    step = np.where((dr != 0) & (dc != 0), np.sqrt(2.0), 1.0)
    fin = cost[np.isfinite(cost)]
    hmul = float(fin.min()) if fin.size else 0.0  # admissible: every step costs at least the cheapest cell
    k = _nb()
    if k is not None:
        g, par = k[1](cost, int(start[0]), int(start[1]), int(goal[0]), int(goal[1]), dr, dc, step, hmul, diag)
    else:
        g = np.full(H * W, np.inf)
        par = np.full(H * W, -1, np.int64)
        s, gl = start[0] * W + start[1], goal[0] * W + goal[1]
        g[s] = 0.0
        heap, done = [(0.0, s)], np.zeros(H * W, bool)
        while heap:
            _, v = heapq.heappop(heap)
            if done[v]:
                continue
            done[v] = True
            if v == gl:
                break
            r, c = divmod(v, W)
            for a, b, st in zip(dr, dc, step):
                r2, c2 = r + a, c + b
                if 0 <= r2 < H and 0 <= c2 < W and np.isfinite(cost[r2, c2]):
                    v2 = r2 * W + c2
                    g2 = g[v] + cost[r2, c2] * st
                    if g2 < g[v2]:
                        g[v2], par[v2] = g2, v
                        ar, ac = abs(r2 - goal[0]), abs(c2 - goal[1])
                        hh = (max(ar, ac) + (2 ** .5 - 1) * min(ar, ac)) if diag else ar + ac
                        heapq.heappush(heap, (g2 + hmul * hh, v2))
    v = goal[0] * W + goal[1]
    if not np.isfinite(g[v]):
        return float("inf"), []
    path = []
    while v != -1:
        path.append((int(v // W), int(v % W)))
        v = par[v]
    return float(g[goal[0] * W + goal[1]]), path[::-1]
