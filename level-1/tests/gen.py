"""python3 gen.py <seed> [--size S] → a random SOLVABLE L1 scene board (some SAFE2 turn exists, CYAN not already
able to... anything), MAGENTA to threaten. S = extra pieces (0 = scene-1-like K vs k+p)."""
import random, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R
import brute


def gen(seed, size=0):
    rng = random.Random(seed)
    while True:
        pieces = ["K", "k", "p"] + rng.sample(["P", "p", "P", "p"], k=min(size, 4))
        cells = rng.sample([(x, y) for x in range(8) for y in range(8)], len(pieces))
        b = dict(zip(cells, pieces))
        if not R.safe(b, 0) or R.kernel(b, "M") is None:
            continue
        # MAGENTA must not already be 'to move into' a capture of an unmoved board? keep: current K threatened (a pinch)
        if R.safe(b, 2):
            continue
        r = brute.ranked(b)
        if r and r[0][0][0] == 2:  # SAFE2 exists, no instant win: tests the safety logic
            return R.fmt_board(b)


if __name__ == "__main__":
    size = int(sys.argv[sys.argv.index("--size") + 1]) if "--size" in sys.argv else 0
    sys.stdout.write(gen(int(sys.argv[1]), size))
