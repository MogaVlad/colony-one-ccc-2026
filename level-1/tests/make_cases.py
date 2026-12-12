"""Hand-made engine cases with hand-derived answers. Writes cases.json; asserts rules.py agrees."""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R

def B(pieces):
    """pieces: {'D4': 'K', ...} → board text"""
    g = [["."] * 8 for _ in range(8)]
    for s, c in pieces.items():
        x, y = R.parse_sq(s); g[7 - y][x] = c
    return "\n".join("".join(r) for r in g) + "\n"

# kind "actions": legal targets of the piece on `from` (team = case of the letter)
# kind "safe": position right after CYAN's turn (MAGENTA to move); safe1 = no 1-action capture, safe2 = no 2-action capture
CASES = [
 dict(name="ping_moves_corner", kind="actions", board=B({"A1": "P", "H8": "K", "H1": "k"}), frm="A1",
      want=["A2", "A3", "B1", "C1"]),
 dict(name="ping_no_jump_no_diag_empty", kind="actions", board=B({"D4": "P", "D5": "K", "H1": "k"}), frm="D4",
      want=["C4", "B4", "E4", "F4", "D3", "D2"]),
 dict(name="ping_diag_capture_range2", kind="actions", board=B({"D4": "P", "F6": "k", "B2": "p", "A8": "K"}), frm="D4",
      want=["C4", "B4", "E4", "F4", "D3", "D2", "D5", "D6", "F6", "B2"]),
 dict(name="ping_diag_blocked_first_piece", kind="actions", board=B({"D4": "P", "E5": "K", "F6": "k"}), frm="D4",
      want=["C4", "B4", "E4", "F4", "D3", "D2", "D5", "D6"]),
 dict(name="ping_diag_range3_out", kind="actions", board=B({"D4": "P", "G7": "k", "A8": "K"}), frm="D4",
      want=["C4", "B4", "E4", "F4", "D3", "D2", "D5", "D6"]),
 dict(name="ping_no_ortho_capture", kind="actions", board=B({"D4": "P", "D5": "k", "A8": "K"}), frm="D4",
      want=["C4", "B4", "E4", "F4", "D3", "D2"]),
 dict(name="kernel_8_neighbours_capture_not_own", kind="actions", board=B({"D4": "K", "D5": "P", "E5": "p", "H8": "k"}), frm="D4",
      want=["C3", "C4", "C5", "D3", "E3", "E4", "E5"]),
 dict(name="kernel_edge", kind="actions", board=B({"A1": "K", "H8": "k"}), frm="A1", want=["A2", "B1", "B2"]),
 dict(name="magenta_ping_moves", kind="actions", board=B({"E5": "p", "D4": "K", "A8": "k"}), frm="E5",
      want=["D5", "C5", "F5", "G5", "E6", "E7", "E4", "E3", "D4"]),
 # safety
 dict(name="safe_ping_diag2", kind="safe", board=B({"D4": "K", "F6": "p", "A8": "k"}), safe1=False, safe2=False),
 dict(name="safe_ping_diag3", kind="safe", board=B({"D4": "K", "G7": "p", "A8": "k"}), safe1=True, safe2=True),
 dict(name="safe_ping_ortho_then_diag", kind="safe", board=B({"D4": "K", "D6": "p", "H8": "k"}), safe1=True, safe2=False),
 dict(name="safe_own_blocker_gets_eaten", kind="safe", board=B({"D4": "K", "E5": "P", "F6": "p", "A8": "k"}), safe1=True, safe2=False),
 dict(name="safe_magenta_blocker_kernel_unblocks", kind="safe", board=B({"D4": "K", "E5": "k", "F6": "p"}), safe1=False, safe2=False),
 dict(name="safe_magenta_ping_blocks_ping", kind="safe", board=B({"D4": "K", "F6": "p", "G7": "p", "A8": "k"}), safe1=False, safe2=False),
 dict(name="safe_kernel_dist2", kind="safe", board=B({"D4": "K", "F6": "k"}), safe1=True, safe2=False),
 dict(name="safe_kernel_dist3", kind="safe", board=B({"D4": "K", "G7": "k"}), safe1=True, safe2=True),
 dict(name="safe_kernel_adjacent", kind="safe", board=B({"D4": "K", "E4": "k"}), safe1=False, safe2=False),
 dict(name="safe_ping_ortho_dist1_only", kind="safe", board=B({"D4": "K", "D5": "p", "H1": "k"}), safe1=True, safe2=False),
 dict(name="safe_ping_blocked_by_magenta_kernel_far", kind="safe",
      board=B({"A1": "K", "B2": "k", "C3": "p"}), safe1=False, safe2=False),
 dict(name="safe_won", kind="safe", board=B({"D4": "K", "E5": "p"}), safe1=True, safe2=True),
]

def check(case, eng=R):
    b = eng.parse_board(case["board"])
    if case["kind"] == "actions":
        fx = R.parse_sq(case["frm"]); team = R.side(b[fx])
        got = sorted(R.sq(*t) for f, t in eng.actions(b, team) if f == fx)
        return got == sorted(case["want"]), got
    s1, s2 = eng.safe(b, 1), eng.safe(b, 2)
    return (s1, s2) == (case["safe1"], case["safe2"]), {"safe1": s1, "safe2": s2}

if __name__ == "__main__":
    bad = 0
    for c in CASES:
        ok, got = check(c)
        if not ok:
            bad += 1; print("MISMATCH", c["name"], got)
    Path(__file__).with_name("cases.json").write_text(json.dumps(CASES, indent=1))
    print(f"{len(CASES)} cases, {bad} mismatches")
