"""Hand-derived rule tests for game.py (L2 rules). python3 test_game.py [module.py] — module needs Game-compatible API
(default: our game.py). Prints mismatches; exit 1 on any."""
import importlib.util, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import rules as R

mod = sys.argv[1] if len(sys.argv) > 1 else str(Path(__file__).with_name("game.py"))
spec = importlib.util.spec_from_file_location("eng", mod); G = importlib.util.module_from_spec(spec); spec.loader.exec_module(G)


def B(p):
    return {R.parse_sq(s): c for s, c in p.items()}


def A(s):
    f, t = s.split()
    return R.parse_sq(f), R.parse_sq(t)


fails = []


def expect(name, cond, info=""):
    if not cond:
        fails.append(name); print("FAIL", name, info)


# 1 bodyguard vs kernel move: guard dies, attacker stays
g = G.Game(B({"D4": "K", "D5": "P", "E5": "k", "H1": "p"}), team="M")
g.step(A("E5 D4"))
expect("guard_move_attacker_stays", g.board.get(R.parse_sq("E5")) == "k" and g.board.get(R.parse_sq("D4")) == "K"
       and R.parse_sq("D5") not in g.board and g.winner is None, g.board)
# second attack in the same turn hits the now unguarded Kernel
g.step(A("E5 D4"))
expect("guard_second_attack_kills", g.winner == "M", g.winner)
# 2 bodyguard vs ping shot
g = G.Game(B({"D4": "K", "C3": "P", "F6": "p", "A8": "k"}), team="M")
g.step(A("F6 D4"))
expect("guard_shot_ping_stays", g.board.get(R.parse_sq("F6")) == "p" and R.parse_sq("C3") not in g.board and g.winner is None, g.board)
# 3 unguarded kernel captured
g = G.Game(B({"D4": "K", "F6": "p", "A8": "k", "H1": "P"}), team="M")
g.step(A("F6 D4"))
expect("unguarded_capture_wins", g.winner == "M")
# 4 firewall at end of round 8 destroys edge pieces; kernel on edge → other team wins
g = G.Game(B({"A1": "K", "D4": "P", "E5": "k", "F5": "p"}), round_number=8, team="M")
g.step(A("F5 F4")); g.step(A("F4 F3"))
expect("firewall_kills_kernel", g.winner == "M", g.winner)
g = G.Game(B({"B2": "K", "D4": "P", "H8": "k", "F5": "p"}), round_number=8, team="M")
g.step(A("F5 F4")); g.step(A("F4 F3"))
expect("firewall_kills_magenta_kernel", g.winner == "C", g.winner)
g = G.Game(B({"B2": "K", "A4": "P", "E5": "k", "F5": "p"}), round_number=8, team="M")
g.step(A("F5 F4")); g.step(A("F4 F3"))
expect("firewall_removes_edge_ping", R.parse_sq("A4") not in g.board and g.winner is None and g.round == 9 and g.team == "C", (g.board, g.winner))
expect("firewall_edge_illegal", all(min(t) >= 1 and max(t) <= 6 for f, t in g.legal()), g.legal())
# not a firewall round: round 7 end leaves edge alone
g = G.Game(B({"A1": "K", "D4": "P", "E5": "k", "F5": "p"}), round_number=7, team="M")
g.step(A("F5 F4")); g.step(A("F4 F3"))
expect("no_firewall_round7", g.winner is None and R.parse_sq("A1") in g.board)
# 5 kernel endgame: only kernels, within 2 → finisher loses
g = G.Game(B({"D4": "K", "E5": "P", "F6": "k"}), team="C")
g.step(A("E5 E6")); g.step(A("E6 E7"))  # still 3 pieces → no endgame
expect("endgame_needs_two_pieces", g.winner is None)
g = G.Game(B({"D4": "K", "D5": "p", "H8": "k"}), team="C")
g.step(A("D4 D5")); g.step(A("D5 D6"))
expect("endgame_far_central_wins", g.winner == "C", g.winner)
g = G.Game(B({"D4": "K", "D5": "p", "F7": "k"}), team="C")
g.step(A("D4 D5")); g.step(A("D5 D6"))
expect("endgame_within2_finisher_loses", g.winner == "M", g.winner)
g = G.Game(B({"D4": "K", "D5": "p", "F3": "k"}), team="C")
g.step(A("D4 D5")); g.step(A("D5 C5"))
expect("endgame_same_ring_magenta", g.winner == "M", g.winner)
g = G.Game(B({"B4": "K", "D5": "P", "E5": "k"}), team="M")
g.step(A("E5 D5")); g.step(A("D5 D6"))   # MAGENTA finishes with only kernels, dist(B4,D6)=2 → MAGENTA loses
expect("endgame_within2_magenta_finisher_loses", g.winner == "C", g.winner)
# 6 round 26 end → MAGENTA wins (board 2x2 gone → firewall kills both → MAGENTA)
g = G.Game(B({"D4": "K", "E5": "k", "D5": "P", "E4": "p"}), round_number=26, team="M", removed=3)
g.step(A("E5 E4") if False else g.legal()[0]); 
if not g.winner: g.step(g.legal()[0])
expect("round26_magenta", g.winner == "M", g.winner)
# 7 ping cannot shoot across removed tiles / own blocker
g = G.Game(B({"C3": "P", "D4": "K", "E5": "k", "H1": "p"}), team="C")
expect("ping_blocked_by_own_kernel", (R.parse_sq("C3"), R.parse_sq("E5")) not in g.legal())
print(f"{len(fails)} failures"); sys.exit(1 if fails else 0)
