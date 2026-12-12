"""./ccc burst: elastic headless EXPLORERS (Fable) on hard levels, each with its own approach and time cap.

  ./ccc burst N --approaches "A|B|C" [--model fable] [--effort high] [--minutes 45]
  ./ccc burst N --default [--count 5]          the default approach matrix (contest.toml [burst])
  ./ccc burst N --status                       explorers, their status files, gates, logs
  ./ccc burst N --stop [k]                     stop all explorers (or x<k>)
  ./ccc burst N --relaunch k --approach "D"    stop x<k>, give it a new approach and a fresh time cap

Explorer k (at most 6): task levels/lN/tasks/x<k>.md (prompts/explorer-task.md: statement pointers, brief.md, the
playbook's solver section, the solution contract, "Your approach: …", the due time), candidate cand/x<k>/, status
status/x<k>.json, log burst/x<k>.log (claude stream-json). It runs headless in its own memory-capped scope
ccc-agent-x<k>-<ms> (MemoryMax = [limits] worker_mem; its ./ccc run solvers get solver_mem; supervise's memguard
covers both): `timeout <minutes>m claude -p --model … --effort … --disallowedTools=… --append-system-prompt-file
prompts/roles/explorer.md "Read levels/lN/tasks/x<k>.md and do it."`. A small supervisor per explorer (`burst N --run-one k`, a transient
user service when systemd is there) waits for it, stops it on level.passed for N or a stop request, records a usage
limit it hit, and emits burst.started / burst.done {level, k, approach, rc, minutes, reason}. One burst per level at a
time. Auto-trigger: the orchestrator bursts at once on the last [burst] last_levels levels (game-info levelsInfo.count);
autopilot's fallback_tick launches the default matrix when nobody did within fallback_after_s of level.ready.
Efforts: explorers run at [burst] effort (high), the last [burst] deep_explorers of each burst at deep_effort (max):
the deep thinkers (A/B on an insight level: high solved it 3.7x faster than max, same answer).
LAST LEVELS, no handicap: autopilot's boost_tick relaunches the agents in [burst] boost_agents once per last level
(default only w2-fast → fable/high; same session, task re-sent; boost.applied), and an explorer that ends before its
level passes restarts at once with the next untried approach (queue → burst approaches → DEFAULT_APPROACHES →
"improve the current best candidate" / "start from scratch"), at most [burst] max_relaunches_per_explorer times
(burst.relaunch). `./ccc burst N --queue "X|Y"` adds approaches to the front of that pool.
The default matrix follows the level: THRESHOLD → data, OPTIMIZE / answers: many → search, EXACT / UNKNOWN → exact,
INTERACTIVE (no input files; `./ccc play`) → interactive: six POLICY approaches, and the task carries the policy.py
contract instead of the run/gate loop. [burst] improve_after_pass = "final" (default) | "all" (the game ranks by
score: every scored level keeps improving after its pass; `./ccc policy improve all` at T0) | false. [burst]
level_count = N when the game hides its count (a levels list without `count` is only trusted while it is longer than
the highest level seen; else `./ccc level N --set last_level=yes` marks a last level by hand).
FINAL scored level (harness/orch/final.py, contest.toml [final]): [final] explorers solving slots from the "final"
matrix (x1 EXPLOIT: improve the pool's best; the others EXPLORE: own method from scratch) plus one LIMIT slot (the
theoretical-limit agent, role card prompts/roles/bound.md, task steps STEPS_LIMIT); a relaunch keeps the slot's
kind (LIMIT continues, EXPLOIT improves the best, EXPLORE takes the next untried idea), up to [final] max_relaunches.
Tests: CCC_BURST_LAUNCHER="<program>" replaces claude; CCC_BURST_FALLBACK_S overrides the fallback delay.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .. import events
from .common import (LEVELS, ROOT, RUN, OrchError, cfg, epoch_since_seq, level_dir, level_mode, load_level, now_iso,
                     prompt_path, read_json, rel, write_json)

MAX_K = 6
DEFAULTS = {"model": "fable", "effort": "high", "explorers_last_levels": 5, "last_levels": 2, "minutes": 45,
            "launcher": "claude", "fallback_after_s": 180, "max_relaunches_per_explorer": 4, "boost": True,
            "boost_agents": {"w2-fast": "fable/high"}, "deep_explorers": 2, "deep_effort": "max",
            "improve_after_pass": "final",  # "final" (= true) | "all" (the game ranks by score) | false
            "level_count": 0}               # 0 = from game-info; set when the game hides its level count
NET_RETRY_MAX = 5       # quick exits on API Error / Connection error retried per explorer (same approach), then a normal exit
NET_WAIT_MAX_S = 1800   # longest wait for the bridge's net.up before retrying anyway
OUTAGE_WINDOW_S = 120   # an explorer that dies this early with a network error in its log did not get to work
OUTAGE_RE = re.compile(r"API Error|Connection error|ECONNRESET|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|fetch failed|"
                       r"network error|socket hang up", re.I)
BOOST_WAIT_S = 60  # boost after the pre-dispatch wrote the new tasks (or this long after level.ready)
GENERIC = ["improve the current best candidate: {best} (read verify/report.md and its gate; find where it loses, "
           "fix that, keep everything that works)",
           "start from scratch with a different model of the problem: re-read the statement and the slides, list "
           "the assumptions every candidate so far shares, drop one, solve under the new model"]
# Approach building blocks: (text, what an explicit approach must mention to already cover it).
_A = {
    "insight": ("exact structure / leak / insight: the answer hidden in the data or the story (reversal, copies, ids "
                "that match another file or an earlier level, a column that already is the target, a picture or "
                "password in a plot of the data, symmetry); prove it on the examples, then apply it exactly",
                r"exact|structure|insight|rule|revers|leak|symmetr|cop(y|ies)|hidden"),
    "forensics": ("clean data first + the simplest model: fix every data trap (°F/°C/K units, numbers written as words, "
                  "mojibake, outliers, NaN, duplicates, shifted columns), then linear / logistic / kNN / hand rules; "
                  "check every file against its own threshold; the simplest model that clears all files wins",
                  r"clean|forensic|simplest|linear|logistic|knn|units?\b"),
    "gbm": ("strong tabular model: LightGBM / XGBoost on engineered features (ratios, group stats, lags, date parts, "
            "counts), K-fold OOF on the level's own metric and per-file thresholds (preds/ + scores.csv); tune only "
            "until every file clears with margin",
            r"gbm|lightgbm|xgboost|boost|tabular|feature"),
    "domain": ("pretrained / domain model: images → timm CNN features (CPU, cached) + logistic or a short fine-tune, "
               "counting/shapes with OpenCV; text → sentence-transformers embeddings + linear; time series → lags, "
               "seasonality, statsmodels; groups → KMeans / DBSCAN / GMM with plots; routes → networkx",
               r"pretrained|timm|cnn|image|embedding|sentence|text|time[- ]series|cluster|deep|neural|torch"),
    "ml_exact": ("ML or domain model aimed at 100 %: LightGBM / pretrained features (images, text) / reverse-"
                 "engineering how the inputs were generated; look at what the model still gets wrong, those rows "
                 "usually reveal the exact rule",
                 r"\bml\b|model|statistic|generator|regress|learn|fit\b|reverse[- ]engineer|lightgbm|pretrained"),
    "brute": ("brute force on small cases + pattern mining: solve tiny instances exhaustively, print/plot them, find the "
              "structure, generalise it",
              r"brute|small[- ]case|pattern|exhaustive"),
    "search": ("heavy search / optimisation: a C++ (ccckit.native) or numba core, anytime output (valid first, then "
               "better), all cores via the per-case loop or ccckit.par",
               r"search|optimi[sz]|c\+\+|native|numba|anneal|beam|a\*|anytime|heuristic"),
    "alt": ("an alternative reading of the statement: assume the reading every model takes first is the trap (the "
            "level may have been tested against Claude); take the top ⚠ in traps.md or the most plausible other "
            "interpretation (which column is the target, output format and order, what the metric really rewards, an "
            "ambiguous rule, 'noise' that is signal) and solve under it",
            r"alternative|reading|interpret|traps|⚠|ambigu"),
    "ml_search": ("statistical / ML route or reverse-engineering the input generator: fit what the outputs depend on, "
                  "recover the generator's parameters, predict",
                  r"\bml\b|model|statistic|generator|regress|learn|fit\b|reverse[- ]engineer"),
    "exploit": ("refine the team's best code as a tree: start from the best solver + outputs per file (levels/lN/board.md "
                "holder, pool/, out/<holder>/); each round write 4-8 variants (one change each, rotate the lenses: "
                "speed-up / state encoding / neighbourhood incl. ruin-and-recreate / evaluation function), bench them in ONE "
                "call (`python -m ccckit.bench N v1 v2 … --pool <you>`), keep the per-file winners, one line per round in "
                "levels/lN/insights.md; the files with the largest gap first; idle cores: seed lottery of the best variant",
                r"exploit|improve the (current |team'?s )?best|pool|warm[- ]start|refine"),
    "f_lns": ("C++ simulated annealing with ruin-and-recreate (the AHC058 winner's edge): 70-90 % small moves + moves that "
              "remove 5-30 % of the solution (a block / one resource / one time window) and rebuild it with a randomised "
              "greedy; delta evaluation; exponential schedule; ALWAYS keep the best seen; log acceptance per move type; "
              "timescan (1x / 2x / 4x time, 3 seeds) before asking for more cores; seeds via ccckit.bench",
              r"anneal|\bsa\b|ruin|recreate|lns|neighbou?rhood"),
    "f_greedy": ("parametrised greedy + CPU tuning (FunSearch-style): a fast C++/numba backbone whose choice is a weighted "
                 "sum of 8-15 features of (candidate, state), weights on argv, ties randomised by CCC_SEED; let the CPU "
                 "tune the weights per file (ccckit.bench over weight vectors / seeds, hundreds of runs); every 15 min add "
                 "or replace features where the per-case losses point; never more than 5 tuned parameters at once",
                 r"greedy|constructive|priority|weights?|funsearch|tun(e|ing)"),
    "f_insight": ("experimental insight: instrument the current best (per-case / per-element loss, which constraint binds, "
                  "what the best cases share, the LIMIT agent's bound/BOUND.md), write 3 hypotheses about a DIFFERENT model "
                  "of the problem or the score into levels/lN/insights.md, test the cheapest first, then build the solver "
                  "that exploits the one that holds (humans beat AI here: a completely different solution)",
                  r"insight|instrument|hypothes|different model"),
    "f_mip": ("exact on windows: a MIP / CP-SAT / min-cost-flow model; small files to optimality (proven), big files: "
              "fix everything but a block of k related variables at the pool's best, solve the block in ≤ 10 s "
              "(scipy HiGHS / OR-Tools), keep if better, grow k while it solves fast",
              r"\bmip\b|\bilp\b|cp-sat|lp\b|flow|exact|window"),
    "portfolio": ("portfolio / ensemble: blend the OOF predictions in preds/ (mean, rank average, linear stacking) or "
                  "keep per file / per case the best candidate the local judge (tests/eval.py, tests/check.py) "
                  "accepts; fill gaps with the simplest valid answer",
                  r"portfolio|merge|ensemble|blend|stack|per[- ](case|file) best"),
    # INTERACTIVE levels (the state lives in the game): every approach is a policy.py, never a solve.py
    "p_greedy": ("simplest winning policy: rule-based / greedy from the visible state, a valid action every step, "
                 "`done` + answer as soon as the goal is reached or provable; the fastest route to a live win",
                 r"greedy|simplest|rule[- ]based|baseline"),
    "p_plan": ("planning policy: rebuild the known map / state from $CCC_PLAY_LOG each call, then BFS / A* / beam "
               "search to the goal (ccckit.search), shortest action sequence first",
               r"plan|bfs|a\*|beam|search|shortest"),
    "p_probe": ("information-gain policy: keep the set of hidden states consistent with every observation so far, "
                "pick the action that shrinks it most (probing, binary search, elimination), prove the answer, "
                "then `done`", r"probe|information|elimination|binary search|consistent|hidden state"),
    "p_sim": ("simulator first: from protocol/, raw/snaps/ and the statement write cand/x<k>/sim.py that reproduces "
              "the captured transitions exactly (replay them to check), then the policy that wins on it; report "
              "every rule the sim needed", r"simulat|replay|protocol|transition"),
    "p_alt": ("alternative reading of the game rules: assume the obvious mechanics (coordinate origin / axes, "
              "wrap-around, turn order, action cost, cooldown, what 'done' means) are the trap; test the other "
              "reading on the captured steps and play under it",
              r"alternative|reading|interpret|trap|ambigu|origin|wrap"),
    "p_learn": ("learn the game from its logs: mine levels/lN/play/*.jsonl and protocol/ for the transition / "
                "reward rule (fit it, check it on held-out steps), then act on the fitted model; a UI / canvas "
                "game needs a screen parser first (OpenCV on the screenshot → state)",
                r"learn|log|mine|fit|reward|screen|opencv|canvas"),
}
# Data/AI track: most levels are THRESHOLD (a metric bar per file) or EXACT data puzzles; search only where scored;
# INTERACTIVE levels get policies (no input files to run on).
MATRICES = {
    "data": ["insight", "forensics", "gbm", "alt", "domain", "portfolio"],          # THRESHOLD
    "exact": ["insight", "forensics", "brute", "alt", "ml_exact", "portfolio"],     # EXACT / UNKNOWN
    "search": ["insight", "brute", "search", "alt", "ml_search", "portfolio"],      # OPTIMIZE / answers: many
    "interactive": ["p_greedy", "p_plan", "p_probe", "p_sim", "p_alt", "p_learn"],  # INTERACTIVE (policy.py)
    # FINAL scored level (portfolio; research 2026-10-23: refinement + CPU search beat one-shot ideas)
    "final": ["exploit", "f_lns", "f_greedy", "f_insight", "f_mip", "alt", "ml_search", "insight", "brute"],
}
# the FINAL level's theoretical-limit agent (prompts/roles/bound.md): one extra slot, never a candidate
LIMIT_APPROACH = ("LIMIT: the theoretical limit of every file (a lower bound when lower is better, else an upper "
                  "bound): relaxations (LP / Lagrangian / problem-specific), exact solves of small cases, or the noise "
                  "floor of an ML score; bound/bounds.csv + bound/BOUND.md with the clues (prompts/roles/bound.md)")


def is_limit(approach) -> bool:
    return str(approach or "").strip().upper().startswith("LIMIT:")


def _unslot(approach) -> str:
    return re.sub(r"^\s*(EXPLOIT|EXPLORE|LIMIT):\s*", "", str(approach or ""), flags=re.I)


def slot_kind(approach) -> str:
    a = str(approach or "").strip().upper()
    return next((k for k in ("EXPLOIT", "EXPLORE", "LIMIT") if a.startswith(k + ":")), "")
DEFAULT_APPROACHES = [_A[k][0] for k in MATRICES["search"]]  # back-compat name: the search matrix
DEFAULT_COVERS = [_A[k][1] for k in MATRICES["search"]]


def is_interactive(lv: dict | None) -> bool:
    """Mode INTERACTIVE, or level.json `interactive` endpoints set: the explorers write policies, not solve.py."""
    lv = lv or {}
    return level_mode(lv) == "INTERACTIVE" or bool(lv.get("interactive"))


def matrix_kind(n: int | None) -> str:
    """[burst] matrix = auto (default) | data | exact | search | interactive. auto: INTERACTIVE → interactive
    (policies), OPTIMIZE or answers: many → search, THRESHOLD → data, anything else → exact."""
    forced = str(conf().get("matrix") or "auto")
    if forced in MATRICES:
        return forced
    try:
        lv = load_level(n) if n is not None else {}
    except Exception:
        lv = {}
    if is_interactive(lv):
        return "interactive"
    if n is not None and final_mode(n):
        return "final"
    mode = level_mode(lv or {})
    if mode == "OPTIMIZE" or str((lv or {}).get("answers") or "").lower() == "many":
        return "search"
    return "data" if mode == "THRESHOLD" else "exact"


def matrix(n: int | None) -> tuple[list[str], list[str]]:
    """(approaches, covers) of level n's default explorer matrix."""
    kind = matrix_kind(n)
    keys = MATRICES[kind]
    if kind == "final":  # slot kinds the orchestrator steers by (board.md): one EXPLOIT, the rest EXPLORE
        return ([("EXPLOIT: " if k == "exploit" else "EXPLORE: ") + _A[k][0] for k in keys], [_A[k][1] for k in keys])
    return [_A[k][0] for k in keys], [_A[k][1] for k in keys]


def final_mode(n: int | None) -> bool:
    from . import final
    return n is not None and final.final_mode(n)


def explorer_target(n: int | None) -> int:
    """Solving explorers a last-level burst is topped up to: [final] explorers on the final scored level, else
    [burst] explorers_last_levels (the LIMIT slot comes on top on the final level)."""
    if final_mode(n):
        from . import final
        return max(1, min(MAX_K - 1, int(final.conf().get("explorers") or 4)))
    return conf()["explorers_last_levels"]


def default_set(n: int, count: int | None = None) -> list[str]:
    return matrix(n)[0][:max(1, min(MAX_K, count or explorer_target(n)))]


STOP_GRACE_S = 20


def conf() -> dict:
    c = {**DEFAULTS, **(cfg().get("burst") or {})}
    c["explorers_last_levels"] = max(1, min(MAX_K, int(c["explorers_last_levels"])))
    return c


def bdir(n: int) -> Path:
    return level_dir(n) / "burst"


def state_path(n: int) -> Path:
    return bdir(n) / "state.json"


@contextmanager
def locked(n: int):
    bdir(n).mkdir(parents=True, exist_ok=True)
    with open(bdir(n) / ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def load(n: int) -> dict:
    return read_json(state_path(n), {}) or {}


def update(n: int, k: int, **kw) -> dict:
    with locked(n):
        st = load(n)
        rec = st.setdefault("explorers", {}).setdefault(str(k), {})
        rec.update(kw)
        write_json(state_path(n), st)
        return rec


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def running(rec: dict) -> bool:
    """Not ended and its supervisor (or, without one yet, the record) is alive."""
    if rec.get("ended"):
        return False
    return _alive(rec.get("wrapper_pid")) or time.time() - float(rec.get("queued", 0)) < 30


def active(n: int) -> dict[str, dict]:
    return {k: r for k, r in (load(n).get("explorers") or {}).items() if running(r)}


# ---------------------------------------------------------------- level count / auto-trigger

def highest_level_seen() -> int:
    """The highest level number the bridge / intake has reported in this contest (0 when none)."""
    try:
        evs = events.read(after=epoch_since_seq(), types=["level.detected", "level.ready", "level.passed"])
    except Exception:  # noqa: BLE001
        return 0
    return max((e["level"] for e in evs if isinstance(e.get("level"), int)), default=0)


def level_count() -> int | None:
    """The game's level count: [burst] level_count when > 0 (set it at T0 when the game hides its count), else
    levelsInfo.count from the game-info (run/capture) or the last game.info event. A `levels` list WITHOUT a `count`
    is trusted only when it is longer than the highest level seen so far: a game that reveals levels one at a time
    would otherwise make every level the "last" one (explorers, boost and improve-after-pass from L1). None = unknown."""
    try:
        forced = int(conf().get("level_count") or 0)
    except (TypeError, ValueError):
        forced = 0
    if forced > 0:
        return forced
    count, listed = None, None
    try:
        from ..bridge import common as BC
        gi = BC.load_game_info()
        c = (gi.get("levelsInfo") or {}).get("count")
        if isinstance(c, int) and c > 0:
            count = c
        elif gi:
            listed = len(BC.level_infos(gi)) or None
    except Exception:  # noqa: BLE001
        pass
    if count is None and listed is None:
        for ev in reversed(events.read(types=["game.info"])):
            if isinstance(ev.get("count"), int) and ev["count"] > 0:
                count = ev["count"]
                break
            if ev.get("levels"):
                listed = len(ev["levels"])
                break
    if count is not None:
        return count
    if listed is not None and listed > highest_level_seen():
        return listed
    return None


def is_last_level(n: int) -> bool:
    if final_mode(n):  # the final scored level (also `final_level: true` set by hand) is a last level
        return True
    c = level_count()
    if c is not None:
        return n >= c - int(conf()["last_levels"]) + 1
    try:  # unknown count: the orchestrator's call (`./ccc level N --set last_level=yes`)
        return load_level(n).get("last_level") is True
    except Exception:  # noqa: BLE001
        return False


def improve_mode() -> str:
    """[burst] improve_after_pass: "final" (default; true means the same) = only the scored FINAL level keeps
    improving after its pass; "all" = every scored level does (the game ranks by score: `./ccc policy improve all`
    at T0 writes run/policy.json "improve_after_pass", which overrides contest.toml); false / "no" = never."""
    v = conf().get("improve_after_pass", "final")
    try:
        from .policy import OVERRIDE
        over = (read_json(OVERRIDE, {}) or {}).get("improve_after_pass")
    except Exception:  # noqa: BLE001
        over = None
    if over is not None:
        v = over
    s = str(v).strip().lower()
    if s in ("false", "0", "no", "none", "off", "never", ""):
        return "no"
    return "all" if s == "all" else "final"


def improve_after_pass(n: int) -> bool:
    """A SCORED level whose pass is not the end (the score still ranks): explorers keep improving after level.passed
    and autopilot keeps submitting strict improvements. "final" (default): only n == levelsInfo.count (passing it
    unlocks nothing); "all": every scored level (see improve_mode). Everywhere else the next level is worth more.
    Explorers are relaunched with new approaches only on the last levels; elsewhere "all" lets a running explorer
    finish its time cap instead of stopping it at the pass."""
    mode = improve_mode()
    if mode == "no":
        return False
    try:
        lv = load_level(n)
    except Exception:  # noqa: BLE001
        return False
    if not (bool(lv.get("optimization")) or level_mode(lv) == "OPTIMIZE"):
        return False
    if mode == "all" or lv.get("final_level") is True:  # final_level: the count is unknown, the orchestrator knows
        return True
    c = level_count()
    return c is not None and n >= c


_TICK = {"at": 0.0}


def fallback_tick(force: bool = False) -> dict | None:
    """Autopilot, every loop: on a last level whose level.ready is older than fallback_after_s, not passed and with
    no burst yet (burst/state.json), launch the default approach matrix. Restart-safe: it only reads files/events."""
    now = time.time()
    if not force and now - _TICK["at"] < 10:
        return None
    _TICK["at"] = now
    from .level import passed_event
    delay = float(os.environ.get("CCC_BURST_FALLBACK_S") or conf()["fallback_after_s"])
    readies = {}
    for ev in events.read(types=["level.ready"]):
        if isinstance(ev.get("level"), int) and not ev.get("rerun"):
            readies.setdefault(ev["level"], ev)
    for n, ev in sorted(readies.items()):
        # a scored final level passes on its first valid upload (mock rehearsal 2026-10-23: 63 s after level.ready);
        # the burst is still wanted there (improve_after_pass)
        if state_path(n).exists() or not is_last_level(n) or (passed_event(n) and not improve_after_pass(n)):
            continue
        ts = datetime.fromisoformat(ev["ts"].replace("Z", "+00:00")).timestamp()
        if now - ts < delay:
            continue
        c = conf()
        try:
            out = start(n, default_set(n), source="autopilot-fallback")
        except OrchError as exc:
            events.emit("burst.skipped", level=n, reason=str(exc)[:200])
            continue
        return {"level": n, "explorers": len(out)}
    return None


# ---------------------------------------------------------------- last levels: boost + endless explorers

def _relaunch(name: str, model: str | None, effort: str) -> str:
    from . import team
    return team.relaunch(name, model, effort)


def boost_map() -> dict[str, tuple[str | None, str | None]]:
    """[burst] boost_agents {agent: "model/effort"}: "fable/high", "/max" (keep the model), "opus" (keep the effort)."""
    out = {}
    for name, spec in (conf().get("boost_agents") or {}).items():
        model, _, effort = str(spec).partition("/")
        out[name] = (model.strip() or None, effort.strip() or None)
    return out


def apply_boost(n: int) -> dict:
    """Relaunch each [burst] boost_agents agent not already on its target model/effort (run/overrides.json)."""
    from .common import members
    from .team import effective_model
    roster = {r[0]: r for r in members(False)}
    res = {"level": n, "agents": [], "already": [], "failed": []}
    for name, (model, effort) in boost_map().items():
        if name not in roster:
            continue
        cur = effective_model(name, roster[name][1], roster[name][2])
        want = (model or cur[0], effort or cur[1])
        if cur == want:
            res["already"].append(name)
            continue
        try:
            _relaunch(name, model, effort)
            res["agents"].append(f"{name}:{want[0]}/{want[1]}")
        except Exception as exc:  # noqa: BLE001 - one agent's failure never blocks the others
            res["failed"].append(f"{name}: {exc}"[:160])
    write_json(bdir(n) / "boost.json", {**res, "done": now_iso()})
    events.emit("boost.applied", **res)
    return res


_BOOST = {"at": 0.0}


def boost_tick(force: bool = False, wait: bool = False) -> list[int]:
    """Autopilot, every loop: the first time a last level is ready (after its pre-dispatch, or BOOST_WAIT_S),
    boost the solvers in a background thread (relaunches take ~20 s each). Returns the levels started."""
    import threading
    now = time.time()
    if (not force and now - _BOOST["at"] < 10) or not conf().get("boost", True):
        return []
    _BOOST["at"] = now
    from .level import passed_event
    started = []
    seen = set()
    for ev in events.read(types=["level.ready"]):
        n = ev.get("level")
        if not isinstance(n, int) or n in seen or ev.get("rerun"):
            continue
        seen.add(n)
        if (bdir(n) / "boost.json").exists() or not is_last_level(n) or passed_event(n):
            continue
        age = now - datetime.fromisoformat(ev["ts"].replace("Z", "+00:00")).timestamp()
        if not (level_dir(n) / "tasks" / ".predispatch.json").exists() and age < BOOST_WAIT_S:
            continue
        write_json(bdir(n) / "boost.json", {"level": n, "started": now_iso()})
        t = threading.Thread(target=apply_boost, args=(n,), name=f"boost-l{n}", daemon=True)
        t.start()
        if wait:
            t.join()
        started.append(n)
    return started


def best_cand(n: int) -> str:
    rep = read_json(level_dir(n) / "verify" / "report.json", {}) or {}
    if rep.get("cand"):
        return str(rep["cand"])
    gates = sorted((level_dir(n) / "verify").glob("gate-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for g in gates:
        if (read_json(g, {}) or {}).get("pass"):
            return g.stem[len("gate-"):]
    return "none passes the gate yet (take the most promising cand/*/)"


def next_approach(st: dict, n: int, k: int) -> str:
    """The pool, in order: queued (--queue), the burst's approaches, DEFAULT_APPROACHES, each once per level;
    then the two generic ones, alternating per explorer."""
    exp = st.get("explorers") or {}
    tried = {r.get("approach") for r in exp.values()} | {h.get("approach") for r in exp.values()
                                                         for h in r.get("history") or []}
    tried |= {_unslot(a) for a in tried if a}  # the final level stores "EXPLORE: X" for a queued "X"
    for a in list(st.get("queue") or []) + list(st.get("approaches") or []) + matrix(n)[0]:
        if a and a not in tried and _unslot(a) not in tried:
            return a
    mine = exp.get(str(k)) or {}
    gen = sum(1 for h in (mine.get("history") or []) + [mine] if any(
        str(h.get("approach", "")).startswith(g.split(":")[0]) for g in GENERIC))
    return GENERIC[gen % 2].format(best=best_cand(n))


def final_next(st: dict, n: int, k: int, approach) -> str:
    """The FINAL level keeps each slot's kind: LIMIT continues (its files are its memory), EXPLOIT improves the
    current best again, EXPLORE takes the next untried idea (queue → burst → final matrix), else starts from scratch."""
    if is_limit(approach):
        return str(approach)
    if slot_kind(approach) == "EXPLOIT":
        return "EXPLOIT: " + GENERIC[0].format(best=best_cand(n))
    nxt = next_approach(st, n, k)
    if slot_kind(nxt):
        return nxt
    return "EXPLORE: " + (GENERIC[1] if nxt.startswith(GENERIC[0].split(":")[0]) else nxt)


def _continue_explorer(n: int, k: int, rec: dict, rc, reason: str) -> dict | None:
    """Last levels: the explorer ended (exit / timeout) before the level passed → the same k restarts with the next
    approach (fresh time cap), unless it used max_relaunches_per_explorer. Returns the new record or None."""
    from . import sysd
    from .level import passed_event
    fm = final_mode(n)
    if fm:
        from . import final
        cap = int(final.conf().get("max_relaunches") or conf()["max_relaunches_per_explorer"])
    else:
        cap = int(conf()["max_relaunches_per_explorer"])
    passed = bool(passed_event(n))
    improving = passed and improve_after_pass(n)
    if reason not in ("exit", "timeout") or not is_last_level(n) or (passed and not improving) \
            or int(rec.get("relaunches") or 0) >= cap:
        return None
    with locked(n):
        st = load(n)
        cur = (st.get("explorers") or {}).get(str(k)) or rec
        if fm:
            nxt = final_next(st, n, k, cur.get("approach"))
        else:
            nxt = GENERIC[0].format(best=best_cand(n)) if improving else next_approach(st, n, k)
        hist = (cur.get("history") or []) + [{"approach": cur.get("approach"), "rc": rc, "reason": reason}]
        cur.update(approach=nxt, history=hist[-12:], relaunches=int(cur.get("relaunches") or 0) + 1,
                   unit=f"ccc-agent-x{k}-{sysd.unit_stamp()}",
                   due=(datetime.now() + timedelta(minutes=int(cur["minutes"]))).strftime("%H:%M"))
        st["explorers"][str(k)] = cur
        write_json(state_path(n), st)
        others = [(int(j), r.get("approach", "")) for j, r in st["explorers"].items() if int(j) != k]
    write_task(n, k, nxt, others, int(cur["minutes"]), cur.get("model") or "fable", cur.get("effort") or "high")
    events.emit("burst.relaunch", level=n, k=k, worker=f"x{k}", approach=nxt[:200], prev=str(rec.get("approach"))[:120],
                prev_rc=rc, prev_reason=reason, relaunches=cur["relaunches"], cap=cap)
    return cur


def launcher_words(launcher: str) -> list[str]:
    from .team import launcher_argv
    return shlex.split(os.environ.get("CCC_BURST_LAUNCHER") or "") or launcher_argv(launcher)


def contest_end_ts() -> float | None:
    """When the contest ends (epoch): CCC_CONTEST_END_TS (tests), else the platform's start (bridge epoch, set by
    contest arm) or contest.toml start_utc, plus [contest] duration_min. None when unknown."""
    raw = os.environ.get("CCC_CONTEST_END_TS")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    c = cfg().get("contest") or {}
    start = None
    try:
        from ..bridge import common as BC
        start = BC.contest_start_epoch()
    except Exception:  # noqa: BLE001
        start = None
    if start is None and c.get("start_utc"):
        try:
            start = datetime.fromisoformat(str(c["start_utc"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            start = None
    if start is None or not c.get("duration_min"):
        return None
    return float(start) + float(c["duration_min"]) * 60


def contest_over(grace_s: float = 60) -> bool:
    """True once the contest is over (+ grace): explorers stop and are never relaunched (4 × 120 min after 20:00
    would only burn usage)."""
    end = contest_end_ts()
    return end is not None and time.time() > end + grace_s


# ---------------------------------------------------------------- task + command

def short(approach: str, width: int = 60) -> str:
    s = re.split(r"[:;(]", approach, maxsplit=1)[0].strip() or approach
    return s[:width]


# prompts/explorer-task.md placeholders: {{STEPS}} (file levels: run/gate/mark; INTERACTIVE: sim/mark) and
# {{PLAY_SECTION}} (INTERACTIVE only: the policy.py contract of `./ccc play`, see prompts/jobs/w2-fast.interactive.md).
STEPS_FILES = """\
1. `./ccc mark {{N}} {{WORKER}} working "{{APPROACH_SHORT}}: reading"`
2. Build `{{L}}/cand/{{WORKER}}/solve.py` with your approach → `./ccc run {{N}} {{WORKER}} --example` → `--all`.
3. `./ccc gate {{N}} {{WORKER}}`; when it passes: `./ccc mark {{N}} {{WORKER}} candidate "{{APPROACH_SHORT}}: <result>"`.
4. Before {{DUE}}: final `./ccc mark` (candidate / done / blocked with what you learned), then stop."""
STEPS_PLAY = """\
1. `./ccc mark {{N}} {{WORKER}} working "{{APPROACH_SHORT}}: reading"`
2. Read {{L}}/detective/PROTOCOL.md and {{L}}/detective/sim/ when they exist (else {{L}}/protocol/, {{L}}/raw/snaps/*/
   and the statement) → `{{L}}/cand/{{WORKER}}/policy.py` with your approach (contract above).
3. Run it on the simulator over many seeds; when it reaches the goal:
   `./ccc mark {{N}} {{WORKER}} candidate "{{APPROACH_SHORT}}: sim <wins>/<runs>, mean <k> actions"`.
4. Before {{DUE}}: final `./ccc mark` (candidate / done / blocked with what you learned), then stop."""
PLAY_SECTION = """\
## INTERACTIVE level: your deliverable is a POLICY, not solve.py
The state lives in the game: there are no input files to run on. Do NOT run `./ccc run` / `./ccc gate` on this level
(nothing to run on) and ignore the solve.py contract below. Write `{{L}}/cand/{{WORKER}}/policy.py`, test it on w4's
simulator (`python {{L}}/detective/sim/sim.py --policy {{L}}/cand/{{WORKER}}/policy.py --episodes 50`; until it exists,
write a minimal `{{L}}/cand/{{WORKER}}/sim.py` of your own from `{{L}}/protocol/` (sanitized traffic),
`{{L}}/raw/snaps/*/` (page text, hidden text, screenshots: open the PNGs) and the statement), put
`sim <wins>/<runs>, mean <k> actions` in your status and mark candidate. Only the orchestrator plays it live
(`./ccc play {{N}} {{WORKER}} --dry-run`, then `./ccc play {{N}} {{WORKER}}`); you never touch the browser.
Endpoints: {{PLAY}}.
Policy contract (`./ccc play`): stdin = the game's state JSON exactly as the state endpoint returns it (an HTTP error
arrives as `{"_http_status": 409, …}`); stdout = ONE JSON object: the action body (e.g. `{"move": "N"}`), or
`{"done": true, "answer": "<upload text>"}` once the goal is reached or the answer is proven; keys starting with `_`
steer the request (`{"_path": "/api/…/reset"}` = new episode). UI mode (state_path "ui": clicks / keys / canvas):
stdin = `{"_mode": "ui", "text", "elements": [{text, sel, x, y, w, h, disabled}], "screenshot": <PNG path>}`;
stdout = `{"_ui": [{"click": sel} | {"click_xy": [x, y]} | {"key": "ArrowUp"} | {"type": "…", "into": sel} |
{"wait": s} | {"reload": true}]}`; wait while controls are disabled; a canvas game needs an OpenCV parser of the
screenshot first (parse(screen) → state → decide(state)). Memory: `$CCC_PLAY_LOG` = this episode's earlier steps
(JSON lines: state, action, response). Stateless, deterministic, < 2 s per call, no network, files next to
policy.py via `Path(__file__).parent`, never `../` or cwd paths. Sandbox level ({{SANDBOX}}): render a finished
episode's answer and look at the PNG before marking candidate."""


STEPS_LIMIT = """\
1. `./ccc mark {{N}} {{WORKER}} working "LIMIT: reading"`
2. Read the statement, {{L}}/tests/check.py (the exact score; until it exists: the statement's formula) and the inputs
   ({{L}}/PROFILE.md). Not the team's approaches yet (brief.md's approach matrix, board.md): your view stays independent.
3. By +20 min: a first limit per file in `{{L}}/bound/bounds.csv` (header `file_id,case,bound,method,proven`, one
   `total` row per file) and `{{L}}/bound/BOUND.md` (first line = the summary);
   `./ccc mark {{N}} {{WORKER}} working "LIMIT: <summary>"`.
4. Then tighten (exact solves of small cases: proven optima go into {{L}}/pool/{{WORKER}}/ as complete files), compare
   with {{L}}/board.md (our best, the leaderboard top) and write the clues into BOUND.md; re-mark at each step.
5. Before {{DUE}}: `./ccc mark {{N}} {{WORKER}} done "LIMIT: <summary>"`, then stop. Never mark `candidate`."""


def write_task(n: int, k: int, approach: str, others: list[str], minutes: int, model: str = "fable",
               effort: str = "high") -> Path:
    from .level import base_ctx, hard_section, render, worker_ctx
    lv = load_level(n)
    w = f"x{k}"
    ctx = worker_ctx(base_ctx(n, lv), w, minutes)
    play = is_interactive(lv)
    limit = is_limit(approach)
    pool = f", {ctx['L']}/pool/{w}/" if level_mode(lv) == "OPTIMIZE" else ""
    ctx.update(APPROACH=approach, APPROACH_SHORT=short(approach).replace('"', "'"), MODEL=model, EFFORT=effort,
               OTHERS="; ".join(f"x{j}: {short(a)}" for j, a in others) or "none",
               HARD_SECTION="" if play or limit else hard_section("w2-fast"),
               PLAY_SECTION=PLAY_SECTION if play else "",
               STEPS=STEPS_LIMIT if limit else STEPS_PLAY if play else STEPS_FILES,
               OWN_PATHS=(f"{ctx['L']}/bound/{pool}, {ctx['L']}/status/{w}.json" if limit
                          else f"{ctx['L']}/cand/{w}*/{pool}, {ctx['L']}/status/{w}.json"))
    text = render(prompt_path("explorer-task.md").read_text(encoding="utf-8"), ctx)
    p = level_dir(n) / "tasks" / f"{w}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def explorer_env(k: int) -> dict:
    """The explorer process env: verify.pane_env() (the panes' lines: pretrained models from the local cache only,
    BLAS/OpenMP thread caps so 12 agents share 16 cores), no Claude auto-update mid-contest, CCC_AGENT=x<k>."""
    from .verify import pane_env
    return {**os.environ, **pane_env(), "DISABLE_AUTOUPDATER": "1", "CCC_AGENT": f"x{k}"}


def explorer_argv(n: int, k: int, rec: dict) -> list[str]:
    from . import sysd
    from .team import AGENT_DENY
    task = rel(level_dir(n) / "tasks" / f"x{k}.md")
    pre = sysd.scope_argv(rec["unit"], sysd.limit("worker_mem")) if sysd.scope_ok() else []
    return pre + ["timeout", "--kill-after=30", f"{int(rec['minutes'])}m"] + launcher_words(rec["launcher"]) + [
        "-p", "--model", rec["model"], "--effort", rec["effort"],
        f"--disallowedTools={AGENT_DENY}",  # '=' form: the variadic flag must not swallow the prompt
        "--strict-mcp-config",  # no MCP servers at all (the pilot alone gets the browser), like team.agent_argv
        "--append-system-prompt-file", "prompts/roles/bound.md" if is_limit(rec.get("approach")) else "prompts/roles/explorer.md",
        "--output-format", "stream-json", "--verbose",
        f"Read {task} and do it."]


def _spawn_supervisor(n: int, k: int) -> tuple[int | None, str | None]:
    """`./ccc burst N --run-one k` as a transient user service (survives herdr / autopilot restarts), else detached."""
    from . import sysd
    argv = [sys.executable, "-m", "harness.cli", "burst", str(n), "--run-one", str(k)]
    log = bdir(n) / f"x{k}.supervisor.log"
    if sysd.services_ok():
        unit = sysd.service_name(f"ccc-burst-l{n}-x{k}-{sysd.unit_stamp()}")
        ok, msg = sysd.service_start(unit, argv, log)
        if ok:
            for _ in range(50):
                pid = sysd.main_pid(unit)
                if pid:
                    return pid, unit
                time.sleep(0.1)
            return None, unit
    with open(log, "ab") as out:
        p = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
    return p.pid, None


def top_up(approaches: list[str], target: int, n: int | None = None) -> list[str]:
    """Add level n's default approaches (matrix) the given ones do not already cover until `target` explorers."""
    given, out = list(approaches), list(approaches)
    for d, pat in zip(*matrix(n)):
        if len(out) >= min(target, MAX_K):
            break
        if d not in out and not any(re.search(pat, a, re.I) for a in given):  # only the given ones cover a default
            out.append(d)
    return out


def start(n: int, approaches: list[str], model: str | None = None, effort: str | None = None,
          minutes: int | None = None, source: str = "cli",
          count: int | None = None, exact: bool = False) -> list[dict]:
    """Launch a burst. On the last levels the count is topped up to [burst] explorers_last_levels with default
    approaches not already covered (always: the rule is a minimum there); elsewhere only to an explicit `count`,
    never with exact=True. Returned records carry "topped_up": True for the added ones."""
    from . import sysd
    from .level import passed_event
    approaches = [a.strip() for a in approaches if a and a.strip()]
    if not approaches:
        raise OrchError('no approaches: --approaches "A|B|C" or --default')
    given = len(approaches)
    if is_last_level(n):
        approaches = top_up([a for a in approaches if not is_limit(a)], max(explorer_target(n), count or 0), n) \
            + [a for a in approaches if is_limit(a)]
    elif count and not exact:
        approaches = top_up(approaches, count, n)
    if final_mode(n) and not any(is_limit(a) for a in approaches):
        from . import final
        if final.conf().get("bound_agent", True):  # the FINAL level always gets its theoretical-limit agent
            approaches = approaches[:MAX_K - 1] + [LIMIT_APPROACH]
    if len(approaches) > MAX_K:
        raise OrchError(f"at most {MAX_K} explorers per burst (got {len(approaches)})")
    if not level_dir(n).is_dir():
        raise OrchError(f"no level dir {rel(level_dir(n))}")
    if passed_event(n) and not improve_after_pass(n):  # the scored FINAL level keeps improving after its pass
        raise OrchError(f"level {n} already passed")
    c = conf()
    explicit_effort = effort
    model, effort = model or c["model"], effort or c["effort"]
    minutes = int(minutes or c["minutes"])
    solvers = [j for j, a in enumerate(approaches, 1) if not is_limit(a)]
    n_deep = min(int(c["deep_explorers"]), len(solvers) - 1) if not explicit_effort else 0
    deep = set(solvers[len(solvers) - n_deep:]) if n_deep > 0 else set()

    def effort_of(k: int) -> str:  # the last deep_explorers solving explorers think longer (unless --effort was given)
        if is_limit(approaches[k - 1]):
            from . import final
            return explicit_effort or str(final.conf().get("bound_effort") or effort)
        return c["deep_effort"] if k in deep else effort
    with locked(n):
        st = load(n)
        live = {k: r for k, r in (st.get("explorers") or {}).items() if running(r)}
        if live:
            raise OrchError(f"a burst is already running on level {n} (x{', x'.join(sorted(live))}): "
                            f"`./ccc burst {n} --status`, `--stop`, or `--relaunch k --approach …`")
        stamp = time.time()
        st.update(level=n, started=now_iso(), source=source, model=model, effort=effort, minutes=minutes,
                  approaches=approaches)
        exp = st.setdefault("explorers", {})
        recs = []
        for k, a in enumerate(approaches, 1):
            others = [(j, b) for j, b in enumerate(approaches, 1) if j != k]
            task = write_task(n, k, a, others, minutes, model, effort_of(k))
            if not is_limit(a):  # the LIMIT agent writes no candidate (bound/ + pool/ only)
                (level_dir(n) / "cand" / f"x{k}").mkdir(parents=True, exist_ok=True)
            prev = exp.get(str(k)) or {}
            hist = (prev.get("history") or []) + ([{x: prev.get(x) for x in ("approach", "rc", "reason", "minutes_run")}]
                                                 if prev else [])
            rec = {"k": k, "approach": a, "launcher": c["launcher"], "model": model, "effort": effort_of(k), "minutes": minutes,
                   "task": rel(task), "log": rel(bdir(n) / f"x{k}.log"), "queued": stamp, "topped_up": k > given,
                   "due": (datetime.now() + timedelta(minutes=minutes)).strftime("%H:%M"),
                   "unit": f"ccc-agent-x{k}-{sysd.unit_stamp()}", "source": source, "history": hist[-5:]}
            exp[str(k)] = rec
            recs.append(rec)
        write_json(state_path(n), st)
    for rec in recs:
        pid, unit = _spawn_supervisor(n, rec["k"])
        update(n, rec["k"], wrapper_pid=pid, wrapper_unit=unit)
    return recs


# ---------------------------------------------------------------- one explorer's supervisor

def _scope_active(unit: str | None) -> bool:
    if not unit:
        return False
    try:
        return subprocess.run(["systemctl", "--user", "is-active", "--quiet", f"{unit}.scope"],
                              capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _kill_scope(unit: str | None) -> None:
    if unit:
        subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", f"{unit}.scope"], capture_output=True, timeout=20)


def _stop_proc(p: subprocess.Popen, unit: str | None) -> None:
    from . import sysd
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        p.wait(STOP_GRACE_S)
        # school run 2026-10-23: the wrapper exited 143 but x1's claude lived on in its scope (Fable usage, 10+ min):
        # the wrapper's exit proves nothing about the scope
        if sysd.scope_ok() and _scope_active(unit):
            _kill_scope(unit)
        return
    except subprocess.TimeoutExpired:
        pass
    if unit and sysd.scope_ok():
        subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", f"{unit}.scope"], capture_output=True, timeout=20)
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    p.wait(10)


def _log_evidence(log: Path, start: int, rx: re.Pattern) -> str | None:
    """A line matching `rx` in this attempt's part of the log (from byte `start`): the final result event or a
    plain (non-JSON) line, never tool output."""
    try:
        with open(log, "rb") as f:
            f.seek(max(start, log.stat().st_size - 20000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for ln in reversed(tail):
        txt = ln
        if ln.startswith("{"):
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if ev.get("type") != "result":
                continue
            txt = str(ev.get("result") or "") + " " + str(ev.get("error") or "")
        if rx.search(txt):
            return txt.strip()[:200]
    return None


def _limit_evidence(log: Path, start: int = 0) -> str | None:
    """The usage-limit message in this attempt's part of the log."""
    from .team import LIMIT_RE
    return _log_evidence(log, start, LIMIT_RE)


def _net_down() -> bool:
    try:
        from ..bridge import net
        return bool(net.is_down())
    except Exception:  # noqa: BLE001
        return False


def _outage_evidence(log: Path, start: int = 0) -> str | None:
    """Why a quick exit looks like a network blip: the bridge's net.down, or an API / connection error in the log."""
    if _net_down():
        return "bridge: net.down"
    return _log_evidence(log, start, OUTAGE_RE)


def _wait_net(n: int, k: int) -> str | None:
    """Wait for the network before retrying the same approach: while the bridge says net.down, until net.up (at most
    NET_WAIT_MAX_S); a bare API error: CCC_BURST_NET_WAIT_S (20 s). Returns the stop reason when the explorer must
    end meanwhile (stopped / level.passed / contest.ended), else None."""
    from .level import passed_event
    was_down = _net_down()
    end = time.time() + (NET_WAIT_MAX_S if was_down else float(os.environ.get("CCC_BURST_NET_WAIT_S") or 20))
    while time.time() < end:
        if (bdir(n) / f"stop-x{k}").exists() or (bdir(n) / "stop-all").exists():
            return "stopped"
        if passed_event(n) and not improve_after_pass(n):
            return "level.passed"
        if contest_over():
            return "contest.ended"
        if was_down and not _net_down():
            break
        time.sleep(1)
    return None


def run_one(n: int, k: int) -> int:
    from . import sysd
    from .level import passed_event
    rec = (load(n).get("explorers") or {}).get(str(k))
    if not rec:
        print(f"no explorer x{k} on level {n}", file=sys.stderr)
        return 2
    stop_file = bdir(n) / f"stop-x{k}"
    stop_file.unlink(missing_ok=True)
    env = explorer_env(k)
    log = ROOT / rec["log"]
    t_first = time.time()
    while True:  # a network blip retries with the same approach
        argv = explorer_argv(n, k, rec)
        t0 = time.time()
        with open(log, "ab") as out:
            out.write(f"# {now_iso()} {shlex.join(argv)}\n".encode())
            out.flush()
            start_at = out.tell()
            p = subprocess.Popen(argv, cwd=ROOT, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 env=env, start_new_session=True)
        update(n, k, pid=p.pid, wrapper_pid=os.getpid(), started_at=now_iso(), state="running")
        events.emit("burst.started", level=n, k=k, worker=f"x{k}", approach=rec["approach"][:200],
                    model=rec["model"], effort=rec["effort"], minutes=rec["minutes"],
                    source=rec.get("source"))
        reason = None
        while p.poll() is None:
            time.sleep(2)
            if (bdir(n) / f"stop-x{k}").exists() or (bdir(n) / "stop-all").exists():
                reason = "stopped"
            elif passed_event(n) and not improve_after_pass(n):
                reason = "level.passed"
            if reason:
                _stop_proc(p, rec.get("unit"))
                break
        rc = p.wait()
        secs = time.time() - t0
        if reason is None:
            reason = "timeout" if rc in (124, 137) and secs >= rec["minutes"] * 60 - 30 else "exit"
        if reason == "exit" and _limit_evidence(log, start_at):
            reason = "usage-limit"
        nrec = _continue_explorer(n, k, rec, rc, reason)
        if nrec is not None:  # last level not passed yet: keep working with the next approach
            rec = nrec
            continue
        if reason in ("exit", "timeout") and is_last_level(n) and int(rec.get("relaunches") or 0) >= int(
                conf()["max_relaunches_per_explorer"]):
            reason = "relaunch cap"
        break
    mins = round((time.time() - t_first) / 60, 1)
    stf = read_json(level_dir(n) / "status" / f"x{k}.json", {}) or {}
    update(n, k, rc=rc, reason=reason, ended=now_iso(), minutes_run=mins, state="ended")
    events.emit("burst.done", level=n, k=k, worker=f"x{k}", approach=rec["approach"][:200], rc=rc, minutes=mins,
                reason=reason, status=stf.get("state"),
                summary=str(stf.get("summary") or "")[:200])
    return 0


# ---------------------------------------------------------------- stop / relaunch / status

def stop(n: int, k: int | None = None, wait_s: float = 40) -> list[str]:
    st = load(n)
    targets = {kk: r for kk, r in (st.get("explorers") or {}).items() if k is None or kk == str(k)}
    bdir(n).mkdir(parents=True, exist_ok=True)
    for kk in targets:
        (bdir(n) / f"stop-x{kk}").touch()
    end = time.time() + wait_s
    while time.time() < end and any(running(r) for r in (load(n).get("explorers") or {}).values()
                                    if r.get("k") is not None and str(r["k"]) in targets):
        time.sleep(1)
    out = []
    for kk, r in (load(n).get("explorers") or {}).items():
        if kk not in targets:
            continue
        if running(r):  # supervisor unresponsive: kill the explorer scope and record it ourselves
            if r.get("unit"):
                subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", f"{r['unit']}.scope"], capture_output=True)
            if r.get("pid"):
                try:
                    os.killpg(int(r["pid"]), signal.SIGKILL)
                except OSError:
                    pass
            update(n, int(kk), ended=now_iso(), reason="stopped (forced)", state="ended")
            events.emit("burst.done", level=n, k=int(kk), worker=f"x{kk}", approach=str(r.get("approach"))[:200],
                        rc=None, minutes=None, reason="stopped (forced)")
            out.append(f"x{kk}: forced")
        elif _scope_active(r.get("unit")):  # recorded as ended, but its scope still holds a live process
            _kill_scope(r.get("unit"))
            out.append(f"x{kk}: {r.get('reason') or 'ended'} (orphan scope killed)")
        else:
            out.append(f"x{kk}: {r.get('reason') or 'ended'}")
    return out


def relaunch(n: int, k: int, approach: str, minutes: int | None = None) -> dict:
    from . import sysd
    st = load(n)
    prev = (st.get("explorers") or {}).get(str(k))
    if prev and running(prev):
        stop(n, k)
    (bdir(n) / f"stop-x{k}").unlink(missing_ok=True)
    (bdir(n) / "stop-all").unlink(missing_ok=True)
    c = conf()
    minutes = int(minutes or (prev or {}).get("minutes") or c["minutes"])
    others = [(int(j), r.get("approach", "")) for j, r in (st.get("explorers") or {}).items() if int(j) != k]
    task = write_task(n, k, approach, others, minutes, (prev or {}).get("model") or c["model"],
                      (prev or {}).get("effort") or c["effort"])
    with locked(n):
        st = load(n)
        old = (st.get("explorers") or {}).get(str(k)) or {}
        hist = (old.get("history") or []) + ([{x: old.get(x) for x in ("approach", "rc", "reason", "minutes_run")}]
                                             if old else [])
        rec = {"k": k, "approach": approach, "launcher": c["launcher"], "model": old.get("model") or c["model"],
               "effort": old.get("effort") or c["effort"], "minutes": minutes, "task": rel(task),
               "log": rel(bdir(n) / f"x{k}.log"), "queued": time.time(),
               "due": (datetime.now() + timedelta(minutes=minutes)).strftime("%H:%M"),
               "unit": f"ccc-agent-x{k}-{sysd.unit_stamp()}", "source": "relaunch", "history": hist[-5:]}
        st.setdefault("explorers", {})[str(k)] = rec
        write_json(state_path(n), st)
    pid, unit = _spawn_supervisor(n, k)
    return update(n, k, wrapper_pid=pid, wrapper_unit=unit)


def status_lines(n: int) -> list[str]:
    st = load(n)
    exp = st.get("explorers") or {}
    if not exp:
        return [f"L{n}: no burst"]
    lines = [f"L{n} burst ({st.get('source')}, {st.get('model')}/{st.get('effort')}, started {st.get('started', '')[11:19]})"]
    for kk in sorted(exp, key=int):
        r = exp[kk]
        sf = read_json(level_dir(n) / "status" / f"x{kk}.json", {}) or {}
        g = read_json(level_dir(n) / "verify" / f"gate-x{kk}.json")
        gate = "-" if not g else ("PASS" if g.get("pass") else "fail")
        log = ROOT / r.get("log", "")
        size = log.stat().st_size // 1024 if log.is_file() else 0
        run = "running" if running(r) else f"ended {r.get('reason')} rc={r.get('rc')} {r.get('minutes_run')}m"
        lines.append(f"  x{kk} {short(r.get('approach', ''), 34):34s} {str(r.get('launcher')):6s} "
                     f"{r.get('model')}/{str(r.get('effort')):4s} {run:30s} due "
                     f"{r.get('due')} gate {gate:4s} log {size}K · {sf.get('state', '-')}: "
                     f"{str(sf.get('summary', ''))[:90]}")
    return lines


def cmd_burst(a) -> int:
    n = a.N
    if a.run_one is not None:
        return run_one(n, a.run_one)
    if a.status:
        print("\n".join(status_lines(n)))
        return 0
    if a.stop is not None:
        k = None if a.stop == "all" else int(str(a.stop).lstrip("x"))
        print("\n".join(stop(n, k)) or "nothing to stop")
        return 0
    if a.queue:
        with locked(n):
            st = load(n)
            st["queue"] = list(st.get("queue") or []) + [x.strip() for x in a.queue.split("|") if x.strip()]
            write_json(state_path(n), st)
        print(f"queued for the next explorer that ends: {len(st['queue'])} approach(es) waiting")
        return 0
    if a.relaunch is not None:
        if not a.approach:
            raise OrchError("--relaunch k needs --approach \"<new approach>\"")
        r = relaunch(n, int(str(a.relaunch).lstrip("x")), a.approach, a.minutes)
        print(f"x{r['k']} relaunched on {r['launcher']} ({r['minutes']} min, due {r['due']}): {short(r['approach'])}")
        return 0
    c = conf()
    if a.default:
        apps = default_set(n, a.count)
    else:
        apps = (a.approaches or "").split("|")
    last = is_last_level(n)
    if a.exact_count and last:
        print(f"note: --exact-count ignored: L{n} is one of the last {c['last_levels']} levels, where a burst has at "
              f"least [burst] explorers_last_levels = {c['explorers_last_levels']} explorers")
    recs = start(n, apps, a.model, a.effort, a.minutes,
                 count=None if a.default else a.count, exact=a.exact_count)
    for r in recs:
        print(f"x{r['k']} on {r['launcher']} ({r['model']}/{r['effort']}, {r['minutes']} min, due {r['due']}): "
              f"{short(r['approach'])}{'  [default, topped up]' if r.get('topped_up') else ''} → {r['task']}")
    added = [r for r in recs if r.get("topped_up")]
    if added:
        why = (f"last level: [burst] explorers_last_levels = {c['explorers_last_levels']}" if last
               else f"--count {a.count}")
        print(f"topped up {len(recs) - len(added)} → {len(recs)} explorers ({why}) with default approaches your list "
              f"did not cover: " + ", ".join(f"x{r['k']} {short(r['approach'], 40)}" for r in added))
    print(f"status: ./ccc burst {n} --status · stop: ./ccc burst {n} --stop [k] · logs: {rel(bdir(n))}/x<k>.log")
    return 0
