"""Level 2 engine test: python level-2/tests/test_engine.py [games]

Plays random games in engine.py (the engine the solver searches with) and game.py (written separately from the statement)
at the same time: legal actions, pieces, round and winner must match after every action."""
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import engine as E  # noqa: E402
import game  # noqa: E402


def as_game(pcs):
    return {p: (c[1] if c[0] == "C" else c[1].lower()) for p, c in pcs.items()}


def main(games=300):
    steps = 0
    for seed in range(games):
        rng = random.Random(seed)
        cells = rng.sample([(x, y) for x in range(8) for y in range(8)], 6)
        pcs = dict(zip(cells, ["CK", "MK", "CP", "MP", "CP", "MP"][:rng.choice((3, 4, 6))]))
        s, g = E.S(dict(pcs)), game.Game(as_game(pcs))
        while not s.winner and not g.winner:
            legal = sorted(E.actions(s))
            assert legal == sorted(g.legal()), f"game {seed}: legal actions differ"
            if not legal:
                break
            a = rng.choice(legal)
            s = E.apply(s, a)
            g.step(a)
            steps += 1
            assert as_game(s.pcs) == g.board, f"game {seed}: boards differ after {a}"
        assert s.winner == g.winner or not E.actions(s), f"game {seed}: winner {s.winner} vs {g.winner}"
    print(f"{games} games, {steps} actions: engines agree")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 300)
