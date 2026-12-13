"""Level 1 tests: python level-1/tests/test_level1.py

1. the reference engine (rules.py) agrees with the hand-derived cases in cases.json;
2. solve.py and policy.py clear the three real scenes of the level and 40 generated ones: the turn must be legal and leave
   the CYAN Kernel safe from every MAGENTA two-action reply, as judged by the independent reference engine."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import gen  # noqa: E402
import make_cases  # noqa: E402
import policy  # noqa: E402
import rules as R  # noqa: E402
import solve  # noqa: E402

BOARDS = sorted((HERE / "boards").glob("scene-*.txt"))  # the three positions recorded from the live level


def render(board):
    """The board as the game server sends it: rank label + cells like 'cK', 'mP', '..'."""
    rows = []
    for y in range(7, -1, -1):
        cells = [board.get((x, y), ".") for x in range(8)]
        rows.append(" ".join([str(y + 1)] + [".." if c == "." else ("c" if c.isupper() else "m") + c.upper() for c in cells]))
    return "\n".join(rows)


def play_policy(text):
    board, seq = R.parse_board(text), []
    for left in (2, 1):
        legal = [{"index": i, "notation": f"{R.sq(*f)} -> {R.sq(*t)}"} for i, (f, t) in enumerate(R.actions(board, "C"))]
        i = policy.decide({"render": render(board), "legal_actions": legal, "actions_left": left})["index"]
        f, t = (R.parse_sq(s.strip()) for s in legal[i]["notation"].split("->"))
        seq.append((f, t))
        board = R.outcome(board, [(f, t)])
        if R.kernel(board, "M") is None:
            break
    return seq


def main():
    scenes = [(p.stem, p.read_text()) for p in BOARDS] + [(f"gen-{s}", gen.gen(s, s % 3)) for s in range(1, 41)]
    bad = 0
    for case in make_cases.CASES:
        ok, got = make_cases.check(case)
        if not ok:
            bad += 1
            print(f"FAIL rules {case['name']}: {got}")
    for name, text in scenes:
        for who, seq in (("solve", R.parse_actions(solve.solve(text))), ("policy", play_policy(text))):
            if not R.safe(R.outcome(R.parse_board(text), seq), 2):
                bad += 1
                print(f"FAIL {who} {name}: {seq}")
    print(f"{len(make_cases.CASES)} rule cases, {len(scenes)} scenes x 2 solvers: {bad} failures")
    return bad


if __name__ == "__main__":
    sys.exit(bool(main()))
