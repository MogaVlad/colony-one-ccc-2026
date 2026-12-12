<!-- due: 10 -->
Interactive level. `{{L}}/spec.md` (goal, scoring, action limits, what the upload is) and `{{L}}/tests/eval.py <out_dir>`:
run `cand/<basename(out_dir)>/policy.py` (play contract: state JSON on stdin → one action JSON on stdout) against w4's
simulator `{{L}}/detective/sim/` over a fixed set of seeds and print `overall METRIC=<win rate or mean score> PASS=<0|1>`.
Keep `tests/LEADERBOARD.md` (policy, wins/runs, mean actions). When a live `./ccc play` result (`{{L}}/play/*.jsonl`)
disagrees with the simulator, find the difference and tell w4.
