"""Level 2 policy: game state JSON on stdin -> {"index": <legal action index>} on stdout.
Also: `python policy.py --render board.txt` prints notation + index (if legal_actions unknown: notation only).
Route: full-rules engine (bodyguard / firewall / endgame) + action-level alpha-beta with iterative deepening and a
transposition table, time-boxed (< 2 s); the root move set is intersected with the game's legal_actions.
"""
from __future__ import annotations
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import engine as E  # noqa: E402

TIME_LIMIT = float(os.environ.get("W3_TIME", "1.3"))


def log(*a):
    print(*a, file=sys.stderr)


def state_from_json(d: dict) -> E.State:
    st = E.parse_render(d.get("render") or "")
    team = d.get("current_team") or "CYAN"
    st.team = "C" if str(team).upper().startswith("C") else "M"
    if d.get("actions_left") is not None:
        st.actions_left = int(d["actions_left"])
    if d.get("round_number") is not None:
        st.round = int(d["round_number"])
        st.dead = E.dead_rings_for(st.round)
    return st


def decide(d: dict) -> dict:
    if d.get("terminated"):
        return {"done": True, "answer": d.get("password") or "", "_note": f"terminated winner={d.get('winner')}"}
    legal = d.get("legal_actions") or []
    if not legal:
        return {"done": True, "answer": d.get("password") or "", "_note": "no legal actions"}
    st = state_from_json(d)
    by_act = {}
    for la in legal:
        try:
            by_act[E.parse_notation(la["notation"])] = la
        except Exception:
            pass
    legal_acts = list(by_act.keys())
    a, v, depth, pv, nodes = E.choose(st, TIME_LIMIT, legal=legal_acts)
    if a is None or a not in by_act:
        la = legal[0]
        return {"index": la["index"], "_note": f"fallback {la['notation']}"}
    la = by_act[a]
    return {"index": la["index"], "_note": f"{la['notation']} v={v} d={depth} pv={' | '.join(pv)} n={nodes}"}


def main(argv):
    if len(argv) >= 2 and argv[1] == "--render":
        text = Path(argv[2]).read_text() if len(argv) > 2 else sys.stdin.read()
        st = E.parse_render(text)
        a, v, depth, pv, nodes = E.choose(st, TIME_LIMIT)
        print(E.notation(a), f"value={v} depth={depth} pv={' | '.join(pv)} nodes={nodes}")
        return
    raw = sys.stdin.read()
    d = json.loads(raw)
    if isinstance(d, dict) and "state" in d and isinstance(d["state"], dict) and "render" in d["state"]:
        d = d["state"]
    res = decide(d)
    log(res.get("_note", ""))
    sys.stdout.write(json.dumps(res) + "\n")


if __name__ == "__main__":
    main(sys.argv)
