"""Colony: One rules engine (L2 rules: bodyguard, firewall, kernel endgame) + alpha-beta search.

Board: dict (x, y) -> piece str, team char 'C'/'M' + kind 'K'/'P' (e.g. 'CK'); x 0..7 = A..H, y 0..7 = rank 1..8.
"""
import time

K8 = [(dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
ORTH = [(1, 0), (-1, 0), (0, 1), (0, -1)]
DIAG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]
SHRINK_ROUNDS = {8: 1, 16: 2, 24: 3, 26: 4}  # end of round -> new shrink level
OTHER = {'C': 'M', 'M': 'C'}


def ring(p):
    x, y = p
    return min(x, y, 7 - x, 7 - y)  # 0 edge .. 3 centre


class S:
    __slots__ = ('pcs', 'team', 'left', 'rnd', 'shrink', 'winner')

    def __init__(self, pcs, team='C', left=2, rnd=1, shrink=0, winner=None):
        self.pcs, self.team, self.left, self.rnd, self.shrink, self.winner = pcs, team, left, rnd, shrink, winner

    def copy(self):
        return S(dict(self.pcs), self.team, self.left, self.rnd, self.shrink, self.winner)


def shrink_for_round(rnd):
    s = 0
    for r, v in SHRINK_ROUNDS.items():
        if rnd > r:
            s = max(s, v)
    return s


def inb(p, shrink):
    return shrink <= p[0] <= 7 - shrink and shrink <= p[1] <= 7 - shrink


def actions(s):
    t, pcs, sh = s.team, s.pcs, s.shrink
    out = []
    for p, pc in pcs.items():
        if pc[0] != t:
            continue
        x, y = p
        if pc[1] == 'K':
            for dx, dy in K8:
                q = (x + dx, y + dy)
                if inb(q, sh):
                    o = pcs.get(q)
                    if o is None or o[0] != t:
                        out.append((p, q))
        else:
            for dx, dy in ORTH:
                for k in (1, 2):
                    q = (x + dx * k, y + dy * k)
                    if not inb(q, sh) or q in pcs:
                        break
                    out.append((p, q))
            for dx, dy in DIAG:
                for k in (1, 2):
                    q = (x + dx * k, y + dy * k)
                    if not inb(q, sh):
                        break
                    o = pcs.get(q)
                    if o is not None:
                        if o[0] != t:
                            out.append((p, q))
                        break
    return out


def guards(pcs, p, team):
    x, y = p
    return [(x + dx, y + dy) for dx, dy in K8 if pcs.get((x + dx, y + dy), '  ')[0] == team]


def kernel(pcs, team):
    for p, pc in pcs.items():
        if pc == team + 'K':
            return p
    return None


def apply(s, a):
    """Returns new state after one action."""
    n = s.copy()
    pcs = n.pcs
    f, q = a
    pc = pcs[f]
    tgt = pcs.get(q)
    if tgt is not None:
        g = guards(pcs, q, tgt[0]) if tgt[1] == 'K' else []
        if g:
            del pcs[g[0]]  # guard destroyed, attacker stays
        else:
            del pcs[f]
            pcs[q] = pc
            if tgt[1] == 'K':
                n.winner = pc[0]
                return n
    else:
        del pcs[f]
        pcs[q] = pc
    n.left -= 1
    if n.left == 0:
        end_turn(n)
    return n


def end_turn(n):
    pcs = n.pcs
    if len(pcs) == 2:
        ck, mk = kernel(pcs, 'C'), kernel(pcs, 'M')
        if ck and mk:
            if max(abs(ck[0] - mk[0]), abs(ck[1] - mk[1])) <= 2:
                n.winner = OTHER[n.team]
            else:
                n.winner = 'C' if ring(ck) > ring(mk) else 'M'
            return
    if n.team == 'M':
        new = shrink_for_round(n.rnd + 1)
        if new != n.shrink:
            n.shrink = new
            for p in [p for p in pcs if not inb(p, new)]:
                del pcs[p]
            ck, mk = kernel(pcs, 'C'), kernel(pcs, 'M')
            if not ck:
                n.winner = 'M'
                return
            if not mk:
                n.winner = 'C'
                return
        if n.rnd >= 26:
            n.winner = 'M'
            return
        n.rnd += 1
    n.team = OTHER[n.team]
    n.left = 2


WIN = 100000


def evaluate(s):
    """CYAN-perspective static score."""
    if s.winner:
        return WIN if s.winner == 'C' else -WIN
    v = 0
    for p, pc in s.pcs.items():
        sg = 1 if pc[0] == 'C' else -1
        if pc[1] == 'P':
            v += sg * 300
        else:
            v += sg * 15 * ring(p)  # centrality matters for firewall and endgame
            v += sg * 40 * min(len(guards(s.pcs, p, pc[0])), 2)
    return v


def search(s, depth, alpha, beta, deadline):
    if s.winner or depth == 0:
        # prefer faster wins / slower losses
        return evaluate(s) + (depth if s.winner == 'C' else -depth if s.winner == 'M' else 0)
    if time.time() > deadline:
        raise TimeoutError
    acts = actions(s)
    if not acts:
        return evaluate(s)
    if s.team == 'C':
        best = -10 * WIN
        for a in acts:
            v = search(apply(s, a), depth - 1, alpha, beta, deadline)
            if v > best:
                best = v
            alpha = max(alpha, v)
            if alpha >= beta:
                break
    else:
        best = 10 * WIN
        for a in acts:
            v = search(apply(s, a), depth - 1, alpha, beta, deadline)
            if v < best:
                best = v
            beta = min(beta, v)
            if alpha >= beta:
                break
    return best


def best_action(s, legal=None, budget=1.3, max_depth=12):
    """Iterative deepening; returns the best (from, to) for the side to move (s.team)."""
    sg = 1 if s.team == 'C' else -1
    acts = legal if legal is not None else actions(s)
    deadline = time.time() + budget
    best = acts[0]
    order = list(acts)
    for d in range(1, max_depth + 1):
        try:
            scored = []
            alpha = -10 * WIN
            for a in order:
                if sg == 1:
                    v = search(apply(s, a), d - 1, alpha, 10 * WIN, deadline)
                    alpha = max(alpha, v)
                else:
                    v = -search(apply(s, a), d - 1, -10 * WIN, -alpha, deadline)
                    alpha = max(alpha, v)
                scored.append((v, a))
        except TimeoutError:
            break
        scored.sort(key=lambda z: -z[0])
        order = [a for _, a in scored]
        best = order[0]
        if scored[0][0] >= WIN:
            break
    return best


def parse_render(render):
    pcs = {}
    for line in render.splitlines():
        parts = line.split()
        if len(parts) == 9 and parts[0].isdigit():
            y = int(parts[0]) - 1
            for x, c in enumerate(parts[1:]):
                if len(c) == 2 and c[0] in 'cm' and c[1] in 'KP':
                    pcs[(x, y)] = c[0].upper() + c[1]
    return pcs


def sq(note):
    note = note.strip()
    return ('ABCDEFGH'.index(note[0].upper()), int(note[1:]) - 1)
