"""Sim MAGENTA opponents for the arena. Each: fn(game, rng) -> action for game.team == 'M'.
The real MAGENTA AI is unknown (L1 logs: mK E8->E7->E8 shuffle when nothing to do)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R


def rand(g, rng):
    return rng.choice(g.legal())


def _material(b, team):
    v = {"K": 0, "P": 3}
    return sum(v.get(c.upper(), 1) * (1 if R.side(c) == team else -1) for c in b.values())


def greedy(g, rng):
    """Capture the Kernel if one action does it, else the action with best material, ties random."""
    best, bs = [], None
    for a in g.legal():
        h = g.copy(); h.step(a)
        s = 1000 if h.winner == g.team else (-1000 if h.winner else _material(h.board, g.team))
        if bs is None or s > bs:
            best, bs = [a], s
        elif s == bs:
            best.append(a)
    return rng.choice(best)


def _opp_can_win_in(g, n):
    """Can the side to move in g win within its next n actions (stopping at its turn end)?"""
    me = g.team
    for a in g.legal():
        h = g.copy(); h.step(a)
        if h.winner == me:
            return True
        if not h.winner and n > 1 and h.team == me and _opp_can_win_in(h, n - 1):
            return True
    return False


def safe(g, rng):
    """Turn-level: win now if possible; else pick an action whose whole turn can end with no CYAN win next turn,
    preferring material. Plays the first action of the best 2-action plan."""
    me = g.team
    best, bs = [], None
    for a in g.legal():
        h = g.copy(); h.step(a)
        if h.winner == me:
            return a
        if h.winner:
            continue
        conts = [h] if h.team != me else []
        if h.team == me:
            for a2 in h.legal():
                h2 = h.copy(); h2.step(a2)
                if h2.winner == me:
                    return a
                if not h2.winner:
                    conts.append(h2)
        sc = None
        for h2 in conts:
            s = _material(h2.board, me) - (100 if _opp_can_win_in(h2, 2) else 0)
            sc = s if sc is None else max(sc, s)
        if sc is None:
            sc = -1000
        if bs is None or sc > bs:
            best, bs = [a], sc
        elif sc == bs:
            best.append(a)
    return rng.choice(best) if best else rng.choice(g.legal())


OPPONENTS = {"random": rand, "greedy": greedy, "safe": safe}
