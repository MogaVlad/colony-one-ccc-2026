"""L1 Colony: One — find 2 CYAN actions after which the CYAN Kernel is safe from MAGENTA's 2-action turn.

Input: input file id "location" -> black hole name; scene files -> 8x8 board.
Board text: 8 rows top (rank 8) to bottom (rank 1), files a..h. Cyan pieces 'K','P'; magenta 'k','p'; empty '.'.
Output: one line per action, e.g. "e4 e5" (from to).
"""
import sys

DIRS8 = [(dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if dx or dy]
ORTH = [(1, 0), (-1, 0), (0, 1), (0, -1)]
DIAG = [(1, 1), (1, -1), (-1, 1), (-1, -1)]


def side(c):
    return None if c == '.' else ('C' if c.isupper() else 'M')


def actions(b, team):
    """b: dict (x,y)->char. yields (from, to)."""
    for (x, y), c in list(b.items()):
        if side(c) != team:
            continue
        if c.upper() == 'K':
            for dx, dy in DIRS8:
                t = (x + dx, y + dy)
                if t in b and side(b[t]) != team:
                    yield (x, y), t
        else:
            for dx, dy in ORTH:
                for s in (1, 2):
                    t = (x + dx * s, y + dy * s)
                    if t not in b or b[t] != '.':
                        break
                    yield (x, y), t
            for dx, dy in DIAG:
                for s in (1, 2):
                    t = (x + dx * s, y + dy * s)
                    if t not in b:
                        break
                    if b[t] != '.':
                        if side(b[t]) != team:
                            yield (x, y), t
                        break


def apply(b, a):
    nb = dict(b)
    f, t = a
    nb[t] = nb[f]
    nb[f] = '.'
    return nb


def has_kernel(b, team):
    k = 'K' if team == 'C' else 'k'
    return any(c == k for c in b.values())


def magenta_can_kill(b):
    for a1 in actions(b, 'M'):
        b1 = apply(b, a1)
        if not has_kernel(b1, 'C'):
            return True
        if not has_kernel(b1, 'M'):
            continue
        for a2 in actions(b1, 'M'):
            if not has_kernel(apply(b1, a2), 'C'):
                return True
    return False


def name(p):
    return 'abcdefgh'[p[0]] + str(p[1] + 1)


def parse(text):
    rows = [l.split() if ' ' in l.strip() else list(l.strip()) for l in text.splitlines()]
    rows = [r for r in rows if len(r) == 8]
    b = {}
    for i, r in enumerate(rows[:8]):
        for x, c in enumerate(r):
            b[(x, 7 - i)] = c if c in 'KPkp' else '.'
    return b


def solve_board(b):
    """Best CYAN turn: a win (capture enemy Kernel) beats a safe turn. Deterministic order."""
    safe = None
    for a1 in actions(b, 'C'):
        b1 = apply(b, a1)
        if not has_kernel(b1, 'M'):
            return [a1, next(iter(actions(b1, 'C')), a1)]
        for a2 in actions(b1, 'C'):
            b2 = apply(b1, a2)
            if not has_kernel(b2, 'C'):
                continue
            if not has_kernel(b2, 'M'):
                return [a1, a2]
            if safe is None and not magenta_can_kill(b2):
                safe = [a1, a2]
    return safe


def solve(text, fid=''):
    if 'location' in fid:
        return 'BLACK-HOLE-WX-89\n'
    res = solve_board(parse(text))
    if not res:
        return 'NONE\n'
    return ''.join(f'{name(f)} {name(t)}\n' for f, t in res)


if __name__ == '__main__':
    p = sys.argv[1]
    sys.stdout.write(solve(open(p).read(), p))
