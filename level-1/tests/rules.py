"""Colony: One rules engine (reference version, written from the statement only).

Board text (canonical, our own transcription format — the level ships no input files):
  8 lines, rank 8 first, file A..H left to right; '.' empty;
  UPPERCASE = CYAN (us), lowercase = MAGENTA. K/k = Kernel, P/p = Ping.
  Any other letter = an unknown piece: occupies its tile (blocks, can be captured), never acts.
  Lines may also be space-separated or carry rank labels ("8 . . k ..."): only the 8 cells are kept.
Squares: "A1".."H8" (file letter, rank digit), A1 bottom-left.
"""
import itertools

FILES = "ABCDEFGH"
KING8 = [(dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
ORTHO = [(1, 0), (-1, 0), (0, 1), (0, -1)]
DIAG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]


def sq(x, y):
    return f"{FILES[x]}{y + 1}"


def parse_sq(s):
    s = s.strip().upper()
    if len(s) != 2 or s[0] not in FILES or s[1] not in "12345678":
        raise ValueError(f"bad square {s!r}")
    return FILES.index(s[0]), int(s[1]) - 1


def parse_board(text):
    rows = []
    for line in text.splitlines():
        cells = [c for c in line if c == "." or c.isalpha()]
        if not cells:
            continue
        if len(cells) != 8:
            raise ValueError(f"board row needs 8 cells: {line!r}")
        rows.append(cells)
    if len(rows) != 8:
        raise ValueError(f"board needs 8 rows, got {len(rows)}")
    board = {}
    for r, cells in enumerate(rows):
        y = 7 - r
        for x, c in enumerate(cells):
            if c != ".":
                board[(x, y)] = c
    return board


def fmt_board(board):
    return "\n".join("".join(board.get((x, y), ".") for x in range(8)) for y in range(7, -1, -1)) + "\n"


def side(c):
    return "C" if c.isupper() else "M"


def on(x, y):
    return 0 <= x < 8 and 0 <= y < 8


def actions(board, team):
    """All legal single actions of `team` ('C'|'M'): list of ((fx,fy),(tx,ty))."""
    out = []
    for (x, y), c in board.items():
        if side(c) != team:
            continue
        t = c.upper()
        if t == "K":
            for dx, dy in KING8:
                nx, ny = x + dx, y + dy
                if on(nx, ny):
                    d = board.get((nx, ny))
                    if d is None or side(d) != team:
                        out.append(((x, y), (nx, ny)))
        elif t == "P":
            for dx, dy in ORTHO:  # move 1..2 orthogonally onto empty, no jumping
                for k in (1, 2):
                    nx, ny = x + dx * k, y + dy * k
                    if not on(nx, ny) or (nx, ny) in board:
                        break
                    out.append(((x, y), (nx, ny)))
            for dx, dy in DIAG:  # capture the first piece within 2 diagonally, if enemy
                for k in (1, 2):
                    nx, ny = x + dx * k, y + dy * k
                    if not on(nx, ny):
                        break
                    d = board.get((nx, ny))
                    if d is not None:
                        if side(d) != team:
                            out.append(((x, y), (nx, ny)))
                        break
    return out


def apply(board, a):
    b = dict(board)
    f, t = a
    b[t] = b.pop(f)
    return b


def kernel(board, team):
    want = "K" if team == "C" else "k"
    for p, c in board.items():
        if c == want:
            return p
    return None


def captures_kernel_in(board, attacker, n):
    """Can `attacker` capture the other side's Kernel within n of its own actions?"""
    victim = "M" if attacker == "C" else "C"
    if kernel(board, victim) is None:
        return True
    if n == 0 or kernel(board, attacker) is None:
        return False
    for a in actions(board, attacker):
        if captures_kernel_in(apply(board, a), attacker, n - 1):
            return True
    return False


def outcome(board, seq):
    """Apply CYAN's action sequence; raise ValueError on an illegal action."""
    b = board
    for i, (f, t) in enumerate(seq):
        if kernel(b, "C") is None:
            raise ValueError(f"action {i+1}: CYAN Kernel already lost")
        if kernel(b, "M") is None:
            break  # game already won: remaining actions irrelevant
        if (f, t) not in actions(b, "C"):
            raise ValueError(f"action {i+1} {sq(*f)}-{sq(*t)} is illegal")
        b = apply(b, (f, t))
    return b


def safe(board, depth=2):
    """After CYAN's turn: CYAN Kernel alive and MAGENTA cannot capture it within `depth` actions."""
    if kernel(board, "C") is None:
        return False
    if kernel(board, "M") is None:
        return True
    return not captures_kernel_in(board, "M", depth)


def all_turns(board):
    """Every 2-action CYAN turn: list of seqs."""
    out = []
    for a in actions(board, "C"):
        b1 = apply(board, a)
        if kernel(b1, "M") is None:
            out.append([a])  # win on first action; second action arbitrary
            continue
        for a2 in actions(b1, "C"):
            out.append([a, a2])
    return out


def parse_actions(text):
    """Lines like 'E4 E5', 'E4-E5', 'e4e5', 'K E4 E5' → [((x,y),(x,y)), ...]."""
    import re
    seq = []
    for line in text.splitlines():
        found = re.findall(r"[A-Ha-h][1-8]", line)
        if not found:
            if line.strip():
                raise ValueError(f"unparsed output line {line!r}")
            continue
        if len(found) != 2:
            raise ValueError(f"line needs from and to squares: {line!r}")
        seq.append((parse_sq(found[0]), parse_sq(found[1])))
    return seq


def fmt_actions(seq):
    return "".join(f"{sq(*f)} {sq(*t)}\n" for f, t in seq)
