<!-- due: 8 -->
FINAL scored level (portfolio mode: everyone solves with a different method; the orchestrator's FINAL LEVEL rules).
Your family: fast greedy / constructive. A valid output for every input first, mark candidate with your SCORE total —
by {{DUE}}. Then improve YOUR OWN line (local search on your outputs, better construction rules, more restarts); drop
every strict improvement per file into `{{L}}/pool/{{WORKER}}/` (CLAUDE.md pool contract) and re-mark candidate with
the new total. Long runs in the background with a time limit (`CCC_PAR_WORKERS=4 timeout 30m python … &`); check in
every 10-15 min (`{{L}}/board.md`, `{{L}}/news.md`) instead of thinking in a loop.
Work in rounds: 4-8 variants benched together (`.venv/bin/python -m ccckit.bench {{N}} v1 v2 … --pool {{WORKER}}`), one line per round in `{{L}}/insights.md`; playbook: prompts/knowledge/hard-levels.md "Final scored level" (SA self-check, ruin-and-recreate, timescan).
