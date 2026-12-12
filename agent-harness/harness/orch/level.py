"""`dispatch`, `status`, `level`, `export`: render task prompts, nudge workers, show the team's state."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from .. import events
from ..config import CAPTURE, SECRETS
from . import compare as C
from . import herdr
from . import verify as V
from .common import (PILOT, OrchError, author_of, clock_tag, epoch_since_seq, fmt_dur, hms, is_fast, level_dir,
                     level_elapsed, level_mode, load_level, members, now_iso, parse_ts, prompt_path, read_json, rel,
                     roster_launcher, update_level, worker, worker_names, write_atomic, write_json)

BRIEF_KEYS = {"mode", "fast", "metric", "metric_dir", "threshold", "superset_of", "batch", "float_tol",
              "unordered_lines", "timeout_s", "line_ending", "score_dir", "answers", "hard", "insight"}

NUDGE = {
    "task": "Level {N}: read {F} and do it now.",
    "repair": "Level {N}: judge said WRONG. Read {F} now; it replaces your current task.",
    "flip": "Level {N}: read {F} now; it replaces your current task.",
    "adjudicate": "Level {N}: read {F} and answer within 3 minutes.",
    "wrapup": "Level {N} accepted. Read {F}.",
    # pre-dispatch (autopilot, on level.ready, before the orchestrator's brief) and the update when the brief arrives
    "pre": "Level {N}: read {F} and start now (mode guess {MODE}; the orchestrator's brief follows).",
    "brief": "Level {N}: brief ready: re-read {B}; your task file {F} is updated.",
    "brief_mode": "Level {N}: brief ready, mode is {MODE} (guessed {OLD}): read {F} now, it replaces your task; and {B}.",
}
PRE_BRIEF = ("(no brief.md yet: the orchestrator writes it within a minute or two. Start from the statement and the "
             "files now; when \"brief ready\" arrives, re-read brief.md and adjust.)")

OWN = {  # paths each role may write, relative to the level dir (plus status/<name>.json)
    "w1-forensics": ["notes/", "carry.md (append a '## Data' section at wrap-up only)"],
    "w2-fast": ["cand/w2-fast*/", "preds/w2-fast_*", "preds/scores.csv (append lines only)"],
    "w3-model": ["cand/w3-model*/", "preds/w3-model_*", "preds/scores.csv (append lines only)"],
    "w4-detective": ["detective/", "traps.md", "cand/w4-detective*/", "carry.md (append '## Next level' at wrap-up)"],
    "w5-judge": ["tests/", "spec.md", "cand/w5-judge*/ (blends only)", "preds/w5-judge_*"],
    "w6-codex": ["cand/w6-codex*/", "preds/w6-codex_*", "preds/scores.csv (append lines only)"],
}


# ---------------------------------------------------------------- game.info + brief.md -> level.json

def game_level_info(n: int) -> dict | None:
    """Per-level flags from the latest `game.info` event (fallback: run/capture/game-info.json)."""
    for ev in reversed(events.read(types=["game.info"])):
        for i, lvl in enumerate(ev.get("levels") or []):
            if int(lvl.get("n", i + 1)) == n:
                return {**lvl, "game": ev.get("game")}
    gi = read_json(CAPTURE / "game-info.json")
    try:
        lvl = gi["levelsInfo"]["levels"][n - 1]
        return {**lvl, "n": n, "game": gi.get("name") or gi.get("id")}
    except (TypeError, KeyError, IndexError):
        return None


def parse_brief(text: str) -> dict:
    out = {}
    for line in text.splitlines()[:60]:
        m = re.match(r"^\s*[-*>]*\s*\**`?([A-Za-z_]+)`?\**\s*:\s*\**\s*(.+?)\s*$", line)
        if not m or m.group(1).lower() not in BRIEF_KEYS:
            continue
        k, v = m.group(1).lower(), m.group(2).strip().strip("*`").strip()
        if k in out:
            continue
        if k == "mode":
            mm = re.search(r"EXACT|THRESHOLD|OPTIMIZE|INTERACTIVE|UNKNOWN", v.upper())
            if mm:
                out[k] = mm.group(0)
        elif k in ("fast", "batch", "unordered_lines", "hard", "insight"):
            out[k] = v.lower().split()[0] in ("yes", "true", "1", "y")
        elif k == "threshold":
            pairs = re.findall(r"([\w.-]+)\s*[=:]\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)", v)
            if pairs:
                out[k] = {a: float(b) for a, b in pairs}
            else:
                mm = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", v)
                out[k] = float(mm.group(0)) if mm else None
        elif k in ("float_tol", "timeout_s"):
            mm = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", v)
            if mm:
                out[k] = float(mm.group(0)) if k == "float_tol" else int(float(mm.group(0)))
        elif k == "line_ending":
            out[k] = "\r\n" if "crlf" in v.lower() or "\\r" in v else "\n"
        elif k == "answers":
            out[k] = "many" if re.search(r"many|multiple|any", v, re.I) else "unique"
        elif k in ("metric_dir", "score_dir"):
            out[k] = "min" if re.search(r"min|lower|less", v, re.I) else "max"
        elif k == "superset_of":
            mm = re.search(r"\d+", v)
            out[k] = int(mm.group(0)) if mm else None
        else:
            val = v.split()[0].lower() if k == "metric" else v
            out[k] = None if str(val).lower() in ("none", "-", "n/a", "null") else val
    return out


def sync_level(n: int, verbose: bool = False) -> dict:
    """Apply game-info flags, then brief.md fields, to level.json. Returns the merged level dict."""
    lv = load_level(n)
    upd = {}
    gi = game_level_info(n)
    if gi:
        upd["optimization"] = bool(gi.get("optimization"))
        upd["sandbox"] = bool(gi.get("sandbox"))
        if gi.get("scoreDirection"):
            upd["score_dir"] = "min" if "LOWER" in str(gi["scoreDirection"]).upper() else "max"
        if gi.get("unscoredFiles") is not None:
            upd["unscored_files"] = list(gi["unscoredFiles"])
        if gi.get("inputFiles"):
            upd["platform_files"] = list(gi["inputFiles"])
        if gi.get("optimization") and level_mode(lv) == "UNKNOWN":
            upd["mode"] = "OPTIMIZE"
    brief = level_dir(n) / "brief.md"
    if brief.exists():
        upd.update({k: v for k, v in parse_brief(brief.read_text(encoding="utf-8")).items() if v is not None})
    if upd and any(lv.get(k) != v for k, v in upd.items()):
        lv = update_level(n, **upd)
        if verbose:
            print(f"level.json ← {json.dumps(upd, ensure_ascii=False)}")
    return lv


# ---------------------------------------------------------------- verdicts from events

def latest_verdicts(n: int) -> list[dict]:
    last = {}
    for ev in events.read(types=["submit.result"]):
        if str(ev.get("level")) == str(n):
            last[str(ev.get("file_id") or ev.get("file"))] = ev
    return list(last.values())


def verdict_text(n: int, failing_only: bool = True, max_cases: int = 8) -> str:
    out = []
    for ev in latest_verdicts(n):
        if failing_only and ev.get("correct") and ev.get("score") in (None, "", {}):
            continue  # a correct file is news only when it carries a score (OPTIMIZE: the platform's number)
        head = f"- file {ev.get('file_id') or ev.get('file')}: {'CORRECT' if ev.get('correct') else 'WRONG'}"
        if ev.get("score") not in (None, "", {}):
            sc = ev["score"]
            head += f" · score {sc if not isinstance(sc, dict) else json.dumps(sc)[:120]}"
        out.append(head)
        if ev.get("message"):
            out.append(f"  message: {ev['message']}")
        cases = [c for c in (ev.get("cases") or []) if not c.get("isCorrect")]
        for c in cases[:max_cases]:
            rng = f"lines {c.get('startLineNumber')}–{c.get('endLineNumberExcl')}" if c.get("startLineNumber") is not None else ""
            extra = "".join(f" {k}={c[k]}" for k in ("errorLineNumber", "optimizationScore") if c.get(k) is not None)
            out.append(f"  case {rng} {c.get('caseState', '')}{extra}: {c.get('caseMessage', '')}")
        if len(cases) > max_cases:
            out.append(f"  … {len(cases) - max_cases} more failing cases")
    return "\n".join(out) or "(no verdict events recorded for this level)"


# ---------------------------------------------------------------- rendering

def _job_text(path: Path) -> tuple[str, int, bool]:
    """(text without the due comment, due minutes, skip?)"""
    if not path.exists():
        return "", 10, False
    text = path.read_text(encoding="utf-8")
    m = re.search(r"<!--\s*due:\s*(\d+)\s*-->\s*\n?", text)
    due = int(m.group(1)) if m else 10
    text = re.sub(r"<!--.*?-->\s*\n?", "", text, flags=re.S).strip()
    return text, due, text.split("\n", 1)[0].strip().upper() == "SKIP"


def render(template: str, ctx: dict) -> str:
    def sub(m):
        k = m.group(1)
        return str(ctx[k]) if k in ctx else m.group(0)
    for _ in range(2):  # jobs may contain placeholders too
        template = re.sub(r"\{\{([A-Z_0-9]+)\}\}", sub, template)
    return template


def base_ctx(n: int, lv: dict) -> dict:
    L = level_dir(n)
    ex, ins = V.level_files(n, lv)
    brief = (L / "brief.md").read_text(encoding="utf-8").strip() if (L / "brief.md").exists() else "(no brief.md yet)"
    blines = brief.splitlines()
    if len(blines) > 60:
        brief = "\n".join(blines[:60]) + f"\n… ({len(blines) - 60} more lines in brief.md)"
    thr = lv.get("threshold")
    sandbox = bool(lv.get("sandbox"))
    it = lv.get("interactive") or {}
    return {
        "N": n, "L": rel(L), "MODE": level_mode(lv),
        "FAST": "yes" if is_fast(lv) else "no", "TIME": hms(), "BRIEF": brief,
        "EXAMPLES": ", ".join(f"{rel(L / a)} ↔ {rel(L / b)}" for a, b in ex) or "none",
        "INPUTS": ", ".join(rel(L / i) for i in ins) or "none listed (see in/)",
        "UPLOADS": ", ".join(f"{V.upload_name(lv, i)} (id {V.file_id(lv, i)})" for i in ins) or "-",
        "BASE": rel(L / "base.py") if (L / "base.py").exists() else "none (first level or not copied)",
        "THRESHOLD": json.dumps(thr) if thr is not None else "unknown",
        "METRIC": lv.get("metric") or "unknown",
        "SCORE_DIR": {"min": "lower is better", "max": "higher is better"}.get(lv.get("score_dir"), "unknown"),
        "HARD": "yes" if lv.get("hard") else "no",
        "SANDBOX": (f"yes — render any output with `./ccc web sandbox-render {n} <input> <your output>` and look at the PNG"
                    if sandbox else "no"),
        "PLAY": ("UI mode: no JSON API (CLAUDE.md INTERACTIVE, UI mode: parse(screen) → state → decide(state))"
                 if it.get("state_path") == "ui" else
                 f"GET {it['state_path']} → {str(it.get('method') or 'POST').upper()} {it['action_path']}"
                 .replace("{N}", str(n)) if it.get("state_path") and it.get("action_path") else
                 "not set yet (the orchestrator puts them in level.json `interactive`; see detective/PROTOCOL.md)"),
    }


HARD_ROLE = {"w1-forensics": "## 1.", "w4-detective": "**w4-detective**", "w5-judge": "**w5-judge**"}


def hard_section(w: str) -> str:
    """The playbook's part for this worker (prompts/knowledge/hard-levels.md): w1 §1 (recognise the type), w4 / w5
    their protocol line, solvers the Solvers line + §3 speed rules."""
    pb = prompt_path("knowledge", "hard-levels.md")
    if not pb.exists():
        return ""
    text = pb.read_text(encoding="utf-8")
    secs = {m.group(1): m.group(0) for m in re.finditer(r"^## (\d)\..*?(?=^## |\Z)", text, re.M | re.S)}
    key = HARD_ROLE.get(w)
    if key == "## 1.":
        body = secs.get("1", "")
    elif key:
        body = next((ln for ln in text.splitlines() if ln.startswith(key)), "")
    else:
        body = next((ln for ln in text.splitlines() if ln.startswith("**Solvers**")), "") + "\n\n" + secs.get("3", "")
    return ("### HARD level: your part of the playbook (prompts/knowledge/hard-levels.md; the orchestrator's approach "
            "matrix in brief.md gives your approach)\n" + body.strip()) if body.strip() else ""


def worker_ctx(ctx: dict, w: str, due_min: int) -> dict:
    L = ctx["L"]
    own = OWN.get(w, [f"cand/{w}*/", f"notes/{w}/"])
    return {**ctx, "WORKER": w, "DUE_MIN": due_min,
            "DUE": (datetime.now() + timedelta(minutes=due_min)).strftime("%H:%M"),
            "OWN_PATHS": ", ".join(f"{L}/{p}" for p in own) + f", {L}/status/{w}.json"}


def next_k(n: int, kind: str, w: str | None = None) -> int:
    T = level_dir(n) / "tasks"
    pat = re.compile(rf"\.{kind}(\d+)\.md$")
    ks = [int(m.group(1)) for p in T.glob(f"{w or '*'}.{kind}*.md") if (m := pat.search(p.name))]
    return max(ks, default=0) + 1


# ---------------------------------------------------------------- sending

def _log(n: int, line: str) -> None:
    T = level_dir(n) / "tasks"
    T.mkdir(parents=True, exist_ok=True)
    with open(T / "dispatch.log", "a", encoding="utf-8") as f:
        f.write(f"{now_iso()} {line}\n")


def send(n: int, w: str, text: str, no_send: bool, tag: str) -> str:
    if no_send:
        res = "not sent (--no-send)"
    elif not herdr.available():
        res = "not sent (herdr unavailable)"
    else:
        from .team import ensure_named
        try:
            herdr.prompt(ensure_named(w) or w, text)
            res = "sent"
        except herdr.HerdrError as exc:
            res = f"FAILED: {exc}"
    _log(n, f"{tag} {w} {res} :: {text[:200]}")
    return res


def clear(n: int, w: str, no_send: bool) -> str:
    res = send(n, w, "/clear", no_send, "clear")
    if res == "sent":
        from .team import ensure_named
        deadline = time.monotonic() + 60
        st = None
        time.sleep(2)
        while time.monotonic() < deadline:  # /clear starts a new session: herdr drops the name; re-apply it
            tgt = ensure_named(w)
            st = herdr.status_of(tgt) if tgt else None
            if st in ("idle", "done", "blocked"):
                break
            time.sleep(1)
        res += f", then {st}"
    return res


def passed_event(n: int) -> dict | None:
    """Level N's level.passed event in the current contest epoch (bridge-state epoch.since_seq; not before the level's
    detected_at), or None. Events from an earlier contest or rehearsal in the same run/ never count."""
    det = parse_ts(load_level(n).get("detected_at"))
    for e in reversed(events.read(after=epoch_since_seq(), types=["level.passed"])):
        ts = parse_ts(e.get("ts"))
        if str(e.get("level")) == str(n) and (det is None or ts is None or ts >= det):
            return e
    return None


def dispatch(n: int, only: list[str] | None = None, repair: str | None = None, flip: tuple[str, str] | None = None,
             adjudicate: tuple[str, str] | None = None, by: str | None = None, wrapup: bool = False,
             clear_w: list[str] | None = None, msg: str | None = None, no_send: bool = False,
             force: bool = False, pre: bool = False) -> list[tuple]:
    """pre: autopilot's pre-dispatch on level.ready (generic task for intake's mode, no brief yet; once per level).
    A plain task dispatch after a pre-dispatch sends the "brief ready" update instead of a fresh task nudge."""
    L = level_dir(n)
    if not L.is_dir():
        raise OrchError(f"{rel(L)} does not exist")
    task = repair is None and flip is None and adjudicate is None and not wrapup and msg is None and not clear_w
    pe = passed_event(n) if task and not force else None
    if pe:  # e.g. intake's level.ready {rerun: true} right after level.passed: re-dispatching would restart the team
        return [("-", "task", "-", f"SKIPPED: L{n} already passed (level.passed seq {pe.get('seq')} at "
                                  f"{str(pe.get('ts', '?'))[11:19]}Z); duplicate level.ready ignored, nothing sent "
                                  "(--force to dispatch anyway)")]
    T = L / "tasks"
    marker = T / ".predispatch.json"
    if pre and (marker.exists() or any((T / f"{w}.md").exists() for w in worker_names())):
        return [("-", "pre", "-", f"SKIPPED: L{n} already dispatched ({'pre-dispatch' if marker.exists() else 'tasks/'})")]
    lv = load_level(n) if pre else sync_level(n, verbose=True)  # pre: read only (intake just wrote it; no brief yet)
    ctx = base_ctx(n, lv)
    T.mkdir(parents=True, exist_ok=True)
    pre_rec = None if pre or not task else read_json(marker)
    briefed = set((pre_rec or {}).get("briefed") or [])  # workers that got their brief-ready update already

    def update(w):  # this worker started on the pre-dispatched task and has not had its brief-ready update
        return bool(pre_rec) and w not in briefed
    if pre:
        ctx["BRIEF"] = PRE_BRIEF
    targets = only or worker_names()
    done: list[tuple] = []

    for w in clear_w or []:
        done.append((w, "clear", "-", clear(n, w, no_send)))

    if msg is not None:
        for w in targets:
            done.append((w, "msg", "-", send(n, w, f"Level {n} note from the orchestrator: {msg}", no_send, "msg")))
        return done

    jobs: list[tuple[str, str, str]] = []  # (worker, kind, rendered text, filename)
    if repair is not None:
        man = read_json(L / "submit" / "MANIFEST.json", {}) or {}
        authors = {author_of(f["source_cand"]) for f in man.get("files", [])} or (
            {author_of(man["cand"])} if man.get("cand") and man["cand"] != "best" else set())
        verdicts = verdict_text(n)
        failing = [str(e.get("file_id") or e.get("file")) for e in latest_verdicts(n) if not e.get("correct")]
        rep_cl = read_json(L / "verify" / "report.json", {}) or {}
        clusters = ", ".join(f"{r['cand']}={r.get('cluster', '-')}" for r in rep_cl.get("cands", [])) or "no verify report yet"
        K = next_k(n, "repair")
        tmpl = prompt_path("repair", "repair.md").read_text(encoding="utf-8")
        for w in targets:
            job_file = prompt_path("repair", "author.md" if w in authors else f"{w}.md")
            text, due, skip = _job_text(job_file)
            if skip:
                continue
            c = worker_ctx({**ctx, "K": K, "FEEDBACK": repair.strip() or "(none given; see verdicts below)",
                            "VERDICTS": verdicts, "CAND": man.get("cand", "?"), "FILES": ", ".join(failing) or "see verdicts",
                            "CLUSTERS": clusters, "ROLE_IN_REPAIR": "author" if w in authors else "support"}, w, due)
            c["REPAIR_JOB"] = render(text, c)
            jobs.append((w, "repair", render(tmpl, c), f"{w}.repair{K}.md"))
    elif flip is not None:
        w, reading = flip
        K = next_k(n, "flip", w)
        fails = sum(1 for e in events.read(types=["submit.result"]) if str(e.get("level")) == str(n) and not e.get("correct"))
        c = worker_ctx({**ctx, "K": K, "READING": reading, "FAILS": fails, "VERDICTS": verdict_text(n)}, w, 6)
        jobs.append((w, "flip", render(prompt_path("flip.md").read_text(encoding="utf-8"), c), f"{w}.flip{K}.md"))
    elif adjudicate is not None:
        a, b = adjudicate
        judge = by or "w4-detective"
        K = next_k(n, "adjudicate", judge)
        total, differ = _diff_count(n, lv, a, b)
        c = worker_ctx({**ctx, "K": K, "A": a, "B": b, "DIFF_COUNT": differ, "TOTAL": total}, judge, 3)
        jobs.append((judge, "adjudicate", render(prompt_path("adjudicate.md").read_text(encoding="utf-8"), c),
                     f"{judge}.adjudicate{K}.md"))
    elif wrapup:
        el = level_elapsed(lv)
        tmpl = prompt_path("wrapup.md").read_text(encoding="utf-8")
        for w in targets:
            text, due, skip = _job_text(prompt_path("wrapup", f"{w}.md"))
            if skip or not text:
                continue
            c = worker_ctx({**ctx, "CAND": lv.get("accepted_cand") or "?", "ELAPSED": fmt_dur(el)}, w, due)
            c["WRAPUP_JOB"] = render(text, c)
            jobs.append((w, "wrapup", render(tmpl, c), f"{w}.wrapup.md"))
    else:
        mode = level_mode(lv).lower()
        from .final import final_mode
        final_level = final_mode(n)
        tmpl = prompt_path("task.md").read_text(encoding="utf-8")
        for w in targets:
            if w == PILOT:
                done.append((w, "task", "-", "skipped (the pilot gets jobs via ./ccc dispatch-pilot)"))
                continue
            # the FINAL scored level (portfolio mode, harness/orch/final.py): prompts/jobs/<w>.final.md first
            variants = (["fast"] if is_fast(lv) else []) + (["final"] if final_level else []) + [mode, "unknown"]
            job_file = next((prompt_path("jobs", f"{w}.{v}.md") for v in variants
                             if prompt_path("jobs", f"{w}.{v}.md").exists()), None)
            if job_file is None:
                done.append((w, "task", "-", "no job file"))
                continue
            text, due, skip = _job_text(job_file)
            if skip:
                if update(w):  # it got the generic task at level.ready: tell it to stand down
                    briefed.add(w)
                    done.append((w, "brief", "-", send(n, w, f"Level {n}: brief ready: you are not needed on this level "
                                                             f"({job_file.name}); stop and mark idle.", no_send, "brief")))
                else:
                    done.append((w, "task", "-", f"skipped ({job_file.name} says SKIP)"))
                continue
            c = worker_ctx(ctx, w, due)
            c["JOB"] = render(text, c) + (f"\n\n{hard_section(w)}" if lv.get("hard") and hard_section(w) else "")
            c["JOB_FILE"] = job_file.name
            kind = "pre" if pre else ("brief_mode" if update(w) and pre_rec.get("mode") != level_mode(lv) else
                                      "brief" if update(w) else "task")
            jobs.append((w, kind, render(tmpl, c), f"{w}.md"))
    if pre:
        write_json(marker, {"at": now_iso(), "mode": level_mode(lv)})

    for w, kind, text, fname in jobs:
        p = T / fname
        card = prompt_path("roles", f"{w}.md")
        if roster_launcher(w) == "codex" and card.exists():  # codex has no system-prompt flag: its role card goes on top
            text = f"# Your role card (prompts/roles/{w}.md)\n\n{card.read_text(encoding='utf-8').strip()}\n\n---\n\n{text}"
        write_atomic(p, text.rstrip() + "\n")
        res = send(n, w, NUDGE[kind].format(N=n, F=rel(p), MODE=level_mode(lv), B=rel(L / "brief.md"),
                                            OLD=(pre_rec or {}).get("mode")), no_send, kind)
        done.append((w, kind, rel(p), res))
    if pre_rec:
        briefed |= {w for w, kind, _, _ in jobs if kind in ("brief", "brief_mode")}
        write_json(marker, {**pre_rec, "briefed": sorted(briefed)})
    return done


def _diff_count(n: int, lv: dict, a: str, b: str) -> tuple[int, int]:
    ja = V.plan(n, lv, a, {"input"})
    jb = {j.key: j for j in V.plan(n, lv, b, {"input"})}
    differ = sum(1 for j in ja if not C.compare(C.read_text(j.dst), C.read_text(jb[j.key].dst),
                                                lv.get("float_tol"), bool(lv.get("unordered_lines")))[0])
    return len(ja), differ


def cmd_dispatch(a) -> int:
    n = a.N
    only = None
    if a.only:
        from .common import parse_only
        only = parse_only(a.only)
    res = dispatch(n, only=only, repair=a.repair, flip=(worker(a.flip[0]), a.flip[1]) if a.flip else None,
                   adjudicate=tuple(a.adjudicate) if a.adjudicate else None, by=worker(a.by) if a.by else None,
                   wrapup=a.wrapup, clear_w=[worker(x) for x in a.clear.split(",")] if a.clear else None,
                   msg=a.msg, no_send=a.no_send, force=a.force, pre=a.pre)
    print(f"{clock_tag(n)} dispatch L{n} (mode {level_mode(load_level(n))}{', fast' if is_fast(load_level(n)) else ''}):")
    for w, kind, f, r in res:
        print(f"  {w:14s} {kind:10s} {f:42s} {r}")
    return 0 if all(not str(r).startswith("FAILED") for *_, r in res) else 1


# ---------------------------------------------------------------- status

def _age(p: Path) -> float | None:
    try:
        return time.time() - p.stat().st_mtime
    except OSError:
        return None


def cmd_status(n: int | None) -> int:
    from . import team
    team.poll_once()  # emit worker.status for changes even when statusd is not running
    from ..config import current_level
    n = n if n is not None else current_level()
    agents = herdr.by_name() if herdr.available() else {}
    lv = load_level(n) if n is not None else {}
    tag = clock_tag(n, lv) if n is not None else "[L- --:--]"
    pad = " " * len(tag)
    print(f"{tag} {'worker':14s} {'herdr':9s} {'state':10s} {'age':>6s}  summary")
    last_pilot = None
    for ev in events.read(types=["pilot."]):
        last_pilot = ev
    for name, model, effort in members():
        a = agents.get(name)
        hs = (a.get("agent_status") or "?") if a else ("-" if not herdr.available() else "absent")
        sp = level_dir(n) / "status" / f"{name}.json" if n is not None else None
        st = read_json(sp, {}) if sp else {}
        st = st or {}
        if name == PILOT and last_pilot:
            st = {"state": "ok" if last_pilot.get("ok") else str(last_pilot.get("type", "")).split(".")[-1],
                  "summary": f"{last_pilot.get('ts', '')[11:19]} {last_pilot.get('goal') or ''}: {last_pilot.get('detail') or ''}"}
        print(f"{pad} {name:14s} {hs:9s} {str(st.get('state', '-'))[:10]:10s} {fmt_dur(_age(sp)) if sp and sp.exists() else '-':>6s}  "
              f"{str(st.get('summary', ''))[:110]}")
    if n is None:
        return 0
    for sp in sorted((level_dir(n) / "status").glob("x[0-9]*.json")):  # burst explorers (./ccc burst N --status)
        st = read_json(sp, {}) or {}
        print(f"{pad} {sp.stem:14s} {'burst':9s} {str(st.get('state', '-'))[:10]:10s} {fmt_dur(_age(sp)):>6s}  "
              f"{str(st.get('summary', ''))[:110]}")
    L = level_dir(n)
    cands = V.list_cands(n)
    if cands:
        bits = []
        for c in cands:
            g = read_json(L / "verify" / f"gate-{c}.json")
            fresh = g and g.get("code_mtime") == V.code_mtime(V.cand_dir(n, c))
            bits.append(f"{c}:{'PASS' if g and g.get('pass') else ('fail' if g else 'unverified')}{'' if fresh or not g else '(stale)'}")
        print(f"{pad} candidates: {'  '.join(bits)}")
    rep = read_json(L / "verify" / "report.json")
    if rep:
        print(f"{pad} last verify ({fmt_dur(_age(L / 'verify' / 'report.json'))} ago): {rep.get('verdict')}"
              + (f" → {rep['action']}" if rep.get("action") else ""))
    man = read_json(L / "submit" / "MANIFEST.json")
    if man:
        print(f"{pad} packed: {man.get('cand')} gate={'PASS' if man.get('gate_pass') else 'FAIL'} "
              f"files={','.join(f['file_id'] for f in man.get('files', []))}")
    vs = latest_verdicts(n)
    if vs:
        print(f"{pad} verdicts: " + "  ".join(f"{e.get('file_id') or e.get('file')}={'OK' if e.get('correct') else 'WRONG'}" for e in vs))
    print(f"{pad} mode={level_mode(lv)} fast={'yes' if is_fast(lv) else 'no'} metric={lv.get('metric')} "
          f"threshold={lv.get('threshold')} sandbox={'yes' if lv.get('sandbox') else 'no'} accepted={lv.get('accepted_cand')}")
    return 0


# ---------------------------------------------------------------- mark (worker status file)

STATES = ("working", "candidate", "done", "blocked", "idle")


def cmd_mark(n: int, w: str, state: str, summary: str) -> int:
    if state not in STATES:
        raise OrchError(f"state must be one of {', '.join(STATES)}")
    p = level_dir(n) / "status" / f"{w}.json"
    data = {"worker": w, "level": n, "state": state, "summary": summary[:300], "updated": hms(), "ts": now_iso()}
    write_json(p, data)
    print(f"STATUS {w} l{n} {state} — {summary[:200]}")
    return 0


# ---------------------------------------------------------------- level show/set

def _coerce(v: str):
    if v.lower() in ("null", "none", ""):
        return None
    if v.lower() in ("true", "yes"):
        return True
    if v.lower() in ("false", "no"):
        return False
    try:
        return json.loads(v)
    except json.JSONDecodeError:
        return v


def cmd_level(n: int | None, sets: list[str], sync: bool) -> int:
    from ..config import current_level
    n = n if n is not None else current_level()
    if n is None:
        raise OrchError("no level yet")
    if sync:
        sync_level(n, verbose=True)
    if sets:
        upd = {}
        for s in sets:
            if "=" not in s:
                raise OrchError(f"--set expects key=value, got {s!r}")
            k, v = s.split("=", 1)
            upd[k.strip()] = _coerce(v.strip())
        if "mode" in upd and upd["mode"]:
            upd["mode"] = str(upd["mode"]).upper()
        update_level(n, **upd)
    lv = load_level(n)
    gi = game_level_info(n)
    print(json.dumps(lv, indent=2, ensure_ascii=False))
    if gi:
        print(f"game-info L{n}: optimization={gi.get('optimization')} sandbox={gi.get('sandbox')} "
              f"scoreDirection={gi.get('scoreDirection')} inputFiles={gi.get('inputFiles')} unscored={gi.get('unscoredFiles')}")
    return 0


def cmd_gameinfo() -> int:
    for ev in reversed(events.read(types=["game.info"])):
        print(f"game: {ev.get('game')}  (event seq {ev.get('seq')} at {ev.get('ts')})")
        for i, lvl in enumerate(ev.get("levels") or []):
            print(f"  L{lvl.get('n', i + 1)}: optimization={lvl.get('optimization')} sandbox={lvl.get('sandbox')} "
                  f"scoreDirection={lvl.get('scoreDirection')} files={lvl.get('inputFiles')} unscored={lvl.get('unscoredFiles')}")
        return 0
    gi = read_json(CAPTURE / "game-info.json")
    if gi:
        print(json.dumps(gi.get("levelsInfo", gi), indent=1)[:4000])
        return 0
    print("no game.info event and no run/capture/game-info.json yet (is the bridge attached to the game?)")
    return 1


# ---------------------------------------------------------------- export capture for workers

SENSITIVE = re.compile(r"auth|token|cookie|secret|session|signature|sig=|sas", re.I)


def cmd_export(n: int, grep: str | None, last: int) -> int:
    """Copy sanitized capture metadata + text bodies into levels/lN/protocol/ (workers may read that)."""
    net = CAPTURE / "net.jsonl"
    if not net.exists():
        raise OrchError(f"{rel(net)} does not exist (bridge not running?)")
    secrets = read_json(SECRETS, {}) or {}
    secret_vals = [str(v) for k, v in secrets.items() if isinstance(v, str) and len(v) > 12 and SENSITIVE.search(k)]
    P = level_dir(n) / "protocol"
    (P / "bodies").mkdir(parents=True, exist_ok=True)
    rows = []
    for line in net.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if grep and not re.search(grep, json.dumps(ev), re.I):
            continue
        rows.append(ev)
    rows = rows[-last:]

    def scrub(s: str) -> str:
        for v in secret_vals:
            s = s.replace(v, "<REDACTED>")
        s = re.sub(r"([?&](?:sig|se|sp|sv|sr|st|skoid|sktid|skt|ske|sks|skv)=)[^&\s\"']+", r"\1<REDACTED>", s)
        return re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1<REDACTED>", s)

    out_lines, copied = [], 0
    for ev in rows:
        clean = {k: v for k, v in ev.items() if not SENSITIVE.search(k) and "header" not in k.lower()}
        bp = ev.get("body_path") or ev.get("resp_body_path")
        if bp:
            src = Path(bp) if Path(bp).is_absolute() else (Path.cwd() / bp)
            if not src.exists():
                from ..config import ROOT
                src = ROOT / bp
            ct = str(ev.get("content_type") or "")
            if src.exists() and src.stat().st_size < 5_000_000 and re.search(r"json|text|csv|xml|html|javascript", ct + src.suffix):
                dst = P / "bodies" / src.name
                dst.write_text(scrub(src.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
                clean["body"] = rel(dst)
                copied += 1
            clean.pop("body_path", None)
        out_lines.append(scrub(json.dumps(clean, ensure_ascii=False)))
    write_atomic(P / "net.jsonl", "\n".join(out_lines) + "\n")
    print(f"{clock_tag(n)} export: {len(out_lines)} request(s), {copied} body file(s) → {rel(P)}/ (headers dropped, secrets scrubbed)")
    return 0


# ---------------------------------------------------------------- pilot

def dispatch_pilot(goal: str, n: int | None = None, cap: str | None = None, no_send: bool = False) -> tuple[str, str]:
    """Render prompts/pilot-task.md with the goal (+ the latest capability.fail as context) and nudge the pilot."""
    from ..config import RUN, current_level
    n = n if n is not None else current_level()
    fail = None
    for ev in events.read(types=["capability.fail"]):
        if cap is not None and ev.get("capability") == cap and (n is None or ev.get("level") in (None, n)):
            fail = ev  # only the capability this job is about (a read-only goal gets no unrelated failure)
    T = (level_dir(n) / "tasks") if n is not None and level_dir(n).is_dir() else (RUN / "pilot" / "tasks")
    T.mkdir(parents=True, exist_ok=True)
    pat = re.compile(r"^pilot\.(\d+)\.md$")
    K = max([int(m.group(1)) for p in T.glob("pilot.*.md") if (m := pat.match(p.name))], default=0) + 1
    ctx = {"GOAL": goal, "K": K, "TIME": hms(), "N": n if n is not None else "-",
           "L": rel(level_dir(n)) if n is not None else "levels/l<N>",
           "CAP": cap or (fail or {}).get("capability") or "(see goal)",
           "FAIL": json.dumps({k: v for k, v in (fail or {}).items() if k not in ("seq",)}, ensure_ascii=False)[:1500]
                   if fail else "(no capability.fail event recorded)",
           "DUE": (datetime.now() + timedelta(minutes=5)).strftime("%H:%M")}
    text = render(prompt_path("pilot-task.md").read_text(encoding="utf-8"), ctx)
    p = T / f"pilot.{K}.md"
    write_atomic(p, text.rstrip() + "\n")
    res = "not sent (--no-send)" if no_send else None
    if res is None:
        if not herdr.available():
            res = "not sent (herdr unavailable)"
        else:
            from .team import ensure_named
            try:
                herdr.prompt(ensure_named(PILOT) or PILOT, f"Pilot job {K}: read {rel(p)} and do it now.")
                res = "sent"
            except herdr.HerdrError as exc:
                res = f"FAILED: {exc}"
    if n is not None and level_dir(n).is_dir():
        _log(n, f"pilot {PILOT} {res} :: {goal[:200]}")
    events.emit("pilot.dispatched", goal=goal[:300], capability=ctx["CAP"], level=n, task=rel(p), result=res)
    return rel(p), res


def cmd_dispatch_pilot(goal: str, n: int | None, cap: str | None, no_send: bool) -> int:
    p, res = dispatch_pilot(goal, n, cap, no_send)
    print(f"pilot job → {p}: {res}")
    return 0 if not res.startswith("FAILED") else 1
