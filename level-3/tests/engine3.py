"""Colony: One L3 engine: exact port of colony_one rules for Kernel/Ping/Exploit (+Daemon/Trace/Ice
best-effort) in env coordinates (row, col), row 0 = top. Fast dict board + alpha-beta with TT.
Board: dict (r, c) -> (team, kind); team 'C'/'M'; kind 'P','D','E','T','I','K'.
"""
from __future__ import annotations
import time
from typing import Dict, List, Optional, Tuple

Pos = Tuple[int, int]
Board = Dict[Pos, Tuple[str, str]]
Action = Tuple[Pos, Pos]

N = 8
DIAG = [(-1, -1), (-1, 1), (1, -1), (1, 1)]
ORTHO = [(-1, 0), (1, 0), (0, -1), (0, 1)]
ALL8 = ORTHO + DIAG
JUMPS = [(-2, -1), (-2, 1), (-1, -2), (-1, 2), (1, -2), (1, 2), (2, -1), (2, 1)]
NEIGH = [(dr, dc) for dr in (-1, 0, 1) for dc in (-1, 0, 1) if dr or dc]
SHRINK_ROUNDS = (8, 16, 24, 26)
SACRIFICE = {"P": 0, "E": 1, "T": 2, "D": 3, "I": 4, "K": 5}
KIND_IDX = {"P": 0, "D": 1, "E": 2, "T": 3, "I": 4, "K": 5}  # encoding plane order
IDX_KIND = {v: k for k, v in KIND_IDX.items()}
INF = 10 ** 9
WIN = 10 ** 6


def ring(p: Pos) -> int:
    """Outer ring index: 0 = edge .. 3 = central 2x2 (locked count semantics)."""
    return min(p[0], N - 1 - p[0], p[1], N - 1 - p[1])


def centre_ring(p: Pos) -> int:
    """Engine's endgame ring: 0 central .. 3 edge."""
    return int(max(abs(p[0] - 3.5), abs(p[1] - 3.5)))


def locked_rings_for(round_number: int) -> int:
    return sum(1 for r in SHRINK_ROUNDS if r < round_number)


def other(t: str) -> str:
    return "M" if t == "C" else "C"


class State:
    __slots__ = ("board", "team", "actions_left", "round", "winner", "dead")

    def __init__(self, board: Board, team="C", actions_left=2, round_number=1, winner=None, dead=None):
        self.board = board
        self.team = team
        self.actions_left = actions_left
        self.round = round_number
        self.winner = winner
        self.dead = locked_rings_for(round_number) if dead is None else dead

    def key(self):
        return (frozenset(self.board.items()), self.team, self.actions_left, self.round, self.dead)

    def open(self, p: Pos) -> bool:
        return 0 <= p[0] < N and 0 <= p[1] < N and ring(p) >= self.dead

    def kernel(self, team) -> Optional[Pos]:
        for p, (t, k) in self.board.items():
            if t == team and k == "K":
                return p
        return None

    # ------------------------------------------------------------ move gen (rules.py port)
    def piece_actions(self, pos: Pos) -> List[Action]:
        team, kind = self.board[pos]
        b = self.board
        out: List[Action] = []
        r0, c0 = pos
        if kind == "K":
            for dr, dc in ALL8:
                q = (r0 + dr, c0 + dc)
                if self.open(q):
                    occ = b.get(q)
                    if occ is None or occ[0] != team:
                        out.append((pos, q))
        elif kind == "P":
            for dr, dc in ORTHO:
                for d in range(1, 3):
                    q = (r0 + dr * d, c0 + dc * d)
                    if not self.open(q) or q in b:
                        break
                    out.append((pos, q))
            for dr, dc in DIAG:
                for d in range(1, 3):
                    q = (r0 + dr * d, c0 + dc * d)
                    if not self.open(q):
                        break
                    occ = b.get(q)
                    if occ is not None:
                        if occ[0] != team:
                            out.append((pos, q))
                        break
        elif kind == "E":
            for dr, dc in JUMPS:
                q = (r0 + dr, c0 + dc)
                if self.open(q):
                    occ = b.get(q)
                    if occ is None or occ[0] != team:
                        out.append((pos, q))
        elif kind == "D":  # slide 3 ortho, no contact capture; shoot adjacent 8
            for dr, dc in ORTHO:
                for d in range(1, 4):
                    q = (r0 + dr * d, c0 + dc * d)
                    if not self.open(q):
                        break
                    occ = b.get(q)
                    if occ is None:
                        out.append((pos, q))
                    elif occ[0] != team and d > 1:
                        out.append((pos, q))
                        break
                    else:
                        break
            for dr, dc in ALL8:
                q = (r0 + dr, c0 + dc)
                if self.open(q):
                    occ = b.get(q)
                    if occ is not None and occ[0] != team:
                        out.append((pos, q))
        elif kind == "T":  # step 1 ortho onto empty; shoot diagonal range 2..3
            for dr, dc in ORTHO:
                q = (r0 + dr, c0 + dc)
                if self.open(q) and q not in b:
                    out.append((pos, q))
            for dr, dc in DIAG:
                for d in range(1, 4):
                    q = (r0 + dr * d, c0 + dc * d)
                    if not self.open(q):
                        break
                    occ = b.get(q)
                    if occ is not None:
                        if occ[0] != team and d >= 2:
                            out.append((pos, q))
                        break
        elif kind == "I":  # slide 2 all8, contact capture
            for dr, dc in ALL8:
                for d in range(1, 3):
                    q = (r0 + dr * d, c0 + dc * d)
                    if not self.open(q):
                        break
                    occ = b.get(q)
                    if occ is None:
                        out.append((pos, q))
                    elif occ[0] != team:
                        out.append((pos, q))
                        break
                    else:
                        break
        return out

    def actions(self) -> List[Action]:
        out: List[Action] = []
        for p in sorted(self.board):  # row-major like the engine
            if self.board[p][0] == self.team:
                out.extend(self.piece_actions(p))
        return out

    def is_shot(self, a: Action) -> bool:
        kind = self.board[a[0]][1]
        if kind == "D":
            return max(abs(a[1][0] - a[0][0]), abs(a[1][1] - a[0][1])) == 1 and a[1] in self.board
        if kind == "T":
            return a[1] in self.board
        return False

    # ------------------------------------------------------------ apply (board.py port)
    def pick_guard(self, kpos: Pos, team: str) -> Optional[Pos]:
        best, bestrank = None, 99
        for dr, dc in NEIGH:
            q = (kpos[0] + dr, kpos[1] + dc)
            occ = self.board.get(q)
            if occ is not None and occ[0] == team and occ[1] != "K":
                rk = SACRIFICE.get(occ[1], 9)
                if rk < bestrank:
                    best, bestrank = q, rk
        return best

    def apply(self, a: Action) -> "State":
        b = dict(self.board)
        team = self.team
        frm, to = a
        piece = b[frm]
        target = b.get(to)
        winner = None
        shot = self.is_shot(a)
        if target is not None and target[1] == "K" and target[0] != team:
            g = self.pick_guard(to, target[0])
            if g is not None:
                del b[g]
            else:
                del b[to]
                if not shot:
                    del b[frm]
                    b[to] = piece
                winner = team
        else:
            if shot:
                del b[to]
            else:
                del b[frm]
                b[to] = piece
        nxt = State(b, team, self.actions_left - 1, self.round, winner, self.dead)
        if winner:
            return nxt
        if nxt.actions_left == 0:
            nxt._end_turn()
        return nxt

    def only_kernels(self) -> bool:
        return all(k == "K" for (_, k) in self.board.values())

    def endgame_winner(self, acting: str) -> str:
        ck, mk = self.kernel("C"), self.kernel("M")
        if ck is None or mk is None:
            return "M"
        if max(abs(ck[0] - mk[0]), abs(ck[1] - mk[1])) <= 2:
            return "C" if acting == "M" else "M"
        return "C" if centre_ring(ck) < centre_ring(mk) else "M"

    def _end_turn(self):
        acting = self.team
        active_round = self.round
        if acting == "M":
            self.round += 1
        self.team = other(acting)
        self.actions_left = 2
        if self.only_kernels():
            self.winner = self.endgame_winner(acting)
            return
        if acting == "M" and active_round in SHRINK_ROUNDS:
            k = self.dead
            self.dead = k + 1
            killed_k = []
            for p in [p for p in self.board if ring(p) == k]:
                if self.board[p][1] == "K":
                    killed_k.append(self.board[p][0])
                del self.board[p]
            if killed_k:
                self.winner = "M" if len(killed_k) == 2 else other(killed_k[0])
                return
        if not self.actions():
            # no legal action: the real env would raise; treat as loss for the side to move
            self.winner = other(self.team)

    # ------------------------------------------------------------ text
    def render(self) -> str:
        rows = []
        for r in range(N):
            cells = []
            for c in range(N):
                if ring((r, c)) < self.dead:
                    cells.append("##")
                    continue
                occ = self.board.get((r, c))
                cells.append(".." if occ is None else occ[0].lower() + occ[1])
            rows.append(f"{N - r} " + " ".join(cells))
        rows.append("  " + "  ".join("ABCDEFGH"))
        rows.append(f"{'CYAN' if self.team == 'C' else 'MAGENTA'} to move, {self.actions_left} left, round {self.round}")
        return "\n".join(rows)


# ---------------------------------------------------------------- observation <-> state
def from_observation(obs, team: str, actions_left: int, round_number: int) -> State:
    """obs: (16,8,8) canonical planes for `team`. Returns real-coordinate State."""
    board: Board = {}
    for plane in range(12):
        t = team if plane < 6 else other(team)
        kind = IDX_KIND[plane % 6]
        rows, cols = obs[plane].nonzero()
        for r, c in zip(rows.tolist(), cols.tolist()):
            if team == "M":
                r, c = N - 1 - r, N - 1 - c
            board[(r, c)] = (t, kind)
    return State(board, team, actions_left, round_number)


def to_observation(st: State):
    import numpy as np
    obs = np.zeros((16, N, N), dtype=np.float32)
    team = st.team
    for (r, c), (t, k) in st.board.items():
        if team == "M":
            r, c = N - 1 - r, N - 1 - c
        obs[(0 if t == team else 6) + KIND_IDX[k], r, c] = 1.0
    for r in range(N):
        for c in range(N):
            if ring((r, c)) < st.dead:
                rr, cc = (N - 1 - r, N - 1 - c) if team == "M" else (r, c)
                obs[12, rr, cc] = 1.0
    obs[13] = st.actions_left / 2.0
    nxt = next((s for s in SHRINK_ROUNDS if s >= st.round), None)
    obs[14] = 0.0 if nxt is None else max(0.0, min(1.0, 1.0 - (nxt - st.round) / 8))
    obs[15] = 1.0 if team == "M" else 0.0
    return obs


def action_index(a: Action, team: str) -> int:
    (fr, fc), (tr, tc) = a
    if team == "M":
        fr, fc, tr, tc = N - 1 - fr, N - 1 - fc, N - 1 - tr, N - 1 - tc
    return (fr * N + fc) * 64 + (tr * N + tc)


def index_action(idx: int, team: str) -> Action:
    f, t = divmod(idx, 64)
    fr, fc = divmod(f, N)
    tr, tc = divmod(t, N)
    if team == "M":
        fr, fc, tr, tc = N - 1 - fr, N - 1 - fc, N - 1 - tr, N - 1 - tc
    return ((fr, fc), (tr, tc))


# ---------------------------------------------------------------- evaluation
PV = {"K": 0, "P": 120, "E": 170, "T": 180, "D": 220, "I": 260}


def evaluate(st: State, team: str) -> int:
    b = st.board
    s = 0
    ck, mk = st.kernel("C"), st.kernel("M")
    nxt = next((r for r in SHRINK_ROUNDS if r >= st.round), 26)
    urgency = max(1, 9 - (nxt - st.round))  # 1..9
    burn_ring = st.dead  # ring index that burns next
    for p, (t, k) in b.items():
        v = PV.get(k, 100)
        rp = ring(p)
        if k == "K":
            v += rp * (4 + urgency) + (25 if st.pick_guard(p, t) else 0)
            if rp == burn_ring:
                v -= 8 * urgency
        else:
            v += rp * 3 - (12 * urgency if rp == burn_ring else 0)
        s += v if t == team else -v
    if ck and mk:
        d = max(abs(ck[0] - mk[0]), abs(ck[1] - mk[1]))
        my_m = sum(PV.get(k, 100) for (t, k) in b.values() if t == team and k != "K")
        en_m = sum(PV.get(k, 100) for (t, k) in b.values() if t != team and k != "K")
        if my_m > en_m:
            s += (7 - d) * 6
        elif my_m < en_m:
            s -= (7 - d) * 6
    return s


class Searcher:
    def __init__(self, time_limit=1.0, max_nodes=None):
        self.time_limit = time_limit
        self.max_nodes = max_nodes
        self.t0 = time.time()
        self.nodes = 0
        self.timed_out = False
        self.tt: Dict = {}

    def check_time(self):
        self.nodes += 1
        if self.max_nodes and self.nodes > self.max_nodes:
            self.timed_out = True
        elif (self.nodes & 127) == 0 and time.time() - self.t0 > self.time_limit:
            self.timed_out = True
        return self.timed_out

    def order(self, st, acts, pv):
        def key(a):
            if a == pv:
                return -10 ** 6
            tgt = st.board.get(a[1])
            sc = 0
            if tgt is not None:
                sc -= 500 if tgt[1] == "K" else PV.get(tgt[1], 100)
            sc -= ring(a[1]) * 2
            return sc
        return sorted(acts, key=key)

    def negamax(self, st, depth, alpha, beta, ply):
        if st.winner is not None:
            return (WIN - ply) if st.winner == st.team else -(WIN - ply)
        if depth == 0 or self.check_time():
            return evaluate(st, st.team)
        key = st.key()
        ent = self.tt.get(key)
        pv = None
        if ent is not None:
            e_depth, e_val, e_flag, e_move = ent
            pv = e_move
            if e_depth >= depth:
                if e_flag == 0:
                    return e_val
                if e_flag == 1 and e_val > alpha:
                    alpha = e_val
                elif e_flag == 2 and e_val < beta:
                    beta = e_val
                if alpha >= beta:
                    return e_val
        acts = st.actions()
        if not acts:
            return -(WIN - ply)
        a0 = alpha
        best, best_move = -INF, None
        for a in self.order(st, acts, pv):
            nxt = st.apply(a)
            if nxt.team == st.team:
                v = self.negamax(nxt, depth - 1, alpha, beta, ply + 1)
            else:
                v = -self.negamax(nxt, depth - 1, -beta, -alpha, ply + 1)
            if v > best:
                best, best_move = v, a
            if best > alpha:
                alpha = best
            if alpha >= beta or self.timed_out:
                break
        if not self.timed_out:
            flag = 0 if a0 < best < beta else (1 if best >= beta else 2)
            self.tt[key] = (depth, best, flag, best_move)
        return best

    def root(self, st: State, max_depth=8):
        """Iterative deepening. Returns (best_action, value, depth, {action: value at last complete depth})."""
        acts = st.actions()
        if not acts:
            return None, -WIN, 0, {}
        best_a, best_v, reached, scores = acts[0], -INF, 0, {}
        for depth in range(1, max_depth + 1):
            cur_a, cur_v, cur_scores = None, -INF, {}
            alpha, beta = -INF, INF
            for a in self.order(st, acts, best_a):
                nxt = st.apply(a)
                if nxt.team == st.team:
                    v = self.negamax(nxt, depth - 1, alpha, beta, 1)
                else:
                    v = -self.negamax(nxt, depth - 1, -beta, -alpha, 1)
                if self.timed_out:
                    break
                cur_scores[a] = v
                if v > cur_v:
                    cur_v, cur_a = v, a
                if v > alpha:
                    alpha = v
            if self.timed_out:
                break
            best_a, best_v, reached, scores = cur_a, cur_v, depth, cur_scores
            if abs(best_v) >= WIN - 200:
                break
        return best_a, best_v, reached, scores


def choose(st: State, time_limit=1.0, max_depth=8, max_nodes=None):
    s = Searcher(time_limit, max_nodes)
    return s.root(st, max_depth)
