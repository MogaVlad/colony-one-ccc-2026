<!-- due: 15 -->
FINAL scored level (portfolio mode: everyone solves with a different method; the orchestrator's FINAL LEVEL rules).
Your family: heavy search — ILP / CP-SAT (OR-Tools), simulated annealing / LNS (`ccckit.search`, `ccckit.native` for a
C++ core), anytime (valid first, then better). A valid output for every input in `{{L}}/cand/{{WORKER}}/` by {{DUE}},
mark candidate with your SCORE total. Then let it run: every strict improvement per file into
`{{L}}/pool/{{WORKER}}/` (CLAUDE.md pool contract) as it is found. Long runs in the background with a time limit
(`CCC_PAR_WORKERS=4 timeout 30m python … &`); check in every 10-15 min (`{{L}}/board.md` gap column: spend time on the
files with the largest gap; `{{L}}/news.md`). Respect the runtime limit for solve.py itself.
Work in rounds: 4-8 variants benched together (`.venv/bin/python -m ccckit.bench {{N}} v1 v2 … --pool {{WORKER}}`), one line per round in `{{L}}/insights.md`; playbook: prompts/knowledge/hard-levels.md "Final scored level" (SA self-check, ruin-and-recreate, timescan).
