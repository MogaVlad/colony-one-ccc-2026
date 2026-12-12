"""Reference solver: python3 brute.py <board.txt> [--all]
Enumerates every legal 2-action CYAN turn; prints the best one (win > SAFE2 > SAFE1) as 'FROM TO' lines.
--all: list every turn with its class."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R


def classify(board, seq):
    b = R.outcome(board, seq)
    if R.kernel(b, "M") is None:
        return 3, "WIN"
    if R.safe(b, 2):
        return 2, "SAFE2"
    if R.safe(b, 1):
        return 1, "SAFE1"
    return 0, "UNSAFE"


def ranked(board):
    out = [(classify(board, s), s) for s in R.all_turns(board)]
    out.sort(key=lambda t: (-t[0][0], R.fmt_actions(t[1])))
    return out


def solve(text):
    board = R.parse_board(text)
    r = ranked(board)
    return R.fmt_actions(r[0][1]) if r else ""


if __name__ == "__main__":
    board = R.parse_board(Path(sys.argv[1]).read_text())
    if "--all" in sys.argv:
        from collections import Counter
        r = ranked(board)
        print(Counter(c[1] for c, _ in r))
        for (k, lab), s in r:
            if k >= 1:
                print(lab, R.fmt_actions(s).replace("\n", " | "))
    else:
        sys.stdout.write(solve(Path(sys.argv[1]).read_text()))
