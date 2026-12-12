"""Fuzz my engine against the official env: random games, compare legal sets, boards and outcomes."""
import sys, random
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "environment"))
import numpy as np
import engine3 as E
from colony_one import ColonyOneEnv, constants, encoding

def board_of(env):
    b = {}
    for r in range(8):
        for c in range(8):
            p = env.board.grid[r][c]
            if p is not None:
                b[(r, c)] = ("C" if p.team == constants.CYAN else "M", {"PING":"P","DAEMON":"D","EXPLOIT":"E","TRACE":"T","ICE":"I","KERNEL":"K"}[p.piece_type.value])
    return b

def main(n=200, seed=0):
    rng = random.Random(seed)
    mism = 0; games = 0; steps = 0; wins = {"C":0,"M":0}
    for g in range(n):
        env = ColonyOneEnv(seed=g)
        st = E.State(board_of(env), "C", 2, 1)
        while not env.terminated:
            team = "C" if env.current_team == constants.CYAN else "M"
            assert st.team == team and st.actions_left == env.actions_left and st.round == env.round_number, (st.render(), env.round_number, env.actions_left)
            idx = set(int(i) for i in env.legal_action_indices())
            mine = set(E.action_index(a, team) for a in st.actions())
            if idx != mine:
                mism += 1
                print("LEGAL MISMATCH g", g, "extra", sorted(mine - idx)[:5], "missing", sorted(idx - mine)[:5]); print(st.render()); return
            # obs check
            obs = env.observation()
            mo = E.to_observation(st)
            if not np.allclose(obs, mo):
                print("OBS MISMATCH g", g, np.argwhere(~np.isclose(obs, mo))[:5]); print(st.render()); return
            a = rng.choice(sorted(idx))
            env.step(a)
            st = st.apply(E.index_action(a, team))
            steps += 1
            if board_of(env) != st.board:
                print("BOARD MISMATCH g", g); print(st.render()); print(env.board.grid); return
            if env.terminated:
                w = "C" if env.winner == constants.CYAN else "M"
                if st.winner != w:
                    print("WINNER MISMATCH g", g, env.winner, st.winner); print(st.render()); return
                wins[w] += 1
            elif st.winner is not None:
                print("EARLY WINNER g", g, st.winner); print(st.render()); return
        games += 1
    print(f"fuzz ok: games {games} steps {steps} wins {wins}")

if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 200)
