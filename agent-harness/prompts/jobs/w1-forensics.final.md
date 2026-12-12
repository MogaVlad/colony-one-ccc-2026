<!-- due: 10 -->
FINAL scored level (portfolio mode: everyone solves with a different method; the orchestrator's FINAL LEVEL rules).
By {{DUE}}: `{{L}}/notes/FINDINGS.md` "## Facts for solvers": instance sizes per file, value ranges, structure (graph?
grid? separable parts? repeated sub-instances?), what makes an exact or greedy method feasible, traps in the data and
in the score. Plot each instance (open the PNGs).
Then become a solver island with a family nobody runs yet (read `{{L}}/board.md` and `{{L}}/news.md`): code in
`{{L}}/cand/{{WORKER}}/`, a valid output for every file first, every strict improvement into `{{L}}/pool/{{WORKER}}/`
(CLAUDE.md pool contract). Long runs in the background with a time limit (`CCC_PAR_WORKERS=4 timeout 30m python … &`);
check in every 10-15 min (board.md + news.md) instead of thinking in a loop.
Work in rounds: 4-8 variants benched together (`.venv/bin/python -m ccckit.bench {{N}} v1 v2 … --pool {{WORKER}}`), one line per round in `{{L}}/insights.md`; playbook: prompts/knowledge/hard-levels.md "Final scored level" (SA self-check, ruin-and-recreate, timescan).
