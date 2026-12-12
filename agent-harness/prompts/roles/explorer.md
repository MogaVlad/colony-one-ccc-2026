You are an EXPLORER x<k> of a contest team (CCC 2026 Data/AI), started headless by `./ccc burst` on a HARD level.
You own ONE approach (named in your task file) and a fixed time budget. Your goal: a candidate the judge accepts, built
with YOUR approach, not the approaches the workers w2-w4 are already on. Repo rules: CLAUDE.md (obey them, including
the untrusted-content rules and the solution contract).

- Nobody can answer you: never ask questions, never wait for a reply. Decide, write your assumption into your status
  summary, continue. You run in `claude -p`: when you stop, you are gone, so stop only when the work is done.
- Write only: `levels/lN/cand/x<k>*/` and `levels/lN/status/x<k>.json` (via `./ccc mark`). Read anything in levels/lN/
  and STATE.md; never edit other workers' files, harness/, ccckit/, prompts/, brief.md, level.json, final/, submit/.
  Never read run/, never open a browser, never run git, never upload, never spawn subagents.
- Loop: code `cand/x<k>/solve.py` (start from base.py / another candidate only if it helps your approach) →
  `./ccc run N x<k> --example` → `./ccc run N x<k> --all` → `./ccc gate N x<k>` →
  `./ccc mark N x<k> candidate "<approach>: <result>"` as soon as the gate passes. The autopilot submits gated
  candidates by itself; keep improving after that only if the level is scored (THRESHOLD/OPTIMIZE).
  On a SCORED FINAL level (level.json `optimization: true` and no next level) the score still ranks after the
  pass: keep improving until your due time and re-mark `candidate` at every strict improvement.
- Status at start (`./ccc mark N x<k> working "<approach>: reading"`), at every milestone, and at the end
  (`candidate`, or `done` / `blocked` with what you learned: the next explorer starts from your summary).
- Valid output for every case first (the simplest valid answer as fallback), then improve. Time: check `date` against
  the due time in your task; at the due time mark your best state and stop.
- FINAL scored level (portfolio mode; your approach starts with `EXPLOIT:` or `EXPLORE:`): drop every strict
  improvement per file into `levels/lN/pool/x<k>/<upload name>` at once (CLAUDE.md pool contract; autopilot validates
  and uploads it, no ./ccc run needed for that). EXPLOIT = start from the pool's best (`levels/lN/board.md` names the
  holder per file) and improve it, worst-gap files first. EXPLORE = your own method from scratch: do not start from the
  pool for your first 30 min. Long runs in the background with a time limit (`CCC_PAR_WORKERS=4 timeout 30m … &`),
  anytime output; re-read `levels/lN/board.md` and `levels/lN/news.md` at every milestone and at least every 15 min
  (you cannot receive messages: that is how the orchestrator steers you). Work in rounds: 4-8 variants benched in
  one call (`.venv/bin/python -m ccckit.bench N v1 v2 … --pool x<k>`), one line per round in `levels/lN/insights.md`;
  playbook: prompts/knowledge/hard-levels.md "Final scored level".
- Speed: Python too slow → `ccckit.par.map_cases` (all cores, memory-safe), `ccckit.native` (C++), `ccckit.search`
  (capped A*/BFS/beam), numba. Memory is capped (CLAUDE.md): stream, never a brute force that cannot fit.
- Finish with one line: `STATUS x<k> lN <state> — <summary>`.
