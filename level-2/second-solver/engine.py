"""Colony: One full-rules engine (L2: bodyguard, firewall, kernel endgame) + alpha-beta search. Pure python.

Board: dict (x, y) -> (team, kind); x 0..7 = A..H, y 0..7 = ranks 1..8. team 'C' (CYAN) / 'M' (MAGENTA).
Kinds: 'K' kernel, 'P' ping; anything else = immobile blocker (can be captured).
State: (board, team_to_move, actions_left, round_number, winner). A turn is 2 actions; round = C turn then M turn.
Ring index of a tile r = min(x, 7-x, y, 7-y): 0 edge .. 3 central 2x2. Firewall after MAGENTA's turn of rounds
8/16/24/26 removes ring 0/1/2/3 (pieces on it destroyed). Tiles with ring < dead_rings are gone.
"""
from __future__ import annotations
import time
from typing import Dict, List, Optional, Tuple

Pos = Tuple[int, int]
Board = Dict[Pos, Tuple[str, str]]
Action = Tuple[Pos, Pos]

KING8 = [(dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
ORTHO = [(0, 1), (0, -1), (-1, 0), (1, 0)]
DIAG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]
PING_RANGE = 2
FIREWALL_ROUNDS = {8: 1, 16: 2, 24: 3, 26: 4}  # round -> dead_rings after MAGENTA's turn
MAX_ROUND = 26
INF = 10 ** 9
WIN = 10 ** 6
FILES = "ABCDEFGH"


def ring(p: Pos) -> int:
    return min(p[0], 7 - p[0], p[1], 7 - p[1])


def dead_rings_for(round_number: int) -> int:
    """Rings already removed when round `round_number` is being played."""
    d = 0
    for r, k in FIREWALL_ROUNDS.items():
        if round_number > r:
            d = max(d, k)
    return d


def sq(p: Pos) -> str:
    return FILES[p[0]] + str(p[1] + 1)


def parse_sq(s: str) -> Pos:
    s = s.strip().upper()
    return (FILES.index(s[0]), int(s[1]) - 1)


def other(t: str) -> str:
    return "M" if t == "C" else "C"


def cheb(a: Pos, b: Pos) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))


class State:
    __slots__ = ("board", "team", "actions_left", "round", "winner", "dead")

    def __init__(self, board: Board, team: str = "C", actions_left: int = 2, round_number: int = 1,
                 winner: Optional[str] = None, dead: Optional[int] = None):
        self.board = board
        self.team = team
        self.actions_left = actions_left
        self.round = round_number
        self.winner = winner
        self.dead = dead_rings_for(round_number) if dead is None else dead

    def key(self):
        return (frozenset(self.board.items()), self.team, self.actions_left, self.round, self.dead)

    def alive(self, p: Pos) -> bool:
        return 0 <= p[0] < 8 and 0 <= p[1] < 8 and ring(p) >= self.dead

    def kernel(self, team: str) -> Optional[Pos]:
        for p, (t, k) in self.board.items():
            if t == team and k == "K":
                return p
        return None

    def guards(self, kpos: Pos, team: str) -> List[Pos]:
        out = []
        for dx, dy in KING8:
            q = (kpos[0] + dx, kpos[1] + dy)
            occ = self.board.get(q)
            if occ is not None and occ[0] == team:
                out.append(q)
        return out

    # ------------------------------------------------------------ move generation
    def piece_actions(self, pos: Pos) -> List[Action]:
        team, kind = self.board[pos]
        out: List[Action] = []
        b = self.board
        if kind == "K":
            for dx, dy in KING8:
                q = (pos[0] + dx, pos[1] + dy)
                if not self.alive(q):
                    continue
                occ = b.get(q)
                if occ is None or occ[0] != team:
                    out.append((pos, q))
        elif kind == "P":
            for dx, dy in ORTHO:
                for d in range(1, PING_RANGE + 1):
                    q = (pos[0] + dx * d, pos[1] + dy * d)
                    if not self.alive(q) or q in b:
                        break
                    out.append((pos, q))
            for dx, dy in DIAG:
                for d in range(1, PING_RANGE + 1):
                    q = (pos[0] + dx * d, pos[1] + dy * d)
                    if not self.alive(q):
                        break
                    occ = b.get(q)
                    if occ is not None:
                        if occ[0] != team:
                            out.append((pos, q))
                        break
        return out

    def actions(self) -> List[Action]:
        out: List[Action] = []
        for p, (t, k) in self.board.items():
            if t == self.team:
                out.extend(self.piece_actions(p))
        return out

    # ------------------------------------------------------------ apply
    def apply(self, a: Action) -> "State":
        """Apply one action by self.team; handles guard, capture, turn end, endgame, firewall."""
        b = dict(self.board)
        team = self.team
        frm, to = a
        piece = b[frm]
        target = b.get(to)
        winner = None
        if target is not None and target[1] == "K" and target[0] != team:
            g = self.guards(to, target[0])
            if g:
                # bodyguard: one guard destroyed, attacker stays (deterministic choice: first in sorted order)
                del b[sorted(g)[0]]
            else:
                del b[to]
                del b[frm]
                b[to] = piece
                winner = team
        else:
            del b[frm]
            b[to] = piece  # capture (ping/blocker) or plain move
        nxt = State(b, team, self.actions_left - 1, self.round, winner, self.dead)
        if winner:
            return nxt
        if nxt.actions_left == 0:
            nxt._end_turn()
        return nxt

    def _end_turn(self):
        team = self.team
        # kernel endgame
        if len(self.board) == 2 and all(k == "K" for (_, k) in self.board.values()):
            ck, mk = self.kernel("C"), self.kernel("M")
            if ck and mk:
                if cheb(ck, mk) <= 2:
                    self.winner = other(team)
                else:
                    rc, rm = ring(ck), ring(mk)
                    self.winner = "C" if rc > rm else "M"
                return
        if team == "M":
            # end of round
            k = FIREWALL_ROUNDS.get(self.round)
            if k is not None:
                self.dead = k
                for p in [p for p in self.board if ring(p) < k]:
                    del self.board[p]
                ck, mk = self.kernel("C"), self.kernel("M")
                if ck is None and mk is None:
                    self.winner = "M"
                    return
                if ck is None:
                    self.winner = "M"
                    return
                if mk is None:
                    self.winner = "C"
                    return
            self.round += 1
            if self.round > MAX_ROUND:
                self.winner = "M"
                return
        self.team = other(team)
        self.actions_left = 2
        if not self.actions():
            # cannot act: treat as pass of the whole turn (rules do not say; rare)
            self.actions_left = 0
            self._end_turn()

    # ------------------------------------------------------------ text
    def render(self) -> str:
        rows = []
        for y in range(7, -1, -1):
            cells = []
            for x in range(8):
                if ring((x, y)) < self.dead:
                    cells.append("##")
                    continue
                occ = self.board.get((x, y))
                cells.append(".." if occ is None else (occ[0].lower() + occ[1]))
            rows.append(f"{y + 1} " + " ".join(cells))
        rows.append("  " + "  ".join(FILES))
        rows.append(f"{'CYAN' if self.team == 'C' else 'MAGENTA'} to move, {self.actions_left} action(s) left, round {self.round}")
        return "\n".join(rows)


def parse_render(text: str) -> State:
    """Parse the game's `render` text (or w5 canonical boards). Reads 'cK/mP' tokens or K/k letters,
    and the trailing 'X to move, N action(s) left, round R' line when present."""
    import re
    board: Board = {}
    rows = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        toks = s.split()
        if [t.upper() for t in toks] == list(FILES) or "".join(toks).upper() == FILES:
            continue
        if toks and toks[0].isdigit() and len(toks[0]) == 1:
            toks = toks[1:]
        if len(toks) == 8 and all(len(t) == 2 for t in toks):
            rows.append(toks)
        elif len(toks) == 1 and len(toks[0]) == 8:
            rows.append(list(toks[0]))
        elif len(toks) == 8 and all(len(t) == 1 for t in toks):
            rows.append(toks)
    if len(rows) < 8:
        raise ValueError("render: need 8 rows")
    rows = rows[-8:]
    for i, toks in enumerate(rows):
        y = 7 - i
        for x, t in enumerate(toks):
            if t in ("..", ".", "##", "--", "xx", "XX"):
                continue
            if len(t) == 2:
                team = "C" if t[0].lower() == "c" else "M"
                kind = t[1].upper()
            else:
                team = "C" if t.isupper() else "M"
                kind = t.upper()
            board[(x, y)] = (team, kind)
    m = re.search(r"(CYAN|MAGENTA) to move,\s*(\d+) action\(s\) left,\s*round (\d+)", text)
    if m:
        return State(board, "C" if m.group(1) == "CYAN" else "M", int(m.group(2)), int(m.group(3)))
    return State(board, "C", 2, 1)


def notation(a: Action) -> str:
    return f"{sq(a[0])} -> {sq(a[1])}"


def parse_notation(s: str) -> Action:
    p = [t for t in s.replace("->", " ").replace("x", " ").split() if t]
    return (parse_sq(p[0]), parse_sq(p[1]))


# ---------------------------------------------------------------- evaluation
PV = {"K": 0, "P": 120}


def evaluate(st: State, team: str) -> int:
    """Static score for `team` (game not over)."""
    b = st.board
    s = 0
    ck, mk = st.kernel("C"), st.kernel("M")
    kp = {"C": ck, "M": mk}
    for p, (t, k) in b.items():
        v = PV.get(k, 40)
        s += v if t == team else -v
    # ring centrality: weight grows as the next firewall approaches
    nxt = min((r for r in FIREWALL_ROUNDS if r >= st.round), default=26)
    urgency = max(1, 9 - (nxt - st.round))  # 1..9
    for t, kpos in kp.items():
        if kpos is None:
            continue
        v = ring(kpos) * (4 + urgency)
        # piece about to burn and must leave: strong penalty if it sits on the ring to be removed soon
        if ring(kpos) < FIREWALL_ROUNDS.get(nxt, 4):
            v -= 6 * urgency
        guarded = 25 if st.guards(kpos, t) else 0
        v += guarded
        s += v if t == team else -v
    # ping centrality too (burning pings = losing the endgame)
    for p, (t, k) in b.items():
        if k == "P":
            v = ring(p) * 3 - (12 * urgency if ring(p) < FIREWALL_ROUNDS.get(nxt, 4) else 0)
            s += v if t == team else -v
    # CYAN must win actively: ties / no-result go to MAGENTA. Reward closeness when we out-gun them.
    if ck and mk:
        d = cheb(ck, mk)
        my_p = sum(1 for (t, k) in b.values() if t == team and k == "P")
        en_p = sum(1 for (t, k) in b.values() if t != team and k == "P")
        if my_p > en_p:
            s += (7 - d) * 6
        elif my_p < en_p:
            s -= (7 - d) * 6
    # MAGENTA wins on the clock: as CYAN, standing still is losing. Small bias per remaining round.
    if team == "C":
        s -= (MAX_ROUND - st.round) * 0 + 0
    return s


# ---------------------------------------------------------------- search
class Searcher:
    def __init__(self, time_limit: float = 1.4):
        self.time_limit = time_limit
        self.t0 = time.time()
        self.nodes = 0
        self.timed_out = False
        self.tt: Dict = {}

    def check_time(self):
        self.nodes += 1
        if (self.nodes & 127) == 0 and time.time() - self.t0 > self.time_limit:
            self.timed_out = True
        return self.timed_out

    def order(self, st: State, acts: List[Action], pv: Optional[Action]):
        def key(a):
            if a == pv:
                return -10 ** 6
            tgt = st.board.get(a[1])
            sc = 0
            if tgt is not None:
                sc -= 500 if tgt[1] == "K" else 150
            sc -= ring(a[1]) * 2
            return sc
        return sorted(acts, key=key)

    def negamax(self, st: State, depth: int, alpha: int, beta: int, ply: int) -> int:
        if st.winner is not None:
            return (WIN - ply) if st.winner == st.team else -(WIN - ply)
        if depth == 0:
            return evaluate(st, st.team)
        if self.check_time():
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
            return evaluate(st, st.team)
        a0 = alpha
        best = -INF
        best_move = None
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
            if alpha >= beta:
                break
            if self.timed_out:
                break
        if not self.timed_out:
            flag = 0 if a0 < best < beta else (1 if best >= beta else 2)
            self.tt[key] = (depth, best, flag, best_move)
        return best

    def best_action(self, st: State, max_depth: int = 8, legal: Optional[List[Action]] = None):
        """Iterative deepening at action level. Returns (action, value, depth_reached, pv_line)."""
        acts = st.actions()
        if legal is not None:
            ls = set(legal)
            acts = [a for a in acts if a in ls] or list(legal)
        if not acts:
            return None, 0, 0, []
        best_a, best_v, reached = acts[0], -INF, 0
        for depth in range(1, max_depth + 1):
            cur_a, cur_v = None, -INF
            alpha, beta = -INF, INF
            for a in self.order(st, acts, best_a):
                nxt = st.apply(a)
                if nxt.team == st.team:
                    v = self.negamax(nxt, depth - 1, alpha, beta, 1)
                else:
                    v = -self.negamax(nxt, depth - 1, -beta, -alpha, 1)
                if self.timed_out:
                    break
                if v > cur_v:
                    cur_v, cur_a = v, a
                if v > alpha:
                    alpha = v
            if self.timed_out:
                if cur_a is not None and cur_v > best_v and reached == 0:
                    best_a, best_v = cur_a, cur_v
                break
            best_a, best_v, reached = cur_a, cur_v, depth
            if abs(best_v) >= WIN - 200:
                break
        return best_a, best_v, reached, self.pv_line(st, best_a)

    def pv_line(self, st: State, a: Optional[Action], n: int = 6):
        line = []
        cur = st
        while a is not None and len(line) < n:
            line.append(notation(a))
            cur = cur.apply(a)
            if cur.winner is not None:
                break
            ent = self.tt.get(cur.key())
            a = ent[3] if ent else None
        return line


def choose(st: State, time_limit: float = 1.4, max_depth: int = 10, legal: Optional[List[Action]] = None):
    s = Searcher(time_limit)
    a, v, d, pv = s.best_action(st, max_depth, legal)
    return a, v, d, pv, s.nodes
