"""Deterministic level content for the mock platform: inputs, hidden truth, graders.

Scenario "Weather Watch" (Data/AI flavoured), 4 levels. File ids and verdict shapes follow
docs/PLATFORM.md (live recon of the real engine): ids like 0-example, 1-a, 2-b; case line numbers
are 0-based with an exclusive end; caseState CORRECT / WRONG_SOLUTION / PARSING_ERROR / NOT_GIVEN.

  L1 exact         rank stations (temperature desc, humidity asc, then HIGHEST id first: that last rule is only in
                   the game's Hints tab); number words, mojibake header
  L2 optimization  predict the missing comfort score; RMSE thresholds; some temp_c values are °F
  L3 threshold     classify station climate (macro-F1 > 0.9); has a sandbox app; >2000 m is alpine
  L4 exact         L3's data with every character reversed and labelled/unlabelled rows swapped

Variant v3 plays another level set (`game("v3")`): L1, L2, then an INTERACTIVE level 3 ("hunt": walk a
grid and probe for a hidden logger through the game API; no answer in the files), then v1's L3 as level 4.
Level content is keyed by a content id (1-4 or "hunt"); `Game` maps a variant's level numbers to it.

Everything is a pure function of (seed, level) so the server, `mock solve` and tests agree.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from functools import lru_cache

LEVEL_COUNT = 4
INPUT_FILES = {
    1: ["0-example", "1-a", "2-b", "3-c"],
    2: ["0-example", "1-a", "2-b"],
    3: ["0-example", "1-a", "2-b"],
    4: ["0-example", "1-main"],
    "hunt": ["0-example", "1-world"],
}
UNSCORED = ["0-example"]
META = {  # levelsInfo flags (game-info)
    1: {"optimization": False, "sandbox": False, "scoreDirection": "LOWER_IS_BETTER"},
    2: {"optimization": True, "sandbox": False, "scoreDirection": "LOWER_IS_BETTER"},
    3: {"optimization": False, "sandbox": True, "scoreDirection": "LOWER_IS_BETTER"},
    4: {"optimization": False, "sandbox": False, "scoreDirection": "LOWER_IS_BETTER"},
    "hunt": {"optimization": False, "sandbox": True, "scoreDirection": "LOWER_IS_BETTER"},
}
TITLES = {1: "Heat Ranking", 2: "Comfort Score", 3: "Station Climates", 4: "Echoes", "hunt": "The Lost Logger"}
RMSE_MAX = {"0-example": 3.0, "1-a": 3.0, "2-b": 2.0}  # L2: accepted if RMSE < value
F1_MIN = 0.9  # L3: accepted if macro-F1 > value
CLASSES = ["alpine", "coastal", "desert", "forest"]
L4_SOURCE = {"0-example": "0-example", "1-main": "2-b"}  # L4 file id -> the L3 file it mirrors


def scored(n: int) -> list[str]:
    return [f for f in INPUT_FILES[n] if f not in UNSCORED]


def in_name(level: int, fid: str) -> str:
    return f"in_level-{level}_{fid}.txt"


def out_name(level: int, fid: str) -> str:
    return f"out_level-{level}_{fid}.txt"


@dataclass
class Level:
    level: int
    inputs: dict = field(default_factory=dict)    # fid -> input text
    expected: dict = field(default_factory=dict)  # fid -> reference output text (truth)
    truth: dict = field(default_factory=dict)     # fid -> grader data


def _rng(seed: int, level: int, fid: str) -> random.Random:
    return random.Random(f"{seed}/{level}/{fid}")


def _case(state: str, msg: str, start: int, end: int, **extra) -> dict:
    return {"isCorrect": state == "CORRECT", "caseState": state, "caseMessage": msg,
            "startLineNumber": start, "endLineNumberExcl": end, **extra}


def _lines(text: str) -> list[str]:
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in text.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


# ---------------------------------------------------------------- number words (L1 trap)
_UNITS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
          "fifteen sixteen seventeen eighteen nineteen").split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def num_to_words(n: int) -> str:
    if n < 0:
        return "minus " + num_to_words(-n)
    if n < 20:
        return _UNITS[n]
    t, u = divmod(n, 10)
    return _TENS[t] + ("" if u == 0 else "-" + _UNITS[u])


# ---------------------------------------------------------------- L1
L1_HEADER = "station,Temperature [°C],Humidity [%]"
L1_HEADER_MOJIBAKE = "station,Temperature [Â°C],Humidity [%]"  # UTF-8 read as Latin-1 upstream
L1_SIZES = {"0-example": 5, "1-a": 8, "2-b": 60, "3-c": 2500}


def _gen_l1(seed: int) -> Level:
    L = Level(1)
    for fid in INPUT_FILES[1]:
        rng = _rng(seed, 1, fid)
        n = L1_SIZES[fid]
        ids = sorted(rng.sample(range(1, n * 3 + 2), n))
        rows = [[i, rng.randint(-15, 42), rng.randint(5, 95)] for i in ids]
        for _ in range(max(1, n // 4)):  # ties on temperature, sometimes on humidity too
            a, b = rng.sample(range(n), 2)
            rows[b][1] = rows[a][1]
            if rng.random() < 0.5:
                rows[b][2] = rows[a][2]
        if fid in UNSCORED:  # the example has no full tie, so it can't reveal the hidden tie-break rule
            while True:
                seen, clash = set(), None
                for r in rows:
                    if (r[1], r[2]) in seen:
                        clash = r
                        break
                    seen.add((r[1], r[2]))
                if clash is None:
                    break
                clash[2] = clash[2] + 1 if clash[2] < 95 else clash[2] - 50
        else:  # every scored file has at least one full tie (same temperature and humidity)
            a, b = rng.sample(range(n), 2)
            rows[b][1], rows[b][2] = rows[a][1], rows[a][2]
        body = [L1_HEADER_MOJIBAKE if fid == "2-b" else L1_HEADER]
        for k, (i, t, h) in enumerate(rows):
            ts, hs = str(t), str(h)
            if rng.random() < 0.12 or (fid == "0-example" and k == 2):
                ts = num_to_words(t)
                if rng.random() < 0.3:
                    ts = ts.title()
            if rng.random() < 0.04:
                hs = num_to_words(h)
            body.append(f"{i},{ts},{hs}")
        order = [str(r[0]) for r in sorted(rows, key=lambda r: (-r[1], r[2], -r[0]))]  # Hints tab: highest id first
        L.inputs[fid] = "\n".join(body) + "\n"
        L.expected[fid] = " ".join(order) + "\n"
        L.truth[fid] = order
    return L


def _grade_l1(truth: list[str], text: str) -> dict:
    lines = [ln for ln in _lines(text) if ln.strip()]
    if not lines:
        msg = "No solution given."
        return {"isCorrect": False, "fileMessage": msg, "cases": [_case("NOT_GIVEN", msg, 0, 1)]}
    got = " ".join(lines).split()
    if sorted(got) != sorted(truth):
        unknown = [x for x in got if x not in set(truth)]
        msg = f"Expected {len(truth)} station ids, got {len(got)}." if len(got) != len(truth) else \
            "Station ids do not match the input."
        if unknown:
            msg += f" Unknown station id {unknown[0][:20]}."
        state = "PARSING_ERROR" if unknown and not unknown[0].isdigit() else "WRONG_SOLUTION"
        return {"isCorrect": False, "fileMessage": msg, "cases": [_case(state, msg, 0, 1, errorLineNumber=0)]}
    ok_pos = sum(1 for a, b in zip(got, truth) if a == b)
    if ok_pos == len(truth):
        msg = "Correct ordering."
        return {"isCorrect": True, "fileMessage": msg, "cases": [_case("CORRECT", msg, 0, 1)]}
    msg = f"Ordering does not match ({ok_pos}/{len(truth)} positions correct)."
    return {"isCorrect": False, "fileMessage": msg, "cases": [_case("WRONG_SOLUTION", msg, 0, 1)]}


# ---------------------------------------------------------------- L2
L2_HEADER = "id,temp_c,humidity,wind_kmh,score"
L2_SIZES = {"0-example": 30, "1-a": 400, "2-b": 5000}


def _gen_l2(seed: int) -> Level:
    L = Level(2)
    for fid in INPUT_FILES[2]:
        rng = _rng(seed, 2, fid)
        rows = []
        for i in rng.sample(range(10000, 99999), L2_SIZES[fid]):
            c = round(rng.uniform(5, 30), 1)
            h = round(rng.uniform(20, 95), 1)
            w = round(rng.uniform(0, 40), 1)
            score = round(40 + 2.0 * c - 0.3 * h + 0.5 * w + rng.gauss(0, 1.0), 2)
            rows.append({"id": f"R{i}", "c": c, "fahr": rng.random() < 0.08, "h": h, "w": w,
                         "score": score, "test": rng.random() < 0.25})
        if fid == "0-example":  # the example must show the trap in both train and test rows
            rows[3].update(fahr=True, test=False)
            rows[7].update(fahr=True, test=True)
        for r in rows:
            r["t"] = round(r["c"] * 9 / 5 + 32, 1) if r["fahr"] else r["c"]
        body = [L2_HEADER] + [f"{r['id']},{r['t']},{r['h']},{r['w']},{'' if r['test'] else r['score']}" for r in rows]
        tests = [r for r in rows if r["test"]]
        L.inputs[fid] = "\n".join(body) + "\n"
        L.expected[fid] = "".join(f"{r['id']},{r['score']:.2f}\n" for r in tests)
        L.truth[fid] = {"score": {r["id"]: r["score"] for r in tests}, "max_rmse": RMSE_MAX[fid]}
    return L


def _parse_pairs(text: str) -> tuple[list[tuple[int, str, str]], tuple[int, str] | None]:
    """'id,value' lines -> [(line_idx0, id, value)], (line_idx0, error) or None. A header line is skipped."""
    out = []
    for k, ln in enumerate(_lines(text)):
        if not ln.strip():
            continue
        parts = [p.strip() for p in ln.split(",")]
        if k == 0 and parts[0].lower() == "id":
            continue
        if len(parts) != 2:
            return out, (k, f"Line {k + 1}: expected 'id,value', got {ln[:60]!r}.")
        out.append((k, parts[0], parts[1]))
    return out, None


def _coverage(pairs, ids: set) -> str | None:
    seen = [p[1] for p in pairs]
    if not seen:
        return "No solution given."
    if len(seen) != len(set(seen)):
        return "Duplicate ids in output."
    missing, extra = ids - set(seen), set(seen) - ids
    if extra:
        return f"{len(extra)} unknown ids (e.g. {sorted(extra)[0][:20]})."
    if missing:
        return f"Missing predictions for {len(missing)} rows (e.g. {sorted(missing)[0]})."
    return None


def _fail(state: str, msg: str, line: int = 0) -> dict:
    return {"isCorrect": False, "fileMessage": msg,
            "cases": [_case(state, msg, line, line + 1, errorLineNumber=line)]}


def _grade_l2(truth: dict, text: str) -> dict:
    pairs, perr = _parse_pairs(text)
    if perr:
        return _fail("PARSING_ERROR", perr[1], perr[0])
    cov = _coverage(pairs, set(truth["score"]))
    if cov:
        return _fail("NOT_GIVEN" if cov.startswith(("No ", "Missing")) else "WRONG_SOLUTION", cov)
    sq = []
    for k, i, v in pairs:
        try:
            x = float(v)
        except ValueError:
            x = float("nan")
        if not math.isfinite(x):
            return _fail("PARSING_ERROR", f"Line {k + 1}: not a finite number: {v[:30]!r}.", k)
        sq.append((k, (x - truth["score"][i]) ** 2))
    thr = truth["max_rmse"]
    cases = []
    for s in range(0, len(sq), 100):
        chunk = sq[s:s + 100]
        r = math.sqrt(sum(e for _, e in chunk) / len(chunk))
        cases.append(_case("CORRECT" if r < thr else "WRONG_SOLUTION", f"RMSE {r:.4f} (must be < {thr:g})",
                           chunk[0][0], chunk[-1][0] + 1, optimizationScore=round(r, 6)))
    rmse = math.sqrt(sum(e for _, e in sq) / len(sq))
    ok = rmse < thr
    return {"isCorrect": ok, "fileMessage": f"RMSE {rmse:.4f} ({'below' if ok else 'not below'} {thr:g}).",
            "cases": cases}


# ---------------------------------------------------------------- L3
L3_HEADER = "id,temp_mean,humidity_mean,altitude_m,wind_mean,pressure_hpa,label"
L3_SIZES = {"0-example": 80, "1-a": 600, "2-b": 6000}
_CENTROIDS = {  # temp, humidity, (alt mean, alt sd), wind
    "coastal": (16.0, 80.0, (60, 40), 22.0),
    "desert": (31.0, 18.0, (600, 300), 14.0),
    "alpine": (2.0, 55.0, (2500, 450), 28.0),
    "forest": (12.0, 70.0, (1100, 420), 8.0),
}


@lru_cache(maxsize=8)
def _l3_data(seed: int) -> dict:
    out = {}
    used: set[int] = set()  # station ids unique across all L3 files
    for fid in INPUT_FILES[3]:
        rng = _rng(seed, 3, fid)
        noise_p = 0.0 if fid == "0-example" else 0.03
        rows = []
        while len(rows) < L3_SIZES[fid]:
            i = rng.randint(10000, 99999)
            if i in used:
                continue
            used.add(i)
            cls = rng.choice(CLASSES)
            t, h, (am, asd), w = _CENTROIDS[cls]
            alt = max(0.0, rng.gauss(am, asd))
            r = {"id": f"S{i}", "t": round(rng.gauss(t, 3.5), 2), "h": round(min(100, max(1, rng.gauss(h, 8))), 2),
                 "alt": round(alt), "w": round(max(0.0, rng.gauss(w, 4)), 2),
                 "p": round(1013.25 * math.exp(-alt / 8400) + rng.gauss(0, 4), 1)}
            label = cls
            if r["alt"] > 2000:
                label = "alpine"  # network charter rule (only stated in the PDF narrative)
            elif rng.random() < noise_p:
                label = rng.choice([c for c in CLASSES if c != cls])
            r["label"] = label
            r["unlabeled"] = rng.random() < 0.25
            rows.append(r)
        out[fid] = rows
    return out


def _l3_line(r: dict, show_label: bool) -> str:
    return f"{r['id']},{r['t']},{r['h']},{r['alt']},{r['w']},{r['p']},{r['label'] if show_label else ''}"


def _gen_l3(seed: int) -> Level:
    L = Level(3)
    for fid, rows in _l3_data(seed).items():
        tests = [r for r in rows if r["unlabeled"]]
        L.inputs[fid] = "\n".join([L3_HEADER] + [_l3_line(r, not r["unlabeled"]) for r in rows]) + "\n"
        L.expected[fid] = "".join(f"{r['id']},{r['label']}\n" for r in tests)
        L.truth[fid] = {"label": {r["id"]: r["label"] for r in tests}}
    return L


def _grade_l3(truth: dict, text: str) -> dict:
    pairs, perr = _parse_pairs(text)
    if perr:
        return _fail("PARSING_ERROR", perr[1], perr[0])
    cov = _coverage(pairs, set(truth["label"]))
    if cov:
        return _fail("NOT_GIVEN" if cov.startswith(("No ", "Missing")) else "WRONG_SOLUTION", cov)
    y = [truth["label"][i] for _, i, _ in pairs]
    p = [v for _, _, v in pairs]
    end = pairs[-1][0] + 1
    f1s, cases = [], []
    for c in sorted(set(y) | set(p)):
        tp = sum(1 for a, b in zip(y, p) if a == c and b == c)
        fp = sum(1 for a, b in zip(y, p) if a != c and b == c)
        fn = sum(1 for a, b in zip(y, p) if a == c and b != c)
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        f1s.append(f1)
        name = c if c in CLASSES else f"{c[:20]!r} (unknown label)"
        cases.append(_case("CORRECT" if f1 > F1_MIN else "WRONG_SOLUTION",
                           f"Class {name}: precision {prec:.3f}, recall {rec:.3f}, F1 {f1:.3f}", 0, end))
    macro = sum(f1s) / len(f1s)
    ok = macro > F1_MIN
    return {"isCorrect": ok, "fileMessage": f"Macro-F1 {macro:.4f} ({'above' if ok else 'not above'} {F1_MIN:g}).",
            "cases": cases}


# ---------------------------------------------------------------- L4
def _gen_l4(seed: int) -> Level:
    L = Level(4)
    data = _l3_data(seed)
    for fid, src in L4_SOURCE.items():
        rows = data[src]
        plain = "\n".join([L3_HEADER] + [_l3_line(r, r["unlabeled"]) for r in rows])
        want = sorted((r["id"], r["label"]) for r in rows if not r["unlabeled"])
        L.inputs[fid] = plain[::-1] + "\n"
        L.expected[fid] = "".join(f"{i},{lab}\n" for i, lab in want)
        L.truth[fid] = [f"{i},{lab}" for i, lab in want]
    return L


def _grade_l4(truth: list[str], text: str) -> dict:
    got = [ln.replace(" ", "") for ln in _lines(text) if ln.strip()]
    if got and got[0].lower().startswith("id,"):
        got = got[1:]
    if not got:
        return _fail("NOT_GIVEN", "No solution given.")
    cases = []
    for s in range(0, len(truth), 50):
        exp = truth[s:s + 50]
        bad = [k for k in range(len(exp)) if s + k >= len(got) or got[s + k] != exp[k]]
        if bad:
            cases.append(_case("WRONG_SOLUTION", f"{len(bad)} wrong lines (first at line {s + bad[0] + 1})",
                               s, s + len(exp), errorLineNumber=s + bad[0]))
        else:
            cases.append(_case("CORRECT", f"All {len(exp)} lines correct", s, s + len(exp)))
    ok = got == truth
    n_ok = sum(1 for a, b in zip(got, truth) if a == b)
    msg = "All lines correct." if ok else f"{n_ok}/{len(truth)} lines correct ({100 * n_ok / len(truth):.1f}%)."
    if len(got) != len(truth):
        msg += f" Expected {len(truth)} lines, got {len(got)}."
    return {"isCorrect": ok, "fileMessage": msg, "cases": cases}


# ---------------------------------------------------------------- hunt (v3 level 3): interactive
# A grid plateau, x = column (0 = west), y = row (0 = north). '#' rock, '.' open, 'S' start, 'T' logger (only
# in the example). Actions N/S/E/W walk one cell (into rock or off the map: blocked, still counts) and
# "probe" reads |dx|+|dy| to the logger (rocks don't block the signal). Probing the logger's own cell finds
# it (the level passes). Each episode has its own logger cell; the map and start stay the same.
HUNT_SIZE = (12, 8)
HUNT_MAX_ACTIONS = 30
HUNT_COOLDOWN_MS = 300
MOVES = {"N": (0, -1), "S": (0, 1), "E": (1, 0), "W": (-1, 0)}


@dataclass(frozen=True)
class HuntWorld:
    width: int
    height: int
    rocks: frozenset
    start: tuple
    max_actions: int

    def is_open(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height and (x, y) not in self.rocks

    def cells(self) -> list[tuple[int, int]]:
        return [(x, y) for y in range(self.height) for x in range(self.width) if (x, y) not in self.rocks]

    def rows(self, treasure=None) -> list[str]:
        def ch(x, y):
            if (x, y) in self.rocks:
                return "#"
            return "S" if (x, y) == self.start else "T" if (x, y) == treasure else "."
        return ["".join(ch(x, y) for x in range(self.width)) for y in range(self.height)]

    def text(self, treasure=None, transcript=None) -> str:
        out = ["# Weather Watch, level 3: the lost logger", f"width {self.width}", f"height {self.height}",
               f"start {self.start[0]} {self.start[1]}", f"max_actions {self.max_actions}",
               f"cooldown_ms {HUNT_COOLDOWN_MS}", "map", *self.rows(treasure)]
        if transcript:
            out += ["transcript", *transcript]
        return "\n".join(out) + "\n"


def hunt_step(w: HuntWorld, pos: tuple, move: str) -> tuple[tuple, bool]:
    """(new position, moved?) for N/S/E/W."""
    dx, dy = MOVES[move]
    nxt = (pos[0] + dx, pos[1] + dy)
    return (nxt, True) if w.is_open(*nxt) else (pos, False)


def dist(a: tuple, b: tuple) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _hunt_map(rng: random.Random, width: int, height: int, rocks: int, max_actions: int) -> HuntWorld:
    cells = [(x, y) for y in range(height) for x in range(width)]
    while True:
        rk = frozenset(rng.sample(cells, rocks))
        free = [c for c in cells if c not in rk]
        start = rng.choice(free)
        seen, todo = {start}, [start]
        while todo:  # every open cell must be reachable
            x, y = todo.pop()
            for dx, dy in MOVES.values():
                c = (x + dx, y + dy)
                if c in free and c not in seen:
                    seen.add(c)
                    todo.append(c)
        if len(seen) == len(free):
            return HuntWorld(width, height, rk, start, max_actions)


@lru_cache(maxsize=8)
def hunt_world(seed: int) -> HuntWorld:
    """The level's world (file 1-world): fixed map and start; the logger cell changes per episode."""
    return _hunt_map(_rng(seed, 3, "hunt-world"), *HUNT_SIZE, rocks=11, max_actions=HUNT_MAX_ACTIONS)


def hunt_treasure(seed: int, episode: int) -> tuple[int, int]:
    w = hunt_world(seed)
    return _rng(seed, 3, f"hunt-episode-{episode}").choice([c for c in w.cells() if c != w.start])


def hunt_path(w: HuntWorld, a: tuple, b: tuple) -> list[str]:
    """Shortest move list from a to b around rocks (BFS)."""
    prev, todo = {a: None}, [a]
    for cur in todo:
        if cur == b:
            break
        for m, (dx, dy) in MOVES.items():
            c = (cur[0] + dx, cur[1] + dy)
            if w.is_open(*c) and c not in prev:
                prev[c] = (cur, m)
                todo.append(c)
    moves, cur = [], b
    while prev.get(cur):
        cur, m = prev[cur]
        moves.append(m)
    return moves[::-1]


def hunt_candidates(w: HuntWorld, probes) -> list[tuple[int, int]]:
    """Open cells that fit every probe reading [(x, y, distance), ...]."""
    return [c for c in w.cells() if all(dist(c, (px, py)) == d for px, py, d in probes)]


def _gen_hunt(seed: int) -> Level:
    L = Level("hunt")
    ex = _hunt_map(_rng(seed, 3, "hunt-example"), 6, 4, rocks=3, max_actions=14)
    t = _rng(seed, 3, "hunt-example-t").choice([c for c in ex.cells() if c != ex.start])
    # a sample episode: probe at the start, then walk to the logger, probing every third step
    pos, log = ex.start, [f"probe -> distance {dist(ex.start, t)}"]
    for i, m in enumerate(hunt_path(ex, ex.start, t), 1):
        pos, _ = hunt_step(ex, pos, m)
        log.append(f"{m} -> moved to {pos[0]} {pos[1]}")
        if i % 3 == 0 and pos != t:
            log.append(f"probe -> distance {dist(pos, t)}")
    log.append("probe -> distance 0 FOUND")
    L.inputs["0-example"] = ex.text(t, log)
    L.expected["0-example"] = f"{t[0]} {t[1]}\n"
    L.truth["0-example"] = {"world": ex, "treasure": t, "probes": None}
    w = hunt_world(seed)
    L.inputs["1-world"] = w.text()
    L.truth["1-world"] = None  # the logger cell depends on the episode: graded by the server (grade_hunt)
    return L


def grade_hunt(w: HuntWorld, treasure: tuple, probes, text: str) -> dict:
    """Answer file "x y". With probes (a live episode), the answer only counts once those probes prove it:
    exactly one open cell fits every reading. probes=None (the example) skips that check."""
    import re
    nums = re.findall(r"-?\d+", next((ln for ln in _lines(text) if ln.strip()), ""))
    if len(nums) != 2:
        return {"isCorrect": False, "fileMessage": "Expected one line: x y.",
                "cases": [_case("PARSING_ERROR", "Expected one line: x y.", 0, 1, errorLineNumber=0)]}
    ans = (int(nums[0]), int(nums[1]))
    if probes is not None:
        fit = hunt_candidates(w, probes)
        if len(fit) != 1:
            msg = (f"Not proven: {len(fit)} open cells still fit the probe readings of this episode."
                   if fit else "No open cell fits the probe readings of this episode.")
            return {"isCorrect": False, "fileMessage": msg, "cases": [_case("WRONG_SOLUTION", msg, 0, 1)]}
    if ans != tuple(treasure):
        msg = f"Nothing at ({ans[0]}, {ans[1]})."
        return {"isCorrect": False, "fileMessage": msg, "cases": [_case("WRONG_SOLUTION", msg, 0, 1)]}
    msg = f"Logger recovered at ({ans[0]}, {ans[1]})."
    return {"isCorrect": True, "fileMessage": msg, "cases": [_case("CORRECT", msg, 0, 1)]}


def _grade_hunt(truth: dict | None, text: str) -> dict:
    if truth is None:
        raise ValueError("the hunt world file is graded per episode (server)")
    return grade_hunt(truth["world"], truth["treasure"], truth["probes"], text)


# ---------------------------------------------------------------- texts only the game UI shows (per content id)
# HINTS: the level panel's "Hints" tab, fetched from GET /api/contestant/level/{n}/hint when the tab is clicked.
# Not in the PDF. L1's is level-critical (it decides the answer on every scored file).
# RULES: the "Rules" modal. TIPS: the title attribute (tooltip) of the level title.
HINTS = {
    1: "Ties: when two stations have the same temperature and the same humidity, the station with the HIGHER id goes "
       "first.",
    2: "The comfort score is a linear function of temperature (°C), humidity and wind: fit it on the rows that have "
       "a score.",
    3: "pressure_hpa follows altitude_m (barometric formula); it adds no information of its own.",
    4: "Reverse the whole file character by character first; it then reads as a normal CSV with a header.",
    "hunt": "The logger is never on the start cell, and every trip uses the same map.",
}
RULES = {
    1: "Scored files: 1-a, 2-b and 3-c (0-example is not scored). Output: all station ids on one line, separated by "
       "single spaces.",
    2: "Per-file thresholds: 1-a passes with RMSE < 3.0, 2-b with RMSE < 2.0. Each case covers 100 lines and reports "
       "its own RMSE as optimizationScore.",
    3: "Each scored file passes with macro-F1 > 0.9 over the four groups. Output lines are id,label in input order.",
    4: "Only a 100% correct file passes. Each case covers 50 lines of the sorted output.",
    "hunt": "30 actions per trip, at least 0.3 s apart. An answer file counts only if this trip's probes prove it.",
}
TIPS = {
    1: "Temperatures are whole degrees Celsius; some loggers write them out in words.",
    2: "Rows to predict have an empty score field; keep their input order.",
    3: "Station ids are unique across all files of this level.",
    4: "The archive holds the same stations as level 3's file 2-b.",
    "hunt": "x grows to the east, y grows to the south; (0, 0) is the north-west corner.",
}


# ---------------------------------------------------------------- public API
_GEN = {1: _gen_l1, 2: _gen_l2, 3: _gen_l3, 4: _gen_l4, "hunt": _gen_hunt}
_GRADE = {1: _grade_l1, 2: _grade_l2, 3: _grade_l3, 4: _grade_l4, "hunt": _grade_hunt}
SETS = {"v1": {1: 1, 2: 2, 3: 3, 4: 4}, "v3": {1: 1, 2: 2, 3: "hunt", 4: 3}}  # level number -> content id
SOLVERS = {1: "l1.py", 2: "l2.py", 3: "l3.py", 4: "l4.py", "hunt": "hunt.py"}  # in mock/solutions/


@lru_cache(maxsize=16)
def level(seed: int, n: int) -> Level:
    if n not in _GEN:
        raise KeyError(f"no level {n}")
    return _GEN[n](seed)


def grade(seed: int, n: int, fid: str, text: str) -> dict:
    """Evaluate a submitted output: {isCorrect, fileMessage, cases:[...]}."""
    return _GRADE[n](level(seed, n).truth[fid], text)


def levels_info() -> dict:
    return game("v1").levels_info()


def set_name(variant: str | None) -> str:
    """Level set of a variant: v3 has its own, v1 and v2 share the v1 set."""
    return "v3" if variant == "v3" else "v1"


class Game:
    """The levels one variant plays: level number n -> content id (cid)."""

    def __init__(self, variant: str | None):
        self.name = set_name(variant)
        self.content = SETS[self.name]
        self.count = len(self.content)

    def cid(self, n: int):
        return self.content[n]

    def input_files(self, n: int) -> list[str]:
        return INPUT_FILES[self.cid(n)]

    def scored(self, n: int) -> list[str]:
        return scored(self.cid(n))

    def meta(self, n: int) -> dict:
        return META[self.cid(n)]

    def title(self, n: int) -> str:
        return TITLES[self.cid(n)]

    def hint(self, n: int) -> str:
        return HINTS[self.cid(n)]

    def rules(self, n: int) -> str:
        return RULES[self.cid(n)]

    def tip(self, n: int) -> str:
        return TIPS[self.cid(n)]

    def interactive(self, n: int) -> bool:
        return self.cid(n) == "hunt"

    def solver(self, n: int) -> str:
        return SOLVERS[self.cid(n)]

    def level(self, seed: int, n: int) -> Level:
        return level(seed, self.cid(n))

    def grade(self, seed: int, n: int, fid: str, text: str) -> dict:
        return grade(seed, self.cid(n), fid, text)

    def levels_info(self) -> dict:
        def one(n):
            files = self.input_files(n)
            unscored = [f for f in files if f in UNSCORED]
            return {**self.meta(n), "inputFiles": list(files), **({"unscoredFiles": unscored} if unscored else {})}
        return {"count": self.count, "levels": [one(n) for n in range(1, self.count + 1)]}


@lru_cache(maxsize=4)
def game(variant: str | None) -> Game:
    return Game(variant)


def find_input(seed: int, text: str) -> tuple[int, str] | None:
    """(level, fid) of a generated input with exactly this content, if any."""
    norm = text.lstrip("﻿").replace("\r\n", "\n").rstrip("\n")
    for n in _GEN:  # content ids
        for fid, t in level(seed, n).inputs.items():
            if t.rstrip("\n") == norm:
                return n, fid
    return None
