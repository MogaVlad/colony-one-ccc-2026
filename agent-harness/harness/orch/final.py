"""The scored FINAL level: portfolio mode. Getting there is the easy part; there the score ranks (level > score >
time) and nobody has the clear winner, so the whole team optimises independently and the orchestrator coordinates.

final mode = the game's last level (levelsInfo.count, or level.json `final_level: true` set by hand) AND scored
(game-info optimization / mode OPTIMIZE); contest.toml [final].

  pool    levels/lN/pool/<agent>/<upload name>: any agent (or its background solver) drops a complete output for one
          input (write .<name>.tmp, then mv). scan() validates new / changed files with tests/check.py →
          pool/index.json + pool/scores.jsonl. `pack N best` takes the best valid pool file per input next to the fresh
          gates; autopilot's upload queue sends it when it strictly beats the best accepted upload. Every OPTIMIZE
          level has a pool; on the final level it is the main channel. A valid file without SCORE= (ML level, hidden
          labels: check.py validates only) is "valid, unscored": autopilot probes it on the platform (probe_pick).
  board   levels/lN/board.md (+ board.json): per file the accepted / best local / limit / gap, the leaderboard, per
          agent its contribution (files it holds) and trajectory, the stall and herding lines. Autopilot refreshes it
          every [final] board_every_s on the final level; `./ccc board N` on demand.
  bounds  levels/lN/bound/bounds.csv (file_id,case,bound,method,proven; case "total" = the file's total), written by
          the LIMIT agent (prompts/roles/bound.md).
  news    `./ccc news N "text"`: levels/lN/news.md + a message to the herdr workers (headless explorers read the file).

    ./ccc pool N [--scan]        the pool (scan: validate new files now)
    ./ccc board N [--json]       write + print the board
    ./ccc news N "text"          share a finding with the whole team
"""
from __future__ import annotations

import csv
import fcntl
import hashlib
import json
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .. import events
from .common import (author_of, cfg, epoch_since_seq, level_dir, level_mode, load_level, now_iso, read_json, rel,
                     write_atomic, write_json)

DEFAULTS = {"enabled": True, "explorers": 4, "bound_agent": True, "bound_effort": "high", "board_every_s": 60,
            "cores_per_run": 4, "max_relaunches": 12}
UNSCORED = "valid, unscored: the platform scores it"
POOL_SETTLE_S = 1.0     # a pool file younger than this may still be written by a careless agent: next scan
HISTORY_MAX = 2000      # board-history.jsonl lines kept (one per change)
LIMIT_PREFIX = "LIMIT:"


def conf() -> dict:
    return {**DEFAULTS, **(cfg().get("final") or {})}


_FM: dict[int, tuple[float, bool]] = {}
FM_TTL_S = 15.0  # verify._env asks for every solver / check.py run; the level count reads game-info and the events


def final_mode(n) -> bool:
    """The level is the game's last one and scored: the portfolio mode applies (cached FM_TTL_S per process)."""
    hit = _FM.get(n) if isinstance(n, int) else None
    if hit and time.time() - hit[0] < FM_TTL_S:
        return hit[1]
    val = _final_mode(n)
    if isinstance(n, int):
        _FM[n] = (time.time(), val)
    return val


def _final_mode(n) -> bool:
    c = conf()
    if not c.get("enabled", True) or not isinstance(n, int):
        return False
    try:
        lv = load_level(n)
    except Exception:  # noqa: BLE001
        return False
    if not (bool(lv.get("optimization")) or level_mode(lv) == "OPTIMIZE"):
        return False
    if lv.get("final_level") is True:
        return True
    if lv.get("final_level") is False:
        return False
    from . import burst
    count = burst.level_count()
    return count is not None and n >= count


def cores_per_run() -> int:
    try:
        return max(1, int(conf().get("cores_per_run") or 4))
    except (TypeError, ValueError):
        return 4


def lower_is_better(lv: dict) -> bool:
    return str(lv.get("score_dir") or "max") == "min"


def better(a: float, b: float, lower: bool) -> bool:
    return a < b if lower else a > b


def scored_inputs(n: int, lv: dict) -> dict[str, str]:
    """{upload name: input path} of the files that are uploaded (pack's rule: no unscored ids)."""
    from . import verify as V
    _, ins = V.level_files(n, lv)
    unscored = set(lv.get("unscored_files") or [])
    return {V.upload_name(lv, i): i for i in ins if V.file_id(lv, i) not in unscored
            and ((lv.get("upload") or {}).get(i) or {}).get("scored", True) is not False}


# ---------------------------------------------------------------- pool

def pool_dir(n: int) -> Path:
    return level_dir(n) / "pool"


@contextmanager
def _pool_lock(n: int):
    d = pool_dir(n)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _sha1(p: Path) -> str:
    return hashlib.sha1(p.read_bytes()).hexdigest()[:10]


def packed_text(raw: bytes, lv: dict) -> str:
    """The text `pack` uploads for these bytes (CRLF → LF, then the level's line ending)."""
    data = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    le = lv.get("line_ending") or "\n"
    return data.replace("\n", le) if le != "\n" else data


def packed_sha1(text: str) -> str:
    """The sha1 pack's MANIFEST records for an upload (the WRONG filter matches on it)."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def pool_fresh(n: int, source: str, name: str, text: str) -> bool:
    """The pool file `pack` is about to copy still holds the bytes check.py validated."""
    r = (read_json(pool_dir(n) / "index.json", {}) or {}).get(f"{source_cand(source)}/{name}") or {}
    return bool(r.get("valid")) and r.get("sha1") == packed_sha1(text)


def _pool_files(n: int):
    P = pool_dir(n)
    if not P.is_dir():
        return
    for d in sorted(p for p in P.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))):
        for f in sorted(d.iterdir()):
            if f.is_file() and not f.name.startswith(".") and not f.name.endswith((".tmp", ".json", ".md", ".log")):
                yield d.name, f


def scan(n: int, lv: dict | None = None) -> list[dict]:
    """Validate every new or changed pool file with tests/check.py (nothing without check.py yet: those files wait).
    Returns the records validated in this call. Deleted files leave the index."""
    from . import verify as V
    if not pool_dir(n).is_dir():
        return []
    lv = lv or load_level(n)
    chk = level_dir(n) / "tests" / "check.py"
    if not chk.exists():
        return []
    chk_m = chk.stat().st_mtime
    names = scored_inputs(n, lv)
    new: list[dict] = []
    with _pool_lock(n):
        idx_p = pool_dir(n) / "index.json"
        idx = read_json(idx_p, {}) or {}
        seen = set()
        for agent, f in _pool_files(n):
            key = f"{agent}/{f.name}"
            seen.add(key)
            try:
                st = f.stat()
            except OSError:
                continue
            if time.time() - st.st_mtime < POOL_SETTLE_S:
                continue
            prev = idx.get(key) or {}
            if prev.get("mtime") == st.st_mtime and prev.get("size") == st.st_size and prev.get("check_mtime") == chk_m:
                continue
            raw = _sha1(f)
            if prev.get("raw_sha1") == raw and prev.get("check_mtime") == chk_m:
                prev.update(mtime=st.st_mtime, size=st.st_size)
                continue
            rec = {"agent": agent, "name": f.name, "path": rel(f), "mtime": st.st_mtime, "size": st.st_size,
                   "raw_sha1": raw, "sha1": packed_sha1(packed_text(f.read_bytes(), lv)), "check_mtime": chk_m,
                   "at": now_iso()}
            if f.name not in names:
                rec.update(valid=False, score=None, why=f"not an upload name of level {n} (one of: "
                                                        f"{', '.join(sorted(names))})")
            elif st.st_size == 0:
                rec.update(valid=False, score=None, why="empty file")
            else:
                inp = names[f.name]
                valid, why, score = V.run_check(n, level_dir(n) / inp, f)
                try:
                    if _sha1(f) != raw:  # replaced while check.py ran: the next scan judges the new bytes
                        continue
                except OSError:
                    continue
                # ML-scored level: check.py validates the format only (hidden labels): valid, unscored
                rec.update(valid=bool(valid), score=score, file_id=V.file_id(lv, inp), input=inp,
                           why=why if not valid else (UNSCORED if score is None else "ok"))
            idx[key] = rec
            new.append(rec)
            with open(pool_dir(n) / "scores.jsonl", "a", encoding="utf-8") as h:
                h.write(json.dumps({"ts": rec["at"], **{k: rec.get(k) for k in ("agent", "name", "file_id", "score",
                                                                                  "valid", "why", "sha1")}}) + "\n")
        for key in [k for k in idx if k not in seen]:
            idx.pop(key, None)
        write_json(idx_p, idx)
    return new


def pool_entries(n: int, scored: bool = True) -> list[dict]:
    """Valid pool records whose file still holds the validated bytes (size + mtime unchanged); scored=False: the
    valid records WITHOUT a SCORE= (ML-scored level: only the platform scores them; probe uploads)."""
    out = []
    for key, r in (read_json(pool_dir(n) / "index.json", {}) or {}).items():
        if not r.get("valid") or isinstance(r.get("score"), (int, float)) != scored:
            continue
        p = pool_dir(n) / key
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime == r.get("mtime") and st.st_size == r.get("size"):
            out.append({**r, "abs": p})
    return out


def pool_best(n: int, lv: dict, exclude: set | None = None) -> dict[str, dict]:
    """{upload name: the best valid pool record} (score_dir); `exclude` = (file_id, sha1) pairs the platform judged
    WRONG (check.py was more lenient than the judge): the next-best pool file gets its turn."""
    lower, best = lower_is_better(lv), {}
    for r in pool_entries(n):
        if exclude and (str(r.get("file_id")), str(r.get("sha1"))) in exclude:
            continue
        cur = best.get(r["name"])
        if cur is None or better(float(r["score"]), float(cur["score"]), lower):
            best[r["name"]] = r
    return best


def source_path(n: int, source: str, name: str) -> Path:
    """Where `pack` copies an upload from: out/<cand>/<name>, or pool/<agent>/<name> for a "pool:<agent>" source."""
    from . import verify as V
    if source.startswith("pool:"):
        return pool_dir(n) / source[len("pool:"):] / name
    return V.out_dir(n, source) / name


def source_cand(source: str) -> str:
    """"pool:x3" → "x3" (the agent whose cand dir holds the code), else the source itself."""
    return source[len("pool:"):] if source.startswith("pool:") else source


def pool_news(n: int, recs: list[dict], accepted: dict[str, float], lv: dict) -> list[dict]:
    """The new valid records worth an upload: no accepted upload of that file yet, or strictly better than it."""
    lower = lower_is_better(lv)
    return [r for r in recs if r.get("valid") and isinstance(r.get("score"), (int, float))
            and (str(r.get("file_id")) not in accepted or better(float(r["score"]), accepted[str(r["file_id"])], lower))]


# ---------------------------------------------------------------- probe uploads (ML-scored OPTIMIZE: the website judges)
# check.py cannot print SCORE= when the labels are hidden; the holdout (eval.py) only estimates. A probe = one upload of
# never-uploaded bytes for a file without a local score; the platform keeps each file's best, so a worse one costs only
# rate-limit budget. Autopilot's upload queue adds at most one probe per file every [policy] probe_every_s.

_SHA: dict[tuple, str] = {}  # (path, mtime, size, line ending) → packed sha1 (pool_tick asks every few seconds)


def _packed_sha1_of(p: Path, lv: dict) -> str | None:
    try:
        st = p.stat()
        key = (str(p), st.st_mtime, st.st_size, lv.get("line_ending") or "\n")
        if key not in _SHA:
            if len(_SHA) > 4096:
                _SHA.clear()
            _SHA[key] = packed_sha1(packed_text(p.read_bytes(), lv))
        return _SHA[key]
    except OSError:
        return None


def uploads(n: int) -> tuple[set[tuple[str, str]], dict[str, float]]:
    """Level N's uploads in this contest: {(file_id, packed sha1)} of every file sent (any verdict: correct, WRONG or
    a bridge error; submit.sent / submit.result joined with the pack that produced it, submit/history) and
    {file_id: epoch of its last upload}."""
    from .common import parse_ts
    from .probes import _packs, pack_file
    packs, sent, last = _packs(n), set(), {}
    for ev in events.read(after=epoch_since_seq(), types=["submit.sent", "submit.result"]):
        if str(ev.get("level")) != str(n):
            continue
        f = pack_file(packs, ev)
        if f:
            sent.add((str(f.get("file_id")), str(f.get("sha1"))))
        fid, t = str((f or {}).get("file_id") or ev.get("file_id") or ""), parse_ts(ev.get("ts"))
        if fid and t:
            last[fid] = max(last.get(fid, 0.0), t.timestamp())
    return sent, last


def metric_lower(lv: dict) -> bool:
    """Direction of the local estimate (gate per-file metric from eval.py); score_dir when the metric has none."""
    from . import verify as V
    d = V.metric_direction(lv)
    return d == "min" if d else lower_is_better(lv)


def probe_candidates(n: int, lv: dict | None = None, sent: set | None = None) -> dict[str, list[dict]]:
    """{file_id: [probe candidates, best first]} for the files without a check.py SCORE= anywhere (no scored pool file,
    no gate per-file score): valid unscored pool files and gate-passing candidates' outputs (fresh gates) whose packed
    bytes were never uploaded for that file. Best local estimate first (gate per-file metric), then the newest.
    Each: {file_id, name, source (cand | pool:<agent>), sha1, est, mtime}."""
    from . import pack as P
    from . import verify as V
    lv = lv or load_level(n)
    fids = {name: V.file_id(lv, i) for name, i in scored_inputs(n, lv).items()}
    if sent is None:
        sent = uploads(n)[0]
    scored = {r["name"] for r in pool_entries(n)}
    gates = [(c, g) for c in V.list_cands(n) if (g := P._fresh_gate(n, c))]
    for _, g in gates:
        scored |= {nm for nm, pf in (g.get("per_file") or {}).items() if isinstance(pf.get("score"), (int, float))}
    found: dict[str, dict[str, dict]] = {}  # file_id → sha1 → candidate (same bytes from two sources: one probe)

    def offer(name: str, source: str, sha1: str | None, est, mtime: float) -> None:
        fid = fids.get(name)
        if not fid or name in scored or not sha1 or (fid, sha1) in sent:
            return
        est = float(est) if isinstance(est, (int, float)) and est == est else None
        cur = found.setdefault(fid, {}).get(sha1)
        if cur is None or (cur["est"] is None and est is not None):
            found[fid][sha1] = {"file_id": fid, "name": name, "source": source, "sha1": sha1, "est": est,
                                "mtime": float(mtime or 0)}
    for c, g in gates:
        if not g.get("pass"):
            continue
        for name, pf in (g.get("per_file") or {}).items():
            p = V.out_dir(n, c) / name
            if name not in fids or pf.get("valid") is not True or not p.exists():  # check.py validated it
                continue
            if pf.get("sha1") and _sha1(p) != pf["sha1"]:  # rewritten since the gate judged it (a run in progress)
                continue
            offer(name, c, _packed_sha1_of(p, lv), pf.get("metric"), p.stat().st_mtime)
    for r in pool_entries(n, scored=False):
        offer(r["name"], f"pool:{r['agent']}", r.get("sha1"), None, r.get("mtime"))
    lower = metric_lower(lv)
    return {fid: sorted(by.values(), key=lambda c: (c["est"] is None, (c["est"] if lower else -c["est"])
                                                    if c["est"] is not None else 0, -c["mtime"]))
            for fid, by in found.items()}


def probe_pick(n: int, lv: dict, every_s: float, exclude: set | None = None,
               recent: dict[str, float] | None = None) -> dict[str, dict]:
    """{file_id: the probe to upload now}: per file its first probe candidate, when the file's last upload (any:
    events, or `recent` = autopilot's own send times) is at least every_s ago; never a file in `exclude` (its strict
    improvement is in the batch already). every_s <= 0: probes off."""
    if every_s <= 0:
        return {}
    sent, last = uploads(n)
    now = time.time()
    out = {}
    for fid, cs in probe_candidates(n, lv, sent).items():
        t = max(last.get(fid, 0.0), (recent or {}).get(fid, 0.0))
        if cs and fid not in (exclude or set()) and now - t >= every_s:
            out[fid] = cs[0]
    return out


def source_agent(src: str) -> str:
    """The agent behind a pack source: "pool:x3" / "pool:x3.held" → x3, "w3-model.lgbm" → w3-model."""
    a = source_cand(str(src or ""))
    return author_of(a[:-len(".held")] if a.endswith(".held") else a)


def cmd_pool(n: int, do_scan: bool) -> int:
    lv = load_level(n)
    if do_scan:
        recs = scan(n, lv)
        print(f"scanned: {len(recs)} new/changed file(s) validated")
    idx = read_json(pool_dir(n) / "index.json", {}) or {}
    if not idx:
        print(f"L{n} pool: empty ({rel(pool_dir(n))}/<agent>/<upload name>; tests/check.py validates each file)")
        return 0
    best = {r["name"]: r for r in pool_best(n, lv).values()}
    print(f"L{n} pool ({rel(pool_dir(n))}), score {'lower' if lower_is_better(lv) else 'higher'} is better:")
    for key, r in sorted(idx.items()):
        mark = " ← best" if best.get(r.get("name"), {}).get("path") == r.get("path") else ""
        sc = f"{r['score']:.6g}" if isinstance(r.get("score"), (int, float)) else "-"
        print(f"  {key:52s} {'valid' if r.get('valid') else 'INVALID':7s} {sc:>12s}  {str(r.get('why'))[:60]}{mark}")
    return 0


# ---------------------------------------------------------------- board

def _bounds(n: int) -> dict[str, dict]:
    """bound/bounds.csv total rows → {file_id: {bound, method, proven}}."""
    p = level_dir(n) / "bound" / "bounds.csv"
    out = {}
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                row = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
                if row.get("case", "total").lower() not in ("total", "", "*", "all"):
                    continue
                try:
                    out[row["file_id"]] = {"bound": float(row["bound"].replace(",", "")), "method": row.get("method", ""),
                                           "proven": row.get("proven", "").lower() in ("yes", "true", "1")}
                except (KeyError, ValueError):
                    continue
    except OSError:
        pass
    return out


def _slots(n: int) -> dict[str, tuple[str, str]]:
    """Explorer → (slot kind from its approach prefix: EXPLOIT / EXPLORE / LIMIT, else explorer; short approach)."""
    from . import burst
    out = {}
    for k, r in (burst.load(n).get("explorers") or {}).items():
        a = str(r.get("approach") or "")
        kind = next((p for p in ("EXPLOIT", "EXPLORE", "LIMIT") if a.upper().startswith(p)), "explorer")
        body = a.split(":", 1)[1] if kind != "explorer" and ":" in a else a
        out[f"x{k}"] = (kind + ("" if burst.running(r) else " (ended)"), burst.short(body.strip(), 40))
    return out


def _platform_best(n: int, lower: bool) -> dict[str, float]:
    """The platform's own best score per file id (submit.result `score`), its scale."""
    best: dict[str, float] = {}
    for ev in events.read(after=epoch_since_seq(), types=["submit.result"]):
        if str(ev.get("level")) != str(n) or ev.get("correct") is False or ev.get("error"):
            continue
        v, fid = ev.get("score"), str(ev.get("file_id") or "")
        if isinstance(v, (int, float)) and fid and (fid not in best or better(float(v), best[fid], lower)):
            best[fid] = float(v)
    return best


def _platform_by_agent(n: int, lower: bool) -> dict[str, dict[str, float]]:
    """{agent: {file_id: its best platform score}}: verdicts with a score joined with the pack that produced the upload
    (probes.pack_file: source_cand → its author; pool:<agent> / <agent>.held → the agent)."""
    from .probes import _packs, pack_file
    packs, out = _packs(n), {}
    for ev in events.read(after=epoch_since_seq(), types=["submit.result"]):
        if str(ev.get("level")) != str(n) or ev.get("correct") is False or ev.get("error"):
            continue
        v, f = ev.get("score"), pack_file(packs, ev)
        if not isinstance(v, (int, float)) or not f:
            continue
        m = out.setdefault(source_agent(f.get("source_cand")), {})
        fid = str(f.get("file_id") or ev.get("file_id") or "")
        if fid and (fid not in m or better(float(v), m[fid], lower)):
            m[fid] = float(v)
    return out


def _pct(a: float | None, b: float | None, lower: bool) -> float | None:
    """How much worse a is than b, in % of |b| (positive = a is worse)."""
    if a is None or b is None or not b:
        return None
    return round(((a - b) if lower else (b - a)) / abs(b) * 100, 2)


def board_data(n: int) -> dict:
    from . import pack as P
    from . import verify as V
    from .autopilot import accepted_scores
    lv = load_level(n)
    lower = lower_is_better(lv)
    names = scored_inputs(n, lv)
    fids = {name: V.file_id(lv, i) for name, i in names.items()}
    # every valid (agent, file) score: fresh gates of cand/* (valid per file) + valid pool files
    per_agent: dict[str, dict[str, tuple[float, str]]] = {}

    def offer(agent: str, fid: str, score: float, src: str) -> None:
        cur = per_agent.setdefault(agent, {}).get(fid)
        if cur is None or better(score, cur[0], lower):
            per_agent[agent][fid] = (score, src)
    for c in V.list_cands(n):
        g = P._fresh_gate(n, c)
        if not g:
            continue
        for name, pf in (g.get("per_file") or {}).items():
            if name in fids and pf.get("valid") is not False and isinstance(pf.get("score"), (int, float)):
                offer(author_of(c), fids[name], float(pf["score"]), c)
    for r in pool_entries(n):
        if r["name"] in fids:  # pool/<agent>.held/ (autopilot's copy of a queued improvement) counts for <agent>
            agent = r["agent"][:-len(".held")] if r["agent"].endswith(".held") else r["agent"]  # x3.held → x3
            offer(author_of(agent), fids[r["name"]], float(r["score"]), f"pool:{r['agent']}")
    accepted = accepted_scores(n, lower)
    platform = _platform_best(n, lower)
    plat_agents = _platform_by_agent(n, lower)
    bounds = _bounds(n)
    files = []
    for name, fid in fids.items():
        offers = [(s, a, src) for a, m in per_agent.items() if fid in m for s, src in [m[fid]]]
        top = min(offers, key=lambda o: o[0] if lower else -o[0]) if offers else None
        pl = [(m[fid], a) for a, m in plat_agents.items() if fid in m]
        ptop = min(pl, key=lambda o: o[0] if lower else -o[0]) if pl else None
        b = bounds.get(fid) or {}
        files.append({"file_id": fid, "name": name, "accepted": accepted.get(fid), "platform": platform.get(fid),
                      "platform_by": ptop[1] if ptop else None,
                      "best": top[0] if top else None, "holder": top[1] if top else None,
                      "source": top[2] if top else None, "bound": b.get("bound"), "bound_method": b.get("method"),
                      "proven": b.get("proven"),
                      "gap_bound_pct": _pct(top[0] if top else None, b.get("bound"), lower),
                      "pending": bool(top and (accepted.get(fid) is None or better(top[0], accepted[fid], lower)))})
    team_total = sum(f["best"] for f in files) if files and all(f["best"] is not None for f in files) else None
    acc_total = sum(f["accepted"] for f in files) if files and all(f["accepted"] is not None for f in files) else None
    # "files held": by the local check.py score; on a level without one (ML-scored: check.py validates only) by the
    # platform's verdicts
    held_by = "local" if any(f["best"] is not None for f in files) else "platform"
    holds: dict[str, int] = {}
    for f in files:
        h = f["holder"] if held_by == "local" else f["platform_by"]
        if h:
            holds[h] = holds.get(h, 0) + 1
    slots = _slots(n)
    agents = []
    for a in list(per_agent) + [a for a in plat_agents if a not in per_agent]:
        m = per_agent.get(a, {})
        tot = sum(s for s, _ in m.values()) if len(m) == len(fids) else None
        st = read_json(level_dir(n) / "status" / f"{a}.json", {}) or {}
        slot, appr = slots.get(a, ("worker" if not a.startswith("x") else "explorer", "-"))
        agents.append({"agent": a, "slot": slot, "approach": appr,
                       "files": len(m), "total": tot, "held": holds.get(a, 0),
                       "per_file": {fid: s for fid, (s, _) in m.items()}, "platform_per_file": plat_agents.get(a, {}),
                       "state": st.get("state"), "summary": str(st.get("summary") or "")[:90]})
    lb = next((e for e in reversed(events.read(after=epoch_since_seq(), types=["leaderboard.update"]))
               if e.get("level") in (None, n)), None)
    return {"level": n, "at": now_iso(), "lower": lower, "files": files, "team_total": team_total, "held_by": held_by,
            "accepted_total": acc_total, "agents": agents, "slots": slots,
            "leaderboard": {k: lb.get(k) for k in ("ts", "our_score", "our_rank", "top", "top10", "gap_top_pct",
                                                    "gap_top10_pct")} if lb else None,
            "bound_total": sum(f["bound"] for f in files) if files and all(f["bound"] is not None for f in files) else None}


def _history(n: int, data: dict) -> list[dict]:
    """Append a snapshot when anything changed; return the history (oldest first)."""
    p = level_dir(n) / "board-history.jsonl"
    snap = {"team": data["team_total"], "agents": {a["agent"]: [a["files"], a["total"], a["per_file"]]
                                                   for a in data["agents"]}}
    hist = []
    try:
        hist = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except (OSError, ValueError):
        hist = []
    if not hist or {k: hist[-1].get(k) for k in snap} != snap:
        rec = {"ts": time.time(), **snap}
        hist.append(rec)
        hist = hist[-HISTORY_MAX:]
        write_atomic(p, "".join(json.dumps(h) + "\n" for h in hist))
    return hist


def _agent_progress(hist: list[dict], agent: str, lower: bool, now: float) -> tuple[float | None, float | None]:
    """(minutes since the agent's per-file bests last improved, its total's gain over the last 15 min in %)."""
    last_imp, prev, then = None, None, None
    for h in hist:
        cur = (h.get("agents") or {}).get(agent)
        if cur is None:
            continue
        pf = cur[2] or {}
        if prev is None or any(fid not in prev or better(float(v), float(prev[fid]), lower) for fid, v in pf.items()):
            last_imp = h["ts"]
        prev = pf
        if h["ts"] <= now - 900:
            then = cur[1]
    now_total = next(((h.get("agents") or {}).get(agent, [None, None])[1] for h in reversed(hist)
                      if agent in (h.get("agents") or {})), None)
    gain = _pct(then, now_total, lower) if then is not None and now_total is not None else None
    return (round((now - last_imp) / 60, 1) if last_imp else None), gain


def _team_stall_min(hist: list[dict], lower: bool, now: float) -> float | None:
    best, at = None, None
    for h in hist:
        t = h.get("team")
        if isinstance(t, (int, float)) and (best is None or better(float(t), best, lower)):
            best, at = float(t), h["ts"]
    return round((now - at) / 60, 1) if at else None


def _f(v, nd: int = 6) -> str:
    return f"{v:.{nd}g}" if isinstance(v, (int, float)) else "-"


def render_board(n: int, data: dict, hist: list[dict]) -> str:
    lower, now = data["lower"], time.time()
    L = level_dir(n)
    lines = [f"# L{n} board — {datetime.now().strftime('%H:%M:%S')} — score: {'lower' if lower else 'higher'} is better"
             + (" — FINAL level (portfolio mode)" if final_mode(n) else ""),
             "accepted = best local score of an accepted upload (the platform keeps each file's best); queued = the "
             "best local beats it: the 30 s upload queue sends it",
             "files held = per file, the agent whose output has the best "
             + ("LOCAL score (check.py SCORE=)" if data.get("held_by", "local") == "local" else
                "PLATFORM score (no local score: check.py validates only, the website judges; probe uploads)"),
             "", "| file | accepted (local) | platform | platform by | best local | holder | limit | gap to limit | "
                 "queued |", "|---|---|---|---|---|---|---|---|---|"]
    for f in data["files"]:
        lim = (_f(f["bound"]) + (" ✓opt" if f.get("proven") else "") + (f" ({f['bound_method'][:14]})"
                                                                         if f.get("bound_method") else "")) \
            if f["bound"] is not None else "-"
        gap = f"{f['gap_bound_pct']:+.2f} %" if f["gap_bound_pct"] is not None else "-"
        lines.append(f"| {f['file_id']} | {_f(f['accepted'])} | {_f(f['platform'])} | {f.get('platform_by') or '-'} | "
                     f"{_f(f['best'])} | "
                     f"{f['holder'] or '-'} | {lim} | {gap} | {'yes' if f['pending'] else ''} |")
    tgap = _pct(data["team_total"], data["bound_total"], lower)
    lines.append(f"| **total** | {_f(data['accepted_total'], 8)} | | | {_f(data['team_total'], 8)} | | "
                 f"{_f(data['bound_total'], 8)} | {f'{tgap:+.2f} %' if tgap is not None else '-'} | |")
    lb = data.get("leaderboard")
    if lb:
        tops = ", ".join(_f((t or {}).get("score"), 8) for t in (lb.get("top") or []))
        lines += ["", f"Leaderboard ({str(lb.get('ts') or '')[11:19]}Z): us {_f(lb.get('our_score'), 8)} "
                      f"(rank {lb.get('our_rank') or '>20'}) · top {tops or '-'} · #10 "
                      f"{_f((lb.get('top10') or {}).get('score'), 8)} · gap to top {lb.get('gap_top_pct')} %"]
    else:
        lines += ["", "Leaderboard: no leaderboard.update yet"]
    stall = _team_stall_min(hist, lower, now)
    lines.append(f"Stall: team best total not improved for {stall} min" if stall is not None
                 else "Stall: no complete team total yet (a valid output for every file first)")
    full = [a["total"] for a in data["agents"] if a["total"] is not None]
    if len(full) >= 2:
        best = min(full) if lower else max(full)
        spread = _pct(max(full) if lower else min(full), best, lower)
        gtop = (lb or {}).get("gap_top_pct")
        herd = spread is not None and spread < 1.0 and isinstance(gtop, (int, float)) and gtop >= 10
        lines.append(f"Herding: agents' totals within {spread} % of each other; gap to top {gtop} %"
                     + ("  ⚠ HERDING: shared wrong model, not tuning" if herd else ""))
    lines += ["", "| agent | slot | approach | files | total | files held | platform best per file | last improvement | "
                  "15-min gain | state: summary |", "|---|---|---|---|---|---|---|---|---|---|"]
    order = sorted(data["agents"], key=lambda a: (-a["held"], a["total"] is None,
                                                  (a["total"] or 0) if lower else -(a["total"] or 0)))
    for a in order:
        since, gain = _agent_progress(hist, a["agent"], lower, now)
        lines.append(f"| {a['agent']} | {a['slot']} | {a['approach']} | {a['files']}/{len(data['files'])} | "
                     f"{_f(a['total'], 8)} | "
                     f"{a['held']} | {' · '.join(f'{k} {_f(v)}' for k, v in sorted((a.get('platform_per_file') or {}).items())) or '-'} | "
                     f"{f'{since} min ago' if since is not None else '-'} | "
                     f"{f'{gain:+.2f} %' if gain is not None else '-'} | {a['state'] or '-'}: {a['summary']} |")
    quiet = [s for s in sorted(data["slots"]) if s not in {a["agent"] for a in data["agents"]}]
    if quiet:
        lines.append("No valid output yet: " + ", ".join(f"{s} ({data['slots'][s][0]}: {data['slots'][s][1]})"
                                                         for s in quiet))
    bm = L / "bound" / "BOUND.md"
    if bm.exists():
        first = next((ln.strip() for ln in bm.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()), "")
        lines += ["", f"LIMIT agent: {first[:300]}"]
    nw = L / "news.md"
    if nw.exists():
        tail = [ln for ln in nw.read_text(encoding="utf-8", errors="replace").splitlines() if ln.startswith("- ")][-5:]
        if tail:
            lines += ["", "News (latest):"] + tail
    inval = [r for r in (read_json(pool_dir(n) / "index.json", {}) or {}).values() if r.get("valid") is False][-5:]
    if inval:
        lines += ["", "Rejected pool files: " + "; ".join(f"{r['agent']}/{r['name']}: {str(r.get('why'))[:70]}"
                                                         for r in inval)]
    return "\n".join(lines) + "\n"


def write_board(n: int) -> tuple[str, dict]:
    data = board_data(n)
    hist = _history(n, data)
    text = render_board(n, data, hist)
    write_atomic(level_dir(n) / "board.md", text)
    write_json(level_dir(n) / "board.json", data)
    return text, data


def cmd_board(n: int, as_json: bool) -> int:
    text, data = write_board(n)
    print(json.dumps(data, indent=2, default=str) if as_json else text.rstrip())
    return 0


# ---------------------------------------------------------------- news

def news(n: int, text: str, no_send: bool = False) -> list[tuple[str, str]]:
    """Append to levels/lN/news.md and message every herdr solver that has a task on this level."""
    from .common import PILOT, worker_names
    from .level import send
    text = " ".join(str(text).split())
    p = level_dir(n) / "news.md"
    old = p.read_text(encoding="utf-8") if p.exists() else (f"# L{n} news (orchestrator → whole team; explorers re-read "
                                                            "this at every milestone)\n\n")
    write_atomic(p, old + f"- {datetime.now().strftime('%H:%M')} {text}\n")
    sent = []
    for w in worker_names():
        if w == PILOT or not (level_dir(n) / "tasks" / f"{w}.md").exists():
            continue
        sent.append((w, send(n, w, f"Level {n} news: {text} (all news: {rel(p)})", no_send, "news")))
    return sent


def cmd_news(n: int, text: str) -> int:
    sent = news(n, text)
    print(f"L{n} news appended to {rel(level_dir(n) / 'news.md')}; sent to: "
          + (", ".join(f"{w} ({r})" for w, r in sent) or "no herdr worker with a task on this level"))
    return 0
