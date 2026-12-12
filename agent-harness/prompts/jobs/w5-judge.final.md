<!-- due: 5 -->
FINAL scored level (portfolio mode: everyone solves with a different method; the orchestrator's FINAL LEVEL rules).
`{{L}}/tests/check.py` with the exact `SCORE=` computation by {{DUE}} (the most important file of the level; direction:
{{SCORE_DIR}}); check validity strictly (an invalid output scores nothing): autopilot validates every pool file with it.
Then the per-case merger `{{L}}/cand/w5-judge.merge/`: per file, the best valid output per case across `{{L}}/out/*/`
and `{{L}}/pool/*/` (re-check the merged file with check.py), re-run whenever the board's best changes, and drop each
strictly better merged file into `{{L}}/pool/w5-judge/` (CLAUDE.md pool contract). Keep `{{L}}/tests/LEADERBOARD.md`
(best SCORE per file and case, and who holds it). A platform score that differs from check.py's → status at once.
On an ML-scored level (hidden labels) check.py validates the format only (no SCORE=; exit 0 = valid) and
`{{L}}/tests/eval.py` gives the holdout estimates per file; autopilot probes new valid outputs on the platform.
Then `{{L}}/tests/check.py <input> <output> --explain`: also prints the 20 cases / elements that lose the most score per file (the explorers steer by it); if check.py is slow on the biggest file, a fast port (`{{L}}/tests/score_fast.py`, numba / C++) with the same SCORE= for benches.
