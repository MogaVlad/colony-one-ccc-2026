"""L1 policy: game state JSON (render + legal_actions) -> {"index": i}.

Plan: win (capture mK) > keep cK safe from every MAGENTA 2-action reply. Engine in solve.py.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from solve import apply, actions, has_kernel, magenta_can_kill  # noqa: E402

def parse_render(render):
    b = {}
    for line in render.splitlines():
        parts = line.split()
        if len(parts) == 9 and parts[0].isdigit():
            y = int(parts[0]) - 1
            for x, c in enumerate(parts[1:]):
                b[(x, y)] = '.' if c == '..' else (c[1:].upper() if c[0] == 'c' else c[1:].lower())
    return b


def sq(note):
    return ('ABCDEFGH'.index(note[0].upper()), int(note[1:]) - 1)


def score_after(b):
    """2 = MAGENTA kernel gone, 1 = our kernel safe, 0 = lost/unsafe."""
    if not has_kernel(b, 'C'):
        return 0
    if not has_kernel(b, 'M'):
        return 2
    return 0 if magenta_can_kill(b) else 1


def value(b, left):
    if left <= 0 or not has_kernel(b, 'M') or not has_kernel(b, 'C'):
        return score_after(b)
    return max((value(apply(b, a), left - 1) for a in actions(b, 'C')), default=0)


def decide(st):
    if st.get('terminated'):
        return {"done": True, "answer": st.get('password') or ''}
    legal = st.get('legal_actions') or []
    if not legal:
        return {"done": True, "answer": st.get('password') or ''}
    b = parse_render(st.get('render', ''))
    left = int(st.get('actions_left') or 1)
    best, best_v = legal[0], -1
    for la in legal:
        try:
            f, t = (s.strip() for s in la['notation'].split('->'))
            v = value(apply(b, (sq(f), sq(t))), left - 1)
        except Exception:
            v = -1
        if v > best_v:
            best, best_v = la, v
    return {"index": best['index']}


def main():
    st = json.loads(sys.stdin.read() or '{}')
    if 'state' in st and isinstance(st['state'], dict) and 'render' not in st:
        st = st['state']
    print(json.dumps(decide(st)))


if __name__ == '__main__':
    main()
