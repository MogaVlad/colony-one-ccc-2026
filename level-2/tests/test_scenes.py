"""Plays the two positions recorded from the live level: python level-2/tests/test_scenes.py [games]

CYAN is the solver; MAGENTA plays at random, then with a shallow search. CYAN has to win every game."""
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import engine as E  # noqa: E402
import rules as R  # noqa: E402


def play(pieces, opponent, seed):
    rng, s = random.Random(seed), E.S(dict(pieces))
    while not s.winner:
        legal = E.actions(s)
        if not legal:
            break
        if s.team == "C":
            a = E.best_action(s, legal, budget=0.5)
        else:
            a = rng.choice(legal) if opponent == "random" else E.best_action(s, legal, budget=0.2, max_depth=5)
        s = E.apply(s, a)
    return s.winner, s.rnd


def main(games=3):
    lost = 0
    for path in sorted((HERE / "boards").glob("scene-*.txt")):
        board = R.parse_board(path.read_text())
        pieces = {p: ("C" if c.isupper() else "M") + c.upper() for p, c in board.items() if c != "."}
        for opponent in ("random", "search"):
            results = [play(pieces, opponent, seed) for seed in range(games)]
            won = sum(w == "C" for w, _ in results)
            lost += games - won
            print(f"{path.stem} vs {opponent}: {won}/{games} won, rounds {[r for _, r in results]}")
    return lost


if __name__ == "__main__":
    sys.exit(bool(main(int(sys.argv[1]) if len(sys.argv) > 1 else 3)))
