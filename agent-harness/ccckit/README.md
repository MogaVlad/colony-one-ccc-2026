# ccckit cheat sheet

`from ccckit import io, eda, metrics as M, tabular, timeseries as ts, cluster, graph, image, text, opt, par, search, native`
Run with `.venv/bin/python` from the repo root. **torch (CPU only)**, timm, sentence-transformers, transformers, open_clip
are installed and the models below cached. Models load OFFLINE only (`HF_HUB_OFFLINE=1`: `./ccc run`, the panes and
`ccckit` set it; with the hub unreachable a pretrained load otherwise hangs for minutes). `ccckit._optional.available()`
lists what imports.
Threads: `./ccc run` gives each solver `OMP_NUM_THREADS = cores / concurrent solvers`; your pane has cores/4. ccckit's
LightGBM/XGBoost/torch follow it (`ccckit._optional.N_JOBS`; `CCC_NJOBS=8` overrides). If you call `lightgbm` / `xgboost` /
`torch` directly, pass `n_jobs=N_JOBS` / `torch.set_num_threads(N_JOBS)`: 8 solvers × 16 threads finished NO 0.8 s
LightGBM fit in 60 s (2 threads each: 1.5 s). Never let one process take every core.

Before parsing: read `levels/lN/PROFILE.md` (encoding, delimiter, header, odd tokens, unit gaps) and `FLAGS.md`.

## io + eda: loading, looking, writing
- `eda.report(df, target="Score", out_dir="eda")`: shape, NaN, duplicates, quantiles, **GAP flag** (unit mixes like °F in °C), correlations, and PNGs to open with Read
- `df = io.load(path, keep=["id"])`: sniffs delimiter + header, keeps strings, makes columns numeric where >80% parse ("seventeen", "3,2", "24.5C", `missing`/`?`/`nan` become NaN);
  dates (`2024-01-05`, `31.12.2024`), clock times and zero-padded ids (`000123`) stay strings (parse dates with `pd.to_datetime`), as do the `keep` columns
- `io.to_num(series)`: the same coercion for one column; `io.words_to_number("minus forty-two")` gives -42; `io.sniff(path)` → `(sep, has_header)`
- `io.write_lines(path, rows, sep=" ")`: one line per row, LF, no trailing spaces; `io.fmt(v, nd=2)` formats one value
- `io.compare_format(cand, sample)`: header, separator and blank-line differences against the example output

## paths: level data from any cwd (stdlib only; also re-exported by `ccckit.io`)
- `from ccckit.paths import level_file, level_dir` → `level_file(2, "in/train.csv")` (raises if missing), `level_dir(N)`,
  `level_dir()` (current level: `$CCC_LEVEL`), `repo_root()`, `levels_dir()` (honours `CCC_LEVELS_DIR`)
- never `../` or cwd-relative paths: candidates run from a temp copy, `final/` and the next level's `base.py`

## metrics (`M.REGISTRY[name] = (fn, "min"|"max")`; level.json `metric` uses these names)
- `rmse mse mae mape smape rmsle accuracy balanced_accuracy f1_macro f1_micro f1_weighted precision recall auc logloss r2 mcc spearman pearson`
- **one class vs macro**: `f1`, `precision_pos`, `recall_pos` score ONE class (default the rarer label = the anomaly; `pos_label=` to name it);
  `precision` / `recall` / `f1_macro` average over classes and give a different number (0.80 vs 0.64 on a 90/10 split). Match the statement's wording.
- clustering vs labels: `ari`, `nmi`; masks: `iou` (= `jaccard`), `dice`; id sets: `M.set_jaccard(a, b)`
- `M.topk_set_accuracy(true_lists, pred_lists, k)`, `M.mean_sq_euclid`, `M.chamfer` / `M.mean_chamfer`, `M.hits_at_k`, `M.ndcg_at_k_single`, `M.map_at_k`
- `M.best_label_mapping(y_true, clusters)` returns `(mapping, acc)`: Hungarian matching of cluster ids to labels
- `M.passes(name, value, threshold, strict=False)` respects direction; a value AT the bar passes unless the statement says "more than" / "below"
  (`strict=True`); keep a margin. Standalone gate: `python -m ccckit.harness gate out.txt --sample expected/x.out --metric rmse --threshold 3 --cv 2.4 --margin 0.2`

## tabular
- `train, test = tabular.split_known(df, "target")`: rows with or without the target
- `oof, pred, cv = tabular.cv_predict(train, test, "target", task="reg"|"clf", model="lgbm"|"hgb"|"xgb"|"linear", metric=M.rmse)`
  (`hgb` = sklearn HistGradientBoosting: NaN + categories natively, no extra package)
- entity panels: `groups="entity_col"` → GroupKFold (no entity in train AND validation); time order: `splitter=TimeSeriesSplit(5)` on
  sorted rows (rows never validated get NaN in `oof`); shuffled KFold on a panel = leak (CV 0.95, platform 0.6)
- `return_proba=True` (clf) → `(oof_proba, test_proba, cv, classes)` for threshold tuning / blends; `params={"class_weight": "balanced"}`
- `tabular.quick_compare(train, test, "target", task="reg", features=[...])`: linear and LGBM CV side by side (run both)

## holdout (w5: leak-free eval.py; solvers: train data only through `level_file()`)
- `shadow = holdout.make(N, {"in/train.csv": train.drop(hold.index)})`: builds `levels/lN/tests/holdout/levels/lN/` with the REDUCED
  train file and symlinks to everything else; `holdout.run(N, "w3-model", holdout_input)` runs the candidate with `CCC_LEVELS_DIR=shadow`,
  so its `level_file(N, "in/…")` reads the reduced data. Scoring a solve.py on rows still in its train file is a leak (T9 L5 ranked upside down).

## timeseries (entity × time panels)
- `ts.add_lags(df, key, time, cols, lags=(1,2,7), rolls=(7,28))`; `ts.backtest_windows(times, horizon, n_windows)` uses recent windows only
- `ts.topk_per_time(df, time, key, score, k=50)` breaks ties by key ascending; `ts.rank_blend(df, time, {"a": .6, "b": .4})`
- `ts.check_time_symmetry(a, b)`: correlation with reversed / negated / shifted copies (catches replayed data)

## cluster / projections
- `Z, sd, ratio = cluster.pca_report(X, n=2)`; `best, labels, all = cluster.try_clusterers(X, k=None, max_rows=10_000)` (KMeans/GMM/Ward/HDBSCAN
  by silhouette; above `max_rows` it selects on a subsample and labels every row: Ward + silhouette are O(n²), 50k rows would blow the 4 GB cap)
- `cluster.scatter_png(Z, "s.png", labels)`; `cluster.vector_as_image(v, "v.png")` tries every reshape (hidden pictures; prime lengths get padded grids)

## graph (routes / sequences)
- `graph.path_features(path)`: len, unique, closed, palindrome, revisits; `graph.group_features(paths)`; `graph.overlap_with(refs, p)`; `G = graph.build_graph(paths)`; `graph.node_features(G)` (degree, pagerank)

## image
- `files, arr = image.load_dir(dir, "*.png", size=(64,64))`; `image.color_mask(arr, (255,255,255), tol=0)`; `image.blobs(mask)` gives `(cx, cy, area)`
- `image.dominant_colors(arr, k=8)`: exact colour counts (shortcuts like "all class-X images contain colour C")
- `image.merge_occluded(a, b, occ_rgb)`: combine two views when the occluders never overlap
- `F = image.classic_features(arrs)`: torch-free pixels + colour histograms + HOG; then `pred, model = image.linear_head(F_tr, y, F_te)`
- `F = image.embed(arrs, "resnet18.a1_in1k")`: frozen pretrained features (see deep learning below); `image.finetune(..., seed=0)` last
  (deterministic per seed; ~3 s per epoch per 200 images at 200×200 on CPU; save the predictions / weights next to solve.py)

## text
- `pred, cv = text.tfidf_clf(train_texts, y, test_texts)`: word + char TF-IDF with logistic regression, macro-F1 CV (folds shrink to the smallest class)
- `labels, S = text.tfidf_zero_shot(texts, {"label": "description"})`; `idx, S = text.tfidf_nearest(queries, corpus, k)`
- `text.st_embed(texts, model)` (L2-normalised), `text.emb_clf / zero_shot / nearest`: sentence embeddings, default MiniLM

## deep learning (CPU; cached; check with `.venv/bin/python scripts/dl_models.py` → 7/7 load offline)
- Image backbones: `m = timm.create_model(name, pretrained=True, num_classes=0).eval()` gives pooled features (or just `image.embed(arrs, name)`;
  it applies the model's own resize/normalise). 4 threads, 96 px: `resnet18.a1_in1k` 512-d ~160 img/s · `efficientnet_b0.ra_in1k` 1280-d ~150 ·
  `convnext_tiny.fb_in22k_ft_in1k` 768-d ~35 (strongest supervised) · `vit_small_patch14_dinov2.lvd142m` 384-d (best generic; `img_size=224` → ~20 img/s, 518 px default ~4)
- CLIP (`openai/clip-vit-base-patch32`, ~45 img/s): `pred, S = image.clip_zero_shot(arrs, ["cat", "dog"])` (or
  `{label: "a photo of …"}`); `I, T = image.clip_embed(arrs, texts)` gives 512-d image/text vectors in one space.
- Text: `sentence-transformers/all-MiniLM-L6-v2` (384-d, ~1500 texts/s) and `BAAI/bge-small-en-v1.5` (384-d, ~700/s).
- Recipe: embed once, save `.npy`, then `linear_head` / `tabular.cv_predict` on the features; compare with classic_features.

## GPU: 16 GB VRAM, ROCm, through `~/.venv-gpu/bin/python` (torch 2.14.1+rocm7.2; same timm / transformers /
sentence-transformers / sklearn / lightgbm / numpy / pandas versions and the same offline model cache as .venv)
- Measured 2026-10-23: fp32 matmul ~17 TFLOPS (CPU 0.76); resnet18 embeddings ~5000 img/s (CPU ~50-160). `device = "cuda"`
  (ROCm uses the cuda API). `HIP_VISIBLE_DEVICES=0` is set for every agent and solver: device 1 would be the CPU's iGPU.
- Use it for: image / text embeddings and fine-tuning (CNN, small transformers), neural nets on tabular data, big
  matrix work (kNN distance matrices, PCA on large data). Not for: LightGBM / XGBoost (CPU is fine), branchy search.
- How: train / embed with the GPU python in the BACKGROUND (`HF_HUB_OFFLINE=1 ~/.venv-gpu/bin/python cand/<you>/train_gpu.py &`),
  save features / predictions / weights in your cand dir; solve.py (run by `./ccc run` on the CPU .venv) loads them via
  `Path(__file__).parent`, or calls the GPU python as a subprocess for inference.
- One GPU for the whole team: check `torch.cuda.mem_get_info()` before a big job, moderate batch sizes, retry smaller on an
  out-of-memory error, free it when done (end the process). Mixed precision (`torch.autocast("cuda", dtype=torch.float16)`) ~2x.

## When Python is too slow / hard search (live L7: 500 cases × 5000 asteroids, Python timed out and left 42/500 unsolved)
- Time the biggest input first: `time .venv/bin/python levels/lN/cand/<you>/solve.py levels/lN/in/<biggest> > /dev/null` (`./ccc run` prints the timeout)
- Independent cases → all cores: `from ccckit.par import map_cases, anytime`; `outs = map_cases(solve_case, cases, timeout=20, fallback=greedy)`: order kept,
  fn/cases need not pickle (forked), worker count fits [limits] solver_mem (memory measured, pool shrinks), timeout/error/crash → `fallback(case)`, progress on stderr
- Search with a time budget: `best = anytime(search, cases, deadline_s=100)` where `search(case, deadline)` yields better and better answers; each case gets an
  equal share of the time and keeps its last yield. One case: `opt.anneal(state, score_fn, move_fn, seconds=30)` (maximises; `opt.swap_move`, `opt.two_opt_move`)
- Hot loops over arrays: `@numba.njit(cache=True)` (numpy arrays, ints, floats; no pandas/objects; ~1 s compile per run); tips in `ccckit/search.py`
- C++: `.venv/bin/python -m ccckit.native init levels/lN/cand/<you>/` writes solve.cpp (whole-file reader, per-case loop on all cores, timer) + a solve.py
  wrapper. After **every** edit: `.venv/bin/python -m ccckit.native build levels/lN/cand/<you>/solve.cpp`, then `./ccc run N <you>` (build touches solve.py;
  without it ./ccc run keeps old outputs). Crash: `build … --san`, run `cand/<you>/solve_bin_san <input>`. Port a level: `init … --from levels/l<N-1>/final/solve.cpp`
- Scored levels, many variants / seeds at once: `.venv/bin/python -m ccckit.bench N v1.py v2.py solve_bin … --tl 20 --par 4
  --seeds 1-8 --pool <you>`: each run gets CCC_SEED + CCC_TL_S and one core, tests/check.py scores it, the table shows the
  best per file vs the best known, strict improvements go into levels/lN/pool/<you>/ (`--nice` for a background lottery)
- `from ccckit.search import bfs, astar, beam, grid_bfs, grid_path, grid_astar, BitSet, Packer`: each stops at max_states / deadline_s / memory and returns
  `r.found r.path r.moves r.cost r.reason` (`r.best`: closest state when capped); grid_* run in numba; dense int-coded states → `Packer` + `BitSet` (1 bit each)

Tests: `.venv/bin/python ccckit/tests/smoke.py` (~6 s), `smoke_dl.py` (torch parts SKIP when missing), `smoke_fast.py` (native via ./ccc run, par, search; ~30 s).
