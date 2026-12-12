"""Arena: this search (CYAN) vs MAGENTA opponents on random openings. python arena.py [n] [opp] [time]"""
import random, sys, time
import engine as E

def random_state(rng, n_pings=1):
    while True:
        b = {}
        cells = [(x, y) for x in range(8) for y in range(8)]
        rng.shuffle(cells)
        ck, mk = cells[0], cells[1]
        if E.cheb(ck, mk) < 3:
            continue
        b[ck] = ("C", "K"); b[mk] = ("M", "K")
        i = 2
        for _ in range(n_pings):
            b[cells[i]] = ("C", "P"); b[cells[i + 1]] = ("M", "P"); i += 2
        st = E.State(b, "C", 2, 1)
        return st

def greedy(st, rng):
    acts = st.actions()
    best, bv = None, -10**9
    for a in acts:
        n = st.apply(a)
        if n.winner == st.team:
            return a
        v = E.evaluate(n, st.team) if n.team == st.team else -E.evaluate(n, n.team)
        v += rng.random()
        if v > bv:
            bv, best = v, a
    return best

def play(st, opp, tl, rng, tl_m=0.3):
    moves = 0; tmax = 0
    while st.winner is None and moves < 200:
        if st.team == "C":
            t = time.time(); a, v, d, pv, n = E.choose(st, tl); tmax = max(tmax, time.time() - t)
        else:
            if opp == "random":
                a = rng.choice(st.actions())
            elif opp == "greedy":
                a = greedy(st, rng)
            else:
                a, *_ = E.choose(st, tl_m)
        st = st.apply(a); moves += 1
    return st.winner, st.round, tmax

if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    opp = sys.argv[2] if len(sys.argv) > 2 else "random"
    tl = float(sys.argv[3]) if len(sys.argv) > 3 else 0.5
    rng = random.Random(1)
    wins = 0; rounds = []; tmax = 0
    for i in range(n):
        st = random_state(rng)
        w, r, tm = play(st, opp, tl, rng)
        wins += w == "C"; rounds.append(r); tmax = max(tmax, tm)
        print(f"game {i}: winner={w} rounds={r}", flush=True)
    print(f"opp={opp} wins {wins}/{n} mean rounds {sum(rounds)/len(rounds):.1f} max move time {tmax:.2f}s")
