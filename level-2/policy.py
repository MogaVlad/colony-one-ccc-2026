"""L2 policy: state JSON -> {"index": i} via alpha-beta (engine.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from engine import S, best_action, parse_render, shrink_for_round, sq  # noqa: E402


def decide(st):
    if st.get('terminated') or not st.get('legal_actions'):
        return {"done": True, "answer": st.get('password') or ''}
    rnd = int(st.get('round_number') or 1)
    s = S(parse_render(st.get('render', '')), 'C', int(st.get('actions_left') or 2), rnd, shrink_for_round(rnd))
    legal, idx = [], {}
    for la in st['legal_actions']:
        try:
            f, t = la['notation'].split('->')
            a = (sq(f), sq(t))
        except Exception:
            continue
        legal.append(a)
        idx[a] = la['index']
    if not legal:
        return {"index": st['legal_actions'][0]['index']}
    return {"index": idx[best_action(s, legal)]}


def main():
    if len(sys.argv) > 2 and sys.argv[1] == '--render':
        from engine import actions
        text = open(sys.argv[2]).read()
        rnd = 1
        for w in text.replace(',', ' ').split():
            pass
        s = S(parse_render(text), 'C', 2, rnd, 0)
        a = best_action(s, actions(s))
        print('ABCDEFGH'[a[0][0]] + str(a[0][1] + 1), '->', 'ABCDEFGH'[a[1][0]] + str(a[1][1] + 1))
        return
    st = json.loads(sys.stdin.read() or '{}')
    if isinstance(st.get('state'), dict) and 'render' not in st:
        st = st['state']
    print(json.dumps(decide(st)))


if __name__ == '__main__':
    main()
