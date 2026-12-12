"""Colony: One full-game simulator, L2 rules. Board = dict (x,y)->char like rules.py
(K/P CYAN, k/p MAGENTA). Rules (statement L1 p.5 + L2 p.3):
- turn = 2 actions, CYAN first; round = CYAN turn + MAGENTA turn.
- BODYGUARD: attacking (move or Ping shot) a Kernel that has a friendly piece on any of its 8 neighbours destroys
  ONE guard instead; the Kernel survives, the attacker stays where it was. ⚠ which guard: GUARD_ORDER (first in
  KING8 scan order) — unknown, deterministic guess.
- FIREWALL: end of rounds 8/16/24/26 (after MAGENTA) ring 0/1/2/3 disappears; pieces on it are destroyed (guards
  ignored). One Kernel destroyed → other team wins; both → MAGENTA. Removed tiles are off-board.
- KERNEL ENDGAME at the end of a turn with only the two Kernels left: Chebyshev distance <= 2 → the team that
  just finished loses; else more central ring wins; same ring → MAGENTA.
- after round 26 with no winner → MAGENTA.
Order at the end of a firewall round: endgame check first, then the firewall (as in the organisers' engine, which was only
published with level 3; during the contest this simulator guessed the opposite order)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R

FIREWALL = {8: 0, 16: 1, 24: 2, 26: 3}
MAX_ROUND = 26


def ring(x, y):
    return min(x, y, 7 - x, 7 - y)


class Game:
    def __init__(self, board, round_number=1, team="C", actions_left=2, removed=0):
        self.board = dict(board)
        self.round = round_number
        self.team = team
        self.actions_left = actions_left
        self.removed = removed  # rings < removed are gone
        self.winner = None
        self.log = []

    def alive(self, x, y):
        return 0 <= x < 8 and 0 <= y < 8 and ring(x, y) >= self.removed

    def legal(self, team=None):
        team = team or self.team
        out = []
        b = self.board
        for (x, y), c in b.items():
            if R.side(c) != team:
                continue
            if c.upper() == "K":
                for dx, dy in R.KING8:
                    t = (x + dx, y + dy)
                    if self.alive(*t) and (t not in b or R.side(b[t]) != team):
                        out.append(((x, y), t))
            elif c.upper() == "P":
                for dx, dy in R.ORTHO:
                    for k in (1, 2):
                        t = (x + dx * k, y + dy * k)
                        if not self.alive(*t) or t in b:
                            break
                        out.append(((x, y), t))
                for dx, dy in R.DIAG:
                    for k in (1, 2):
                        t = (x + dx * k, y + dy * k)
                        if not self.alive(*t):
                            break
                        if t in b:
                            if R.side(b[t]) != team:
                                out.append(((x, y), t))
                            break
        out.sort(key=lambda a: (a[0][1], a[0][0], a[1][1], a[1][0]))
        return out

    def guards(self, pos):
        c = self.board[pos]
        return [(pos[0] + dx, pos[1] + dy) for dx, dy in R.KING8
                if (pos[0] + dx, pos[1] + dy) in self.board
                and R.side(self.board[(pos[0] + dx, pos[1] + dy)]) == R.side(c)]

    def step(self, a):
        """Apply one action of the side to move; handles turn/round ends. Returns winner or None."""
        assert self.winner is None
        f, t = a
        b = self.board
        target = b.get(t)
        if target is not None and target.upper() == "K" and self.guards(t):
            del b[self.guards(t)[0]]  # bodyguard: one guard dies, attacker stays
        else:
            b[t] = b.pop(f)
            if target is not None and target.upper() == "K":
                self.winner = self.team
        self.log.append((self.team, a))
        if self.winner:
            return self.winner
        self.actions_left -= 1
        if self.actions_left == 0:
            self.end_turn()
        return self.winner

    def end_turn(self):
        finished = self.team
        if len(self.board) == 2 and R.kernel(self.board, "C") and R.kernel(self.board, "M"):
            (cx, cy), (mx, my) = R.kernel(self.board, "C"), R.kernel(self.board, "M")
            if max(abs(cx - mx), abs(cy - my)) <= 2:
                self.winner = "M" if finished == "C" else "C"
            else:
                self.winner = "C" if ring(cx, cy) > ring(mx, my) else "M"
            return
        if finished == "M":
            fw = FIREWALL.get(self.round)
            if fw is not None:
                self.removed = fw + 1
                for p in [p for p in self.board if ring(*p) <= fw]:
                    del self.board[p]
                ck, mk = R.kernel(self.board, "C"), R.kernel(self.board, "M")
                if ck is None or mk is None:
                    self.winner = "C" if ck else "M"
                    return
        if finished == "M":
            if self.round >= MAX_ROUND:
                self.winner = "M"
                return
            self.round += 1
        self.team = "M" if finished == "C" else "C"
        self.actions_left = 2
        if not self.legal():  # ⚠ no legal action: not covered by the statement; treat as loss for the stuck side
            self.winner = "C" if self.team == "M" else "M"

    def copy(self):
        g = Game(self.board, self.round, self.team, self.actions_left, self.removed)
        g.winner = self.winner
        return g
