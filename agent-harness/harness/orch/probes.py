"""`probes`: probe the judge on scored levels, for when local validation and the platform disagree.

    ./ccc probes N [-k 3]   rebuild levels/lN/verify/probes.md from submit.result events + submit/history/ packs;
                            say whether the local scores track the platform; list the next candidates to upload

A probe is one pack + submit of one candidate; the platform's score in the verdict message is the signal. Rehearsal
T9 L5: the local holdout ranked ratio·occ first (0.62 local, 0.32 platform) and flow-only last (0.17 local, 0.655 on
the platform, the winner). Candidates to probe next pass the format and sanity gates (the local metric is ignored:
it is the thing in doubt), and their outputs differ most from everything already probed.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from .. import events
from . import compare as C
from . import verify as V
from .common import (clock_tag, epoch_since_seq, level_dir, level_mode, load_level, now_utc, parse_ts, read_json,
                     rel, write_atomic)

TRUST_GAP = 0.25       # |platform - local| / max(|platform|, |local|) above this on any probe: local is not trusted
SAMPLE_LINES = 20_000  # distance: at most this many lines per output file (even stride)
_VALUE = re.compile(r"=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)")
_NAMED = re.compile(r"(?i)(?:score|accuracy|rmse|mae|mse|f1|error|loss|overlap)\D{0,12}?([-+]?\d+(?:\.\d+)?)")
_KN = re.compile(r"\b(\d+)\s*/\s*(\d+)\b")
_FLOAT = re.compile(r"[-+]?(?:\d*\.\d+|\d+\.)(?:[eE][-+]?\d+)?|[-+]?\d+[eE][-+]?\d+")
_TOK = re.compile(r"[^\s,;|]+")
NOTES = "## Notes"
HEAD = {True: "TRUSTED", False: "NOT TRUSTED → probe the judge", None: "unknown"}


def platform_value(ev: dict) -> float | None:
    """The platform's number for one verdict: score field, 'X = 0.32', 'Score: 12', or 'k/n correct' as k/n."""
    if isinstance(ev.get("score"), (int, float)):
        return float(ev["score"])
    msg = str(ev.get("message") or "")
    for rx in (_VALUE, _NAMED):
        m = rx.search(msg)
        if m:
            return float(m.group(1))
    m = _KN.search(msg)
    return int(m.group(1)) / int(m.group(2)) if m and int(m.group(2)) else None


def _packs(n: int) -> list[tuple[float, dict]]:
    """[(packed time as epoch seconds, manifest)] oldest first, from submit/history/."""
    out = []
    for p in (level_dir(n) / "submit" / "history").glob("*.json"):
        m = read_json(p)
        if m:
            t = m.get("packed_epoch") or (parse_ts(m.get("packed_at")) or now_utc()).timestamp()
            out.append((float(t), m))
    return sorted(out, key=lambda tm: tm[0])


def pack_file(packs: list[tuple[float, dict]], ev: dict) -> dict | None:
    """The MANIFEST file entry (file_id, sha1, metric, source_cand …) that produced the upload of verdict `ev`: the
    latest pack before the verdict that holds this file."""
    ts = parse_ts(ev.get("ts"))
    fid, name = str(ev.get("file_id") or ""), Path(str(ev.get("file") or "")).name
    for t, m in reversed(packs):
        if ts and t > ts.timestamp():
            continue
        src = next((f for f in m.get("files", []) if (fid and str(f.get("file_id")) == fid) or f.get("name") == name),
                   None)
        if src:
            return src
    return None


def probe_rows(n: int) -> list[dict]:
    """One row per submit.result of level N in this contest epoch, joined with the pack that produced the file."""
    packs, rows = _packs(n), []
    for ev in events.read(after=epoch_since_seq(), types=["submit.result"]):
        if str(ev.get("level")) != str(n):
            continue
        fid, name = str(ev.get("file_id") or ""), Path(str(ev.get("file") or "")).name
        src = pack_file(packs, ev)
        cand = src.get("source_cand") if src else None
        local = src.get("metric") if src else None
        if local is None and cand:
            local = (read_json(level_dir(n) / "verify" / f"gate-{cand}.json", {}) or {}).get("metric")
        rows.append({"ts": ev.get("ts"), "seq": ev.get("seq"), "file_id": fid or name, "cand": cand or "?",
                     # a bridge error (no verdict: HTTP 5xx, timeout) has no platform value, whatever its message says
                     "local": local, "platform": None if ev.get("error") else platform_value(ev),
                     "correct": bool(ev.get("correct")),
                     "message": str(ev.get("message") or "")})
    return rows


def _gap(r: dict) -> float:
    lo, pl = float(r["local"]), float(r["platform"])
    return abs(pl - lo) / max(abs(pl), abs(lo), 1e-9)


def trust(rows: list[dict]) -> tuple[bool | None, str]:
    """(True / False / None = no data yet, reason). Not trusted: a big local-vs-platform gap, or two candidates
    on the same file ranked one way locally and the other way on the platform."""
    both = [r for r in rows if r["local"] is not None and r["platform"] is not None]
    if not both:
        return None, "no upload with both a local and a platform value yet"
    worst = max(both, key=_gap)
    if _gap(worst) > TRUST_GAP:
        return False, (f"{worst['cand']} on {worst['file_id']}: local {worst['local']:.4g} vs platform "
                       f"{worst['platform']:.4g}")
    last: dict[str, dict[str, dict]] = {}
    for r in both:
        last.setdefault(r["file_id"], {})[r["cand"]] = r
    for f, by in last.items():
        rs = list(by.values())
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                if (a["local"] - b["local"]) * (a["platform"] - b["platform"]) < 0:
                    return False, (f"order flips on {f}: {a['cand']} local {a['local']:.4g} / platform "
                                   f"{a['platform']:.4g} vs {b['cand']} local {b['local']:.4g} / platform "
                                   f"{b['platform']:.4g}")
    return True, f"{len(both)} probe(s) within {TRUST_GAP:.0%} of the local value, same order"


# ---------------------------------------------------------------- how different two candidates' outputs are

def _num(t: str) -> float | None:
    return float(t) if _FLOAT.fullmatch(t) else None


def line_dist(a: str, b: str) -> float:
    """0 = same, 1 = nothing shared. Floats compare by relative difference, other tokens (ids, labels) as a multiset."""
    if a == b:
        return 0.0
    ta, tb = _TOK.findall(a), _TOK.findall(b)
    if len(ta) == len(tb) and any(_num(x) is not None for x in ta):
        d = []
        for x, y in zip(ta, tb):
            fx, fy = _num(x), _num(y)
            if fx is not None and fy is not None:
                d.append(abs(fx - fy) / (abs(fx) + abs(fy)) if fx != fy else 0.0)
            else:
                d.append(float(x != y))
        return sum(d) / len(d)
    ca, cb = Counter(ta), Counter(tb)
    union = sum((ca | cb).values())
    return 1 - sum((ca & cb).values()) / union if union else 0.0


def _lines(p: Path) -> list[str] | None:
    if not p.exists():
        return None
    ls = C.norm_lines(C.read_text(p))
    step = max(1, len(ls) // SAMPLE_LINES)
    return ls[::step] if step > 1 else ls


def output_dist(n: int, lv: dict, a: str, b: str, cache: dict) -> float | None:
    """Mean line distance over the level's input files both candidates produced (extra lines count as 1)."""
    ds = []
    for jb in V.plan(n, lv, a, {"input"}):
        la = cache.setdefault((a, jb.dst.name), _lines(jb.dst))
        lb = cache.setdefault((b, jb.dst.name), _lines(V.out_dir(n, b) / jb.dst.name))
        if la is None or lb is None:
            continue
        m = max(len(la), len(lb))
        ds.append(sum(line_dist(x, y) for x, y in zip(la, lb)) / m + abs(len(la) - len(lb)) / m if m else 0.0)
    return sum(ds) / len(ds) if ds else None


def eligible(n: int) -> dict[str, dict]:
    """Candidates whose gate JSON says example format + sanity pass (metric ignored) → their gate dict."""
    out = {}
    for c in V.list_cands(n):
        g = read_json(level_dir(n) / "verify" / f"gate-{c}.json")
        if g and g.get("example") in ("PASS", "n/a") and g.get("sanity") == "PASS":
            out[c] = g
    return out


def suggest(n: int, lv: dict, rows: list[dict], k: int = 3) -> list[dict]:
    """Greedy max-min distance: each next probe is the eligible candidate farthest from everything already probed
    (nothing probed yet: start from the best local metric)."""
    ok = eligible(n)
    probed = [c for c in dict.fromkeys(r["cand"] for r in rows) if V.out_dir(n, c).is_dir()]
    pool = [c for c in ok if c not in probed]
    sign = -1.0 if (V.metric_direction(lv) or "max") == "min" else 1.0

    def good(c):  # local metric, higher = better; no metric ranks last
        m = ok[c].get("metric")
        return sign * m if isinstance(m, (int, float)) else float("-inf")

    cache: dict = {}
    picked, chosen = [], list(probed)
    while pool and len(picked) < k:
        if not chosen:
            d, c = None, max(pool, key=good)
        else:
            scored = []
            for c in pool:
                ds = [x for x in (output_dist(n, lv, c, s, cache) for s in chosen) if x is not None]
                scored.append((min(ds) if ds else 1.0, good(c), c))
            d, _, c = max(scored)
        pool.remove(c)
        chosen.append(c)
        picked.append({"cand": c, "dist": d, "local": ok[c].get("metric"), "gate_pass": bool(ok[c].get("pass"))})
    return picked


def submit_cmd(n: int, s: dict) -> str:
    f = "" if s["gate_pass"] else " --force"
    return f"./ccc pack {n} {s['cand']}{f} && ./ccc web submit {n} --manifest{f}"


def _fmt(v) -> str:
    return f"{v:.4g}" if isinstance(v, (int, float)) else "-"


def report(n: int, k: int = 3) -> dict:
    lv = load_level(n)
    rows = probe_rows(n)
    trusted, why = trust(rows)
    nxt = suggest(n, lv, rows, k)
    P = level_dir(n) / "verify" / "probes.md"
    head = HEAD[trusted]
    md = [f"# L{n} platform probes ({level_mode(lv)}, metric {lv.get('metric') or '?'})", "",
          f"local validation: **{head}** — {why}", "",
          "| time | file | cand | local | platform | verdict |", "|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {str(r['ts'])[11:19]} | {r['file_id']} | {r['cand']} | {_fmt(r['local'])} | {_fmt(r['platform'])} "
                  f"| {'correct' if r['correct'] else 'WRONG'}: {r['message'][:90].replace('|', '/')} |")
    md += ["", "next probes (format + sanity pass; most different from what was probed):"]
    md += [f"- {s['cand']} local {_fmt(s['local'])} dist {_fmt(s['dist'])}: `{submit_cmd(n, s)}`" for s in nxt] or ["- none"]
    old = P.read_text(encoding="utf-8") if P.exists() else ""
    notes = old[old.index(NOTES):] if NOTES in old else f"{NOTES}\n(orchestrator: what each probe taught us)\n"
    P.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(P, "\n".join(md) + "\n\n" + notes)
    return {"rows": rows, "trusted": trusted, "why": why, "next": nxt, "path": P,
            "lower": (V.metric_direction(lv) or "max") == "min"}


def steer_msg(r: dict) -> str | None:
    """A one-liner for ./ccc dispatch --msg once local is not trusted: candidates ranked by platform value
    (mean over files of each file's latest verdict)."""
    last: dict[str, dict[str, dict]] = {}
    for x in r["rows"]:
        if x["platform"] is not None and x["cand"] != "?":
            last.setdefault(x["cand"], {})[x["file_id"]] = x
    if not last or r["trusted"] is not False:
        return None
    avg = {c: {"cand": c, "platform": sum(x["platform"] for x in fs.values()) / len(fs),
               "local": next(iter(fs.values()))["local"]} for c, fs in last.items()}
    order = sorted(avg.values(), key=lambda x: x["platform"] if r["lower"] else -x["platform"])
    ranks = ", ".join(f"{x['cand']}={x['platform']:.4g} (local {_fmt(x['local'])})" for x in order[:5])
    return (f"Platform probes (verify/probes.md): {ranks}. Local eval does NOT track the platform: judge ideas by these "
            f"scores, build on {order[0]['cand']}'s approach; w5: recalibrate tests/eval.py to rank like the platform.")


def cmd_probes(n: int, k: int = 3) -> int:
    r = report(n, k)
    print(f"{clock_tag(n)} probes L{n}: local validation {HEAD[r['trusted']]} — {r['why']}")
    for x in r["rows"]:
        print(f"  {str(x['ts'])[11:19]} {x['file_id']:10s} {x['cand']:24s} local {_fmt(x['local']):>8s}  platform "
              f"{_fmt(x['platform']):>8s}  {'correct' if x['correct'] else 'WRONG'}")
    if r["next"]:
        print("  next probes (format + sanity pass; most different from what was probed):")
        for s in r["next"]:
            print(f"    {s['cand']:24s} local {_fmt(s['local']):>8s} dist {_fmt(s['dist']):>6s}   {submit_cmd(n, s)}")
    elif eligible(n):
        print("  next probes: none left (every eligible candidate was probed); ask the workers for different approaches")
    else:
        print(f"  next probes: none (no candidate passes format + sanity; ./ccc verify {n} first)")
    msg = steer_msg(r)
    if msg:
        print(f"  steer: ./ccc dispatch {n} --only w2-fast,w3-model,w4-detective,w5-judge --msg \"{msg}\"")
    print(f"  → {rel(r['path'])}")
    return 0
