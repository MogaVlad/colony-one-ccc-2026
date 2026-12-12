"""Arena: play an ONNX model under the referee's MCTS.

  python tools/arena.py <model.onnx> [--level 3|4] [--games 24] [--opp greedy|random|<other.onnx>] [--side cyan|both]
                        [--sims N] [--jobs 8] [--seed 1000]

--level picks the start position and the number of simulations per action the contest server used: 3 = Kernel, Ping and
Exploit per team, 60 simulations; 4 = all six pieces, 100 simulations. The search settings are the referee's defaults
(root noise and opening temperature included). Game g uses seeds seed+2g (model) and seed+2g+1 (opponent), so runs are
reproducible. Prints one line per game and a final 'winrate=<x> wins=<w>/<n> …'."""
import argparse, json, sys, time
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "environment"))
import numpy as np  # noqa: E402
from colony_one import constants, mcts  # noqa: E402
from colony_one.env import ColonyOneEnv  # noqa: E402
from colony_one.baselines import GreedyAgent, RandomAgent  # noqa: E402

_A = {}
SCENES = {3: ROOT / "environment" / "colony_one" / "scene.json", 4: ROOT / "level-4" / "scene.json"}
SIMS = {3: 60, 4: 100}


def new_game(level):
    return ColonyOneEnv(scene=np.asarray(json.loads(SCENES[level].read_text()), dtype=np.float32))


class SearchAgent:
    def __init__(self, path, sims, seed):
        from colony_one.onnx_runner import OnnxEvaluator
        self.ev = OnnxEvaluator(Path(path))
        self.cfg = mcts.MCTSConfig(simulations=sims, batch_size=8)
        self.rng = np.random.default_rng(seed)

    def select(self, board, team, actions_left, round_number):
        return mcts.search_action(board, team, actions_left, round_number, self.ev, self.cfg, rng=self.rng)


def one_game(job):
    model, opp, sims, seed, g, model_cyan, level = job
    me = _A.get(("m", model, sims)) or SearchAgent(model, sims, 0)
    _A[("m", model, sims)] = me
    me.rng = np.random.default_rng(seed + 2 * g)
    if opp == "greedy":
        other = GreedyAgent(seed=seed + 2 * g + 1)
    elif opp == "random":
        other = RandomAgent(seed=seed + 2 * g + 1)
    else:
        other = _A.get(("o", opp, sims)) or SearchAgent(opp, sims, 0)
        _A[("o", opp, sims)] = other
        other.rng = np.random.default_rng(seed + 2 * g + 1)
    cyan, mag = (me, other) if model_cyan else (other, me)
    env = new_game(level)
    t0, my_t = time.time(), 0.0
    while not env.terminated:
        ag = cyan if env.current_team == constants.CYAN else mag
        t1 = time.time()
        a = ag.select(env.board, env.current_team, env.actions_left, env.round_number)
        if ag is me:
            my_t += time.time() - t1
        env.step(a)
    my_team = constants.CYAN if model_cyan else constants.MAGENTA
    return g, model_cyan, env.winner == my_team, env.winner, env.action, env.round_number, my_t, time.time() - t0


def run(model, games=24, sims=None, opp="greedy", side="cyan", jobs=8, seed=1000, quiet=False, level=3):
    sims = sims or SIMS[level]
    jobs_l = [(str(model), opp, sims, seed, g, side == "cyan" or g % 2 == 0, level) for g in range(games)]
    with Pool(min(jobs, games)) as p:
        res = sorted(p.map(one_game, jobs_l))
    for g, cy, won, w, acts, rnd, mt, tt in res:
        if not quiet:
            print(f"game {g:3d} model={'CYAN' if cy else 'MAGENTA'} won={int(won)} winner={w} actions={acts} "
                  f"round={rnd} model_s={mt:.1f} game_s={tt:.1f}")
    wins = sum(r[2] for r in res)
    out = dict(winrate=wins / len(res), wins=wins, n=len(res), avg_actions=sum(r[4] for r in res) / len(res),
               max_model_s=max(r[6] for r in res))
    print(f"winrate={out['winrate']:.4f} wins={wins}/{len(res)} avg_actions={out['avg_actions']:.1f} "
          f"max_model_s={out['max_model_s']:.1f}")
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("model"); ap.add_argument("--games", type=int, default=24); ap.add_argument("--sims", type=int)
    ap.add_argument("--level", type=int, choices=(3, 4), default=3)
    ap.add_argument("--opp", default="greedy"); ap.add_argument("--side", default="cyan"); ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--seed", type=int, default=1000)
    a = ap.parse_args()
    run(a.model, a.games, a.sims, a.opp, a.side, a.jobs, a.seed, level=a.level)
