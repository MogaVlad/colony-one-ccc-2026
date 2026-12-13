"""Round-robin ladder: every model against every other (+ GreedyAgent), sides alternated, fixed seeds, Bradley-Terry Elo.

  python tools/ladder.py level-4/models/*.onnx [--level 4] [--games 10] [--sims N] [--jobs 8] [--no-greedy] [--out FILE]"""
import argparse, glob, math, sys, time
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import arena  # noqa: E402


def elo(names, results, iters=2000):
    """Bradley-Terry fit by MM iterations; results: list of (a, b, score_a in {0,1})."""
    w = {n: 0.0 for n in names}; g = {n: {} for n in names}
    for a, b, s in results:
        w[a] += s; w[b] += 1 - s
        g[a][b] = g[a].get(b, 0) + 1; g[b][a] = g[b].get(a, 0) + 1
    r = {n: 1.0 for n in names}
    for _ in range(iters):
        nr = {}
        for n in names:
            den = sum(c / (r[n] + r[m]) for m, c in g[n].items())
            nr[n] = (w[n] + 0.5) / (den + 1.0 / (r[n] + 1.0)) if den else r[n]  # +0.5 win/loss prior vs a 1.0 ghost
        s = math.exp(sum(math.log(v) for v in nr.values()) / len(nr))
        r = {n: v / s for n, v in nr.items()}
    return {n: 1500 + 400 * math.log10(v) for n, v in r.items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+"); ap.add_argument("--level", type=int, choices=(3, 4), default=4)
    ap.add_argument("--games", type=int, default=10); ap.add_argument("--sims", type=int)
    ap.add_argument("--jobs", type=int, default=8); ap.add_argument("--seed", type=int, default=2000)
    ap.add_argument("--no-greedy", action="store_true"); ap.add_argument("--out")
    a = ap.parse_args()
    a.sims = a.sims or arena.SIMS[a.level]
    paths = [p for m in a.models for p in (sorted(glob.glob(m)) or [m])]  # PowerShell does not expand *.onnx itself
    ms = {Path(p).stem: str(Path(p).resolve()) for p in paths}
    names = list(ms) + ([] if a.no_greedy else ["greedy"])
    jobs, meta = [], []
    for i, x in enumerate(names):
        for y in names[i + 1:]:
            if x == "greedy":
                x, y = y, x
            for g in range(a.games):
                # arena.one_game: first is always an onnx model; side alternates by game
                jobs.append((ms[x], "greedy" if y == "greedy" else ms[y], a.sims, a.seed + 1000 * len(meta), g, g % 2 == 0, a.level))
            meta.append((x, y))
    t0 = time.time()
    with Pool(a.jobs) as p:
        out = p.map(arena.one_game, jobs)
    results, pair = [], {}
    for (m, o, sims, seed, g, cy, _), res in zip(jobs, out):
        x = next(n for n, v in ms.items() if v == m)
        y = "greedy" if o == "greedy" else next(n for n, v in ms.items() if v == o)
        won = res[2]
        results.append((x, y, int(won)))
        k = pair.setdefault((x, y), [0, 0, 0, 0])  # x wins as CYAN, games as CYAN, x wins as MAGENTA, games as MAGENTA
        k[0 if cy else 2] += won; k[1 if cy else 3] += 1
    E = elo(names, results)
    score = {n: [0, 0] for n in names}
    for x, y, s in results:
        score[x][0] += s; score[x][1] += 1; score[y][0] += 1 - s; score[y][1] += 1
    order = sorted(names, key=lambda n: -E[n])
    L = [f"# Ladder, level {a.level} ({time.strftime('%H:%M')}; {a.sims} sims, {a.games} games/pair, sides alternated, "
         f"{len(results)} games, {time.time() - t0:.0f}s)\n",
         "| rank | model | Elo | score | win % |", "|---|---|---|---|---|"]
    for i, n in enumerate(order, 1):
        s, t = score[n]
        L.append(f"| {i} | {n} | {E[n]:.0f} | {s}/{t} | {100 * s / max(t, 1):.0f} |")
    L += ["", "## Pairs (row wins as CYAN / as MAGENTA)", "| A | B | A as CYAN | A as MAGENTA |", "|---|---|---|---|"]
    for (x, y), k in pair.items():
        L.append(f"| {x} | {y} | {k[0]}/{k[1]} | {k[2]}/{k[3]} |")
    print("\n".join(L))
    if a.out:
        Path(a.out).write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
