"""Print one full game, action by action: python tools/replay.py <cyan> <magenta> [--level 3|4] [--seed 0]

Each side is an .onnx model, "greedy" or "random". Example:
  python tools/replay.py level-4/models/r11sym.onnx greedy --level 4"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import arena  # noqa: E402
from colony_one import constants  # noqa: E402


def agent(name, sims, seed):
    if name == "greedy":
        return arena.GreedyAgent(seed=seed)
    if name == "random":
        return arena.RandomAgent(seed=seed)
    return arena.SearchAgent(name, sims, seed)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cyan"); ap.add_argument("magenta")
    ap.add_argument("--level", type=int, choices=(3, 4), default=4); ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    sims = arena.SIMS[a.level]
    side = {constants.CYAN: agent(a.cyan, sims, a.seed), constants.MAGENTA: agent(a.magenta, sims, a.seed + 1)}
    env = arena.new_game(a.level)
    print(env.render())
    while not env.terminated:
        team = env.current_team
        act = side[team].select(env.board, team, env.actions_left, env.round_number)
        second = env.actions_left == 1
        print(f"  {team}: {env.format_action(act)}")
        env.step(act)
        if second or env.terminated:
            print(env.render())
    print(f"winner: {env.winner} (round {env.round_number})")
