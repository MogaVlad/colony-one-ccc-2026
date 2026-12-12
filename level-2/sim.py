"""Quick arena: CYAN policy (engine.best_action) vs MAGENTA (random | greedy search). Random start positions."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from engine import S, actions, apply, best_action  # noqa: E402


def start(rng):
    sq = rng.sample([(x, y) for x in range(8) for y in range(8)], 4)
    return S({sq[0]: 'CK', sq[1]: 'CP', sq[2]: 'MK', sq[3]: 'MP'})


def play(seed, opp, cb=0.15, mb=0.1):
    rng = random.Random(seed)
    s = start(rng)
    n = 0
    while not s.winner and n < 400:
        acts = actions(s)
        if not acts:
            return 'stuck', n
        if s.team == 'C':
            a = best_action(s, acts, budget=cb, max_depth=6)
        elif opp == 'random':
            a = rng.choice(acts)
        else:
            a = best_action(s, acts, budget=mb, max_depth=4)
        s = apply(s, a)
        n += 1
    return s.winner, n


if __name__ == '__main__':
    opp = sys.argv[1] if len(sys.argv) > 1 else 'greedy'
    runs = int(sys.argv[2]) if len(sys.argv) > 2 else 10
    res = [play(i, opp) for i in range(runs)]
    print(opp, 'wins', sum(r[0] == 'C' for r in res), '/', runs, res)
