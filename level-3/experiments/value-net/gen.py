"""Value-only data generator: rollouts by random / greedy / eps-greedy agents, MC outcome targets.

Writes <out>.npz with codes (M,64) uint8 (canonical: 0 empty, 1-6 own, 7-12 enemy, 13 locked),
scal (M,3) float16 (actions_left/2, urgency, magenta), z (M,) int8 (+1 side-to-move won), gid (M,) int32.
Usage: gen.py <out.npz> <games> <seed> [--mcts model.onnx --sims 60 --frac 0.5]
"""
import sys, time
from pathlib import Path
from multiprocessing import Pool
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "environment"))
import numpy as np
from colony_one import constants, encoding, mcts
from colony_one.env import ColonyOneEnv
from colony_one.baselines import GreedyAgent, RandomAgent

MCTS_MODEL = None
_EV = {}


class EpsGreedy:
    def __init__(self, seed, eps):
        self.g = GreedyAgent(seed=seed); self.r = RandomAgent(seed=seed + 7); self.eps = eps
        self.rng = np.random.default_rng(seed + 13)

    def select(self, *a):
        return (self.r if self.rng.random() < self.eps else self.g).select(*a)


class SearchAgent:
    def __init__(self, path, sims, seed):
        from colony_one.onnx_runner import OnnxEvaluator
        self.ev = _EV.get(path) or OnnxEvaluator(Path(path)); _EV[path] = self.ev
        self.cfg = mcts.MCTSConfig(simulations=sims, batch_size=8)
        self.rng = np.random.default_rng(seed)

    def select(self, board, team, actions_left, round_number):
        return mcts.search_action(board, team, actions_left, round_number, self.ev, self.cfg, rng=self.rng)


def make_agent(kind, seed, sims):
    if kind == "random": return RandomAgent(seed=seed)
    if kind == "greedy": return GreedyAgent(seed=seed)
    if kind == "eps": return EpsGreedy(seed, 0.5)
    if kind == "mcts": return SearchAgent(MCTS_MODEL, sims, seed)
    raise ValueError(kind)


def pack(obs):
    codes = np.zeros(64, np.uint8)
    for p in range(13):
        codes[obs[p].reshape(64) > 0.5] = p + 1
    scal = np.array([obs[13, 0, 0], obs[14, 0, 0], obs[15, 0, 0]], np.float16)
    return codes, scal


def play(job):
    gid, seed, kc, km, sims = job
    rng = np.random.default_rng(seed)
    env = ColonyOneEnv()
    ag = {constants.CYAN: make_agent(kc, seed + 1, sims), constants.MAGENTA: make_agent(km, seed + 2, sims)}
    C, S, T = [], [], []
    while not env.terminated:
        obs = env.observation()
        c, s = pack(obs); C.append(c); S.append(s); T.append(env.current_team)
        a = ag[env.current_team].select(env.board, env.current_team, env.actions_left, env.round_number)
        env.step(a)
    z = np.array([1 if t == env.winner else -1 for t in T], np.int8)
    return np.stack(C), np.stack(S), z, np.full(len(z), gid, np.int32), env.winner, kc, km


def main():
    out, games, seed = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    args = sys.argv[4:]
    global MCTS_MODEL
    frac, sims = 0.0, 60
    if "--mcts" in args:
        MCTS_MODEL = args[args.index("--mcts") + 1]; frac = 0.5
    if "--sims" in args: sims = int(args[args.index("--sims") + 1])
    if "--frac" in args: frac = float(args[args.index("--frac") + 1])
    rng = np.random.default_rng(seed)
    kinds = ["random", "greedy", "eps"]
    jobs = []
    for g in range(games):
        if MCTS_MODEL and rng.random() < frac:
            # model (as either side) vs greedy / eps / itself
            opp = rng.choice(["greedy", "greedy", "eps", "mcts"])
            kc, km = ("mcts", opp) if rng.random() < 0.6 else (opp, "mcts")
        else:
            kc, km = rng.choice(kinds), rng.choice(kinds)
        jobs.append((g, seed * 1000003 + g, kc, km, sims))
    t0 = time.time()
    res = []
    with Pool(4) as pool:
        for i, r in enumerate(pool.imap_unordered(play, jobs, chunksize=1 if MCTS_MODEL else 16)):
            res.append(r)
            if (i + 1) % max(1, games // 10) == 0:
                print(f"{i+1}/{games} games {time.time()-t0:.0f}s", flush=True)
    codes = np.concatenate([r[0] for r in res]); scal = np.concatenate([r[1] for r in res])
    z = np.concatenate([r[2] for r in res]); gid = np.concatenate([r[3] for r in res])
    np.savez_compressed(out, codes=codes, scal=scal, z=z, gid=gid)
    # summary
    from collections import Counter
    cnt = Counter((r[5], r[6], r[4]) for r in res)
    for k in sorted(cnt): print(k, cnt[k])
    print(f"positions {len(z)} games {games} cyan-win {np.mean([r[4]=='CYAN' for r in res]):.3f} {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
