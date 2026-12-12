# Hard levels playbook

Read this when **any** of these is true: the level is not passed 10 min after dispatch, the statement demands 100 % / "all must be correct", the inputs are big (many cases or a big search), a first upload was WRONG, or `answers: many` / OPTIMIZE.

The field is decided on these levels. Easy levels are won by our pipeline; hard ones by **diverse, verified, fast** attempts.

## 1. Recognise the type (CCC history, 2021–2025)

**Data/AI insight levels** (100 % bars, or a metric no model reaches). Look for how the data was *generated*:
- **reversal / shift / copy**: new data = an earlier level's data reversed (2025 L6: day 761+k = day 760−k), shifted, mirrored or re-shipped. Test with `np.allclose` on aligned columns, reversed and shifted.
- **a given column is already the answer** (2025 L5: rank by Occupancy ≈ 0.65 vs bar 0.5). Correlate every column with the target before modelling.
- **rules hidden in the story** (2025 L3: species rules in speech bubbles). Re-read every slide; turn each sentence into a testable rule.
- **pictures in the data**: reshape to grids (2500 = 50×50), PCA/scatter plots (2023: passwords drawn by points), exact colours (cloud pixels exactly [255,255,255], fence [64,40,36]).
- **traps that look like noise**: unit mixes (°F in °C, gaps 45→70), number words, mojibake headers, "?" units, out-of-distribution test periods (2025 L5 test wind), ID leaks.
- **"Not all problems need ML"**: the 2023 statement says this explicitly. Exact logic beats models at 100 % bars.

**Data/AI threshold levels** (a metric bar per file: RMSE < x, macro-F1 > y, accuracy ≥ z, overlap ≥ w). Most of
this track. The model is rarely the hard part; the data and the metric are:
- **Mirror the judge first**: the exact metric (`ccckit.metrics`), per-file thresholds from level.json, and a holdout that
  looks like the test (time split for time series, group split per entity, the test file's own ranges). A local score
  that does not predict the platform's is worthless: submit once early and compare (verdicts are gradients).
- **Simplest model that clears every file, with margin**: clean the traps → linear / logistic / kNN / hand rules (2025
  L2: linear regression RMSE 2.59 < 3 beat boosting) → LightGBM / XGBoost on engineered features → ensemble. Stop
  tuning once every file clears with margin; the next level is worth more.
- **Shift between train and test** (2025 L5: test wind outside the training range): compare feature ranges; a model
  that cannot extrapolate (trees) fails there; linear or physics-like features do not.
- **GPU** (`~/.venv-gpu/bin/python`, torch ROCm, `device="cuda"`): embeddings ~5000 img/s, fine-tuning and
  neural nets 10-100x the CPU; train in the background, save predictions/features in your cand dir (ccckit/README.md "GPU").
- **Images** (100–1,000 RGB, ~200×200): exact-colour pixel counts / masks often beat ML (`ccckit.image.color_mask`,
  `blobs`); otherwise pretrained embeddings + logistic regression (`ccckit.image.embed`: resnet18 / convnext_tiny /
  efficientnet_b0 / dinov2, cached, CPU, ~50 img/s) or `clip_zero_shot`; fine-tune only if that is not enough.
- **Text**: TF-IDF + logistic first (`ccckit.text.tfidf_clf`), then sentence embeddings (`st_embed`, MiniLM / mpnet /
  bge-small cached) + linear; `zero_shot` when there are no labels.
- **Time series**: lags, rolling means, seasonality (`ccckit.timeseries`); predict the level, not noise.
- **Unlabelled rows whose labels exist elsewhere** (an earlier level, another file, a reversed copy) → look them up:
  100 % beats any model.

**Classic-style levels** (simulation → validation → construction → optimisation, growing over levels):
- **simulate exactly**: implement the spec as a validator first (tick order, end-of-step vs during-step collisions, inclusive bounds, diagonals, wrap-around).
- **construct any valid answer** (`answers: many`): validator-gated; constructive algorithm plus repair; the example output is only *one* valid answer.
- **path planning in time**: time-expanded state (x, y, t / velocity), A* with an admissible heuristic, 8-neighbour moves if allowed (Spaceship L7: 4-neighbour paths exceeded T by up to 225).
- **optimisation / score**: greedy construction → local search / simulated annealing within the time budget; best file per input wins (`./ccc pack N best`).

## 2. Protocol (hard mode)

**Orchestrator**
1. Write an **approach matrix** in `brief.md` and assign **different** approaches to different workers (e.g. w2: exact/greedy, w3: search/A*, w4: insight hypotheses and exact structure, w5: validator + small-case brute). Never let five workers chase the same idea.
2. **Timebox** every approach (10 min to a first measurable result); reassign losers.
3. **Portfolio**: for multi-case files, merge per case: run each candidate and keep, per case, the output that passes `tests/check.py` (w5 or w4 builds the merge; `./ccc pack N best` per file).
4. **Probe the judge** when local validation and the platform disagree (4 s cooldown per file): submit the 2–3 most different gate-passing candidates and log the scores in `verify/probes.md`.
5. **Escalate the model** at +15 min with no pass: relaunch one solver on `fable` at max effort with a 10-line summary (task, what failed and why, the best partial result).

**w5-judge**: exact `tests/check.py` validator plus a small-case generator **first**; a brute force on tiny instances for ground truth; per-case validity report.

**w4-detective**: brute-force small cases → print or plot → look for structure. Keep `detective/HYPOTHESES.md` ranked; test each hypothesis with code in ≤5 min. First line always: `exact answer: yes|no|maybe — …`.

**Solvers**: one approach each. Always produce a **valid output for every case** (fallback: the simplest valid answer), then improve. Use **anytime** algorithms that return the best-so-far by the deadline.

## 3. Speed rules (16 cores, solver memory cap 4 GB)

- Data/AI levels are almost never CPU-bound: pandas/numpy vectorised + LightGBM train in seconds. C++ / heavy search
  only for search or optimisation levels (OPTIMIZE, `answers: many`, paths):
- Before coding, estimate `cases × states × cost`. Above ~1e7 expansions in Python → vectorise, numba, or **C++** (`python -m ccckit.native init|build`).
- Independent cases → `ccckit.par.map_cases` across cores (keeps order, per-case timeout plus fallback).
- Search: `ccckit.search` templates (bounded state counts, compact visited sets). Never start a search that cannot fit in 4 GB.
- Default timeout per input is 120 s + 60 s per 10 MB (max 600 s). Override with `cand/<you>/timeout.txt` only when needed.

- **Shrink the state space before exact search** (how Spaceship L7 was solved: 500/500 cases in 16 s, where the full Python A* timed out):
  solve a *relaxed* problem first (geometry only: 8-connected BFS on the obstacle grid dilated by the safety margin), then run the
  *exact* search (cell × velocity/time state) **only inside a tube around the relaxed path**, widening the tube (r = 2, 4, 7, 12, 20)
  until it succeeds; numba for the inner loop; always write a well-formed fallback.
- **Validator ports**: when the game ships JavaScript (visualizer/sandbox), port its rules *exactly* into `tests/check.py`;
  it is the ground truth for `answers: many` levels.
- **Test generators must produce solvable cases** (L7: a generator with enclosed starts caused false oracle failures).

## 4. When stuck

- **Fresh eyes**: a cleared worker re-derives the spec from the statement alone (no brief) and lists every assumption; flip the top unrefuted one.
- **Verdict messages are gradients** ("k/n correct", "RMSE x"): change one thing at a time and compare.
- **Re-read the acceptance slide**: per-file thresholds, tie rules, output order, "at least" vs "more than".
- **Check the obvious**: the right input file, the output order matches the input, no empty lines, the right case count.

### 4b. Levels built to beat Claude
The organizers can test a level against Opus and Fable and change it until the models fail. What such a level
punishes is the FIRST idea: the natural reading, the standard model, trusting the example, treating odd values as
noise, reasoning in your head instead of running code. So:
- **Write down the model-obvious assumptions** (3–5) before coding, then test each NEGATION on the data: is the
  "noise" a signal (units, a second population, a hidden code)? Does the example also fit a different rule? Is the
  target really the column named so? Is the "best model" beaten by a lookup?
- **Look at the raw thing, not a summary**: print 30 raw rows, plot every column (and pairs), reshape long vectors
  into grids, view the slides and the game at full size (Read the PNGs). Visual and spatial facts are where models
  fail and humans don't: when the key may be visual, render it and look, and say so in your status (the
  orchestrator then asks the humans).
- **Never compute in your head**: counts, sums, orders, positions, dates: code it, assert it.
- **Use the judge**: a "k/n correct" or a metric value from the platform beats any local belief; two different
  candidates submitted tell you which assumption is wrong.

## Final scored level (portfolio mode)
- The score ranks until the end and the platform keeps each file's best upload: a worse upload costs nothing but
  rate-limit budget. Drop every strict improvement into `levels/lN/pool/<you>/` (CLAUDE.md pool contract).
- Different families beat one family tuned: greedy/constructive, heavy search (LNS / annealing / ILP), structure /
  decomposition, an alternative reading of the score. The per-case merge keeps the best of each.
- `levels/lN/board.md`: who holds the best per file, the gap to the LIMIT agent's bound, the leaderboard. Spend time
  where the gap is largest; a file at gap ~0 is done.
- Anytime solvers in the background with a time limit (`CCC_PAR_WORKERS=4`), check in every 10-15 min: the CPU does
  the work, thinking in a loop only burns the shared usage.
- Research 2026-10-23 (AtCoder heuristic contests, Sakana ALE-Agent, DeepMind FunSearch on Hash Code, Psyho's tips):
  - Rounds, not a serial loop: write 4-8 variants (one change each), bench them in ONE call
    `.venv/bin/python -m ccckit.bench N v1.py v2.py … --tl 20 --par 4 --pool <you>` (CCC_SEED / CCC_TL_S per run, check.py
    scores, Δ % vs the best known, strict improvements dropped into the pool), keep the per-file winners, write one line
    `agent | change | files | Δ % | keep/drop` into `levels/lN/insights.md`. Idle cores: `… --seeds 1-64 --nice`.
  - Fast evaluator first: delta evaluation O(changed part); log iterations/s on the biggest file.
  - SA self-check: exponential schedule; acceptance rate falls slowly (flat = useless); RETURN THE BEST SEEN, not the
    last; calibrate the start temperature in 3-4 runs; kicks / soft restarts; infeasible states with a penalty weight
    rising from 0; no zero-delta plateaus (add a tie-break term); hill climbing when the landscape is near-convex.
  - Large moves: ruin-and-recreate (remove 5-30 % — a block / one resource / one window — and rebuild greedily with
    random ties) next to the small moves; that was the AHC058 winner's edge.
  - Parametrised greedy (FunSearch-style): fixed fast backbone, choice = weighted features, the CPU tunes the weights
    per file (≤ 5 parameters at a time; per-file over-fitting is allowed here: the files are fixed).
  - Sequential construction: chokudai search (one priority queue per depth, pop the best of each depth in turn) beats a
    fixed-width beam that collapses into near-clones.
  - Exact on windows: fix all but k related variables at the best, solve the block with HiGHS / CP-SAT in ≤ 10 s.
  - Timescan before more cores: 1x / 2x / 4x time with 3 seeds; < 0.5 % gain at 4x → new move or model, not cores.
  - Where the score is lost: per case / per element (w5's `check.py --explain`), not the totals; one point counts the
    same everywhere (the total is a raw sum), so the biggest absolute per-case slack first.
  - Anti-patterns: one-shot attempts without feedback, GA / tabu (slower to write, usually worse than SA), Python
    inner loops (~100x slower), polishing code that adds < 0.1 %, big rewrites without a test every 10-15 min,
    abandoning a working incumbent after seeing the leaderboard.
