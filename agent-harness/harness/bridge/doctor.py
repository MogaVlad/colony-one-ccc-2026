"""`./ccc bridge doctor --web [--cap X]` and `--engine-diff` (docs/ADAPTIVE.md).

--web: read-only probe of every capability down the adapter chain (no clicks, uploads or
navigation). A capability with no passing layer emits `capability.fail`.
--engine-diff: pull the game engine bundle (assets/index-*.js) from the open game frame (or the
newest captured copy), extract API paths / postMessage types / response keys, and compare them with
docs/PLATFORM.md.

Other tools can call `await web_probe(browser, caps)` / `await engine_diff(browser)` directly.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from playwright.async_api import Browser

from . import adapters
from . import common as C
from .adapters.base import CAPS, Ctx, NotSupported
from .conn import frame_fetch, pick
from ..config import CAPTURE, ROOT


PRESTART_CAPS = ("enter", "auth")  # the only capabilities that can be checked before the start


async def contest_wait_reason(browser: Browser) -> str | None:
    """Why game capabilities cannot be probed yet: no game frame AND the contest is not RUNNING
    (GET /api/contests/<slug> from the portal page: status != RUNNING or gameBaseUrl empty; if that
    API does not answer, before contest.toml's start time). None = probe normally."""
    import re
    import time
    from datetime import datetime, timezone

    from .arm import RUNNING, _parse_time, contest_info, parse_contest
    from .auth import portal_page
    from ..config import cfg
    _, game = await pick(browser)
    if game is not None:
        return None
    page = await portal_page(browser)
    if page is not None and C.is_portal_url(page.url):
        m = re.search(r"/contests/([^/?#]+)", page.url)
        slug = m.group(1) if m else cfg()["contest"].get("slug")
        code, d = await contest_info(page, slug)
        if code == 200:
            info = parse_contest(d)
            if info["status"] in RUNNING and (info["game_base"] or not info["has_game_key"]):
                return None
            return (f"contest not started: {slug} status {info['status']}, "
                    f"gameBaseUrl {'set' if info['game_base'] else 'empty'}")
    start = _parse_time(cfg()["contest"].get("start_utc"))
    if start and time.time() < start:
        return f"contest not started: starts {datetime.fromtimestamp(start, timezone.utc).isoformat()}"
    return None


async def web_probe(browser: Browser, caps=None, level: int | None = None, emit: bool = True) -> list[dict]:
    """Probe each capability down the adapter chain. Before the start (no game frame, contest not
    RUNNING) only enter/auth are probed; game capabilities report WAIT and never emit capability.fail."""
    ctx = Ctx(browser)
    rows = []
    wait = await contest_wait_reason(browser)
    for cap in caps or CAPS:
        if wait and cap not in PRESTART_CAPS:
            rows.append({"capability": cap, "ok": True, "wait": True, "by": None, "tried": [],
                         "detail": f"WAIT ({wait})"})
            continue
        if wait and cap == "enter":  # before the start "entered" = on the portal; the game frame comes at T0
            page, _ = await pick(browser)
            ok = page is not None and C.is_portal_url(page.url)
            row = {"capability": cap, "ok": ok, "wait": True, "by": "portal" if ok else None,
                   "tried": [{"adapter": "portal", "ok": ok, "detail" if ok else "error":
                              f"portal {page.url if page else '-'}; game frame appears at the start ({wait})"}]}
            rows.append(row)
            if not ok and emit:
                C.emit_capability_fail(cap, level, "probe: no portal page before the start", row["tried"])
            continue
        tried, by = [], None
        for ad in adapters.chain():
            try:
                ok, detail = await asyncio.wait_for(ad.probe(ctx, cap, level), 45)
            except NotSupported:
                continue
            except Exception as exc:  # noqa: BLE001
                ok, detail = False, f"{type(exc).__name__}: {str(exc)[:200]}"
            tried.append({"adapter": ad.name, "ok": bool(ok), "error" if not ok else "detail": detail})
            if ok:
                by = ad.name
                break
        rows.append({"capability": cap, "ok": by is not None, "by": by, "tried": tried})
        if by is None and emit:
            C.emit_capability_fail(cap, level, "probe: " + "; ".join(f"{t['adapter']}: {t.get('error')}" for t in tried)
                                   or "no adapter can probe it", tried)
    return rows


def format_probe(rows: list[dict]) -> str:
    out = [f"{'capability':12s} {'result':6s} {'layer':12s} detail"]
    for r in rows:
        if r.get("wait") and not r["tried"]:
            out.append(f"{r['capability']:12s} {'WAIT':6s} {'-':12s} {r['detail']}"[:220])
            continue
        last = r["tried"][-1] if r["tried"] else {}
        detail = last.get("detail") or last.get("error") or "no adapter implements a probe"
        fails = [t for t in r["tried"] if not t["ok"]]
        pre = "".join(f"[{t['adapter']} failed: {t.get('error', '')[:60]}] " for t in fails) if r["ok"] else ""
        out.append(f"{r['capability']:12s} {'OK' if r['ok'] else 'FAIL':6s} {(r['by'] or '-'):12s} {pre}{detail}"[:220])
    return "\n".join(out)


# ---------------------------------------------------------------------------------------------
# engine diff

KEYS = ["levelsInfo", "optimization", "sandbox", "scoreDirection", "inputFiles", "unscoredFiles", "evaluation",
        "isCorrect", "fileMessage", "cases", "caseState", "caseMessage", "startLineNumber", "endLineNumberExcl",
        "cooldownSec", "gameScore", "passedAt", "passedFiles", "optimizationScore", "errorLineNumber", "maxSizeMb"]
PATH_RE = re.compile(r"""["'`](/(?:api|game)/[A-Za-z0-9_\-/${}.:?=&]*)""")
MSG_RE = re.compile(r"ccc:[a-z][a-z0-9-]+")


def _skeleton(p: str) -> str:
    p = re.sub(r"\$\{[^}]*\}|\{[^}]*\}", "*", p.split("?")[0])
    return p.rstrip("/")


def _static_prefix(p: str) -> str:
    return _skeleton(p).split("*")[0]


def expected_from_docs() -> dict:
    txt = (ROOT / "docs" / "PLATFORM.md").read_text(encoding="utf-8")
    paths = sorted({m for m in re.findall(r"`[A-Z]*\s*(/(?:api|game)/[^`\s]+)`", txt)} |
                   {m for m in re.findall(r"\|\s*(?:GET|POST|PUT|DELETE)\s*\|\s*`(/[^`]+)`", txt)})
    # portal endpoints never appear in the game engine bundle
    portal = ("/api/auth/", "/api/contests/", "/api/training/", "/api/game-token", "/api/editions", "/api/hall-of-fame")
    paths = [p for p in paths if "*" not in p and not p.startswith(portal)]
    return {"paths": paths, "messages": sorted(set(MSG_RE.findall(txt))),
            "keys": [k for k in KEYS if k in txt]}


async def _bundle(browser: Browser) -> tuple[str, str]:
    page, game = await pick(browser)
    if game is not None:
        srcs = await game.evaluate("() => [...document.scripts].map(s => s.src).filter(Boolean)")
        srcs = sorted(srcs, key=lambda u: (0 if re.search(r"/assets/index[-.]", u) else 1, u))
        texts = []
        for u in srcs[:6]:
            r = await frame_fetch(game, u, with_auth=False)
            if r.status == 200 and r.body:
                texts.append(r.body.decode("utf-8", "replace"))
        inline = await game.evaluate("() => [...document.scripts].filter(s => !s.src).map(s => s.textContent).join('\\n')")
        if texts or inline:
            return "\n".join(texts) + "\n" + inline, f"live game frame {game.url} ({len(srcs)} script(s))"
    cands = sorted((CAPTURE / "assets").glob("*index*.js"), key=lambda p: p.stat().st_mtime, reverse=True)
    if cands:
        return cands[0].read_text(encoding="utf-8", errors="replace"), f"captured {cands[0].name}"
    raise C.BridgeError("no game frame open and no captured engine bundle; open a training game first")


async def engine_diff(browser: Browser) -> dict:
    code, source = await _bundle(browser)
    exp = expected_from_docs()
    found = sorted({p for p in PATH_RE.findall(code)})
    found_sk = {_skeleton(p) for p in found}
    found_pre = {_static_prefix(p) for p in found}

    def present(doc_path: str) -> bool:
        sk, pre = _skeleton(doc_path), _static_prefix(doc_path)
        if sk in found_sk:
            return True
        return any(len(f) >= 6 and (pre.startswith(f) or f.startswith(pre)) for f in found_pre)

    doc_pre = [_static_prefix(p) for p in exp["paths"]]
    missing = [p for p in exp["paths"] if not present(p)]
    new = [p for p in found if not any(len(d) >= 6 and (_static_prefix(p).startswith(d) or d.startswith(_static_prefix(p)))
                                       for d in doc_pre) and not p.startswith("/api/dev")]
    msgs = sorted(set(MSG_RE.findall(code)))
    rep = {"source": source, "bundle_bytes": len(code),
           "paths_in_bundle": found, "docs_paths_missing_in_bundle": missing, "bundle_paths_not_in_docs": new,
           "messages_in_bundle": msgs, "docs_messages_missing": [m for m in exp["messages"] if m not in msgs],
           "new_messages": [m for m in msgs if m not in exp["messages"]],
           "keys_missing_in_bundle": [k for k in exp["keys"] if k not in code],
           "verdict": "SAME" if not missing and not new else "CHANGED"}
    CAPTURE.mkdir(parents=True, exist_ok=True)
    (CAPTURE / "engine-diff.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return rep


def format_diff(rep: dict) -> str:
    lines = [f"engine diff vs docs/PLATFORM.md: {rep['verdict']}  (bundle: {rep['source']}, {rep['bundle_bytes']} bytes)",
             f"  API paths in bundle: {len(rep['paths_in_bundle'])}"]
    for k, label in (("docs_paths_missing_in_bundle", "documented but NOT in bundle"),
                     ("bundle_paths_not_in_docs", "in bundle but NOT documented"),
                     ("docs_messages_missing", "documented postMessage types missing"),
                     ("new_messages", "new postMessage types"),
                     ("keys_missing_in_bundle", "documented response keys missing")):
        if rep[k]:
            lines.append(f"  {label}: {', '.join(rep[k])}")
    lines.append(f"  report: {C.rel(CAPTURE / 'engine-diff.json')}")
    return "\n".join(lines)
