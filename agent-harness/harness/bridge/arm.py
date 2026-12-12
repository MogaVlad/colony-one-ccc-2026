"""`./ccc contest arm`: T0 entry (docs/AUTONOMY.md).

Waits for the contest start (contest.toml start_utc, overridden by /api/contests/<slug> when it
says otherwise), keeps the login alive meanwhile, polls the contest until RUNNING with a
gameBaseUrl, opens /contests/<slug>/game in the contest browser, clears cookie banner and modals,
captures game-info, gets level 1 into levels/l1/raw/ and runs intake.
Events: contest.waiting (once), contest.running, plus the usual game.info / level.* ones.
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone

from playwright.async_api import Browser, Page

from . import actions
from . import auth as A
from . import common as C
from .conn import pick
from ..config import cfg

# codingcontest.org statuses (its status-pill code): UPCOMING · OPEN_REGISTRATION · RUNNING · STATS_FROZEN (the
# scoreboard freeze near the end: still running, label "Running") · FINISHED. The others are defensive aliases.
RUNNING = {"RUNNING", "STATS_FROZEN", "STARTED", "ONGOING", "ACTIVE", "IN_PROGRESS", "LIVE", "OPEN"}
ENDED = {"FINISHED", "ENDED", "CLOSED", "OVER", "COMPLETED"}


def api_flake_s() -> float:
    """How long /api/contests may fail (5xx, timeout) after it has answered 200 in this run before arm gives up on
    the API and opens the game page on time alone (review 2026-10-22: one 502 at T0 under load must not do that)."""
    try:
        return float(os.environ.get("CCC_ARM_API_FLAKE_S", "180"))
    except ValueError:
        return 180.0


def _parse_time(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e11 else float(v)
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
        except ValueError:
            return float(v) / 1000 if v.isdigit() and len(v) > 11 else None
    return None


def parse_contest(d) -> dict:
    """Normalise a /api/contests/<slug> body: {status, game_base, start, has_game_key}."""
    if not isinstance(d, dict):
        return {"status": None, "game_base": None, "start": None, "has_game_key": False}
    src = d.get("contest") if isinstance(d.get("contest"), dict) else d
    status = next((src.get(k) for k in ("status", "state", "contestStatus", "phase") if src.get(k)), None)
    gkeys = ("gameBaseUrl", "gameUrl", "gameBaseURL")
    game = next((src.get(k) for k in gkeys if src.get(k)), None)
    start = next((t for k in ("startTime", "startDate", "start", "startsAt", "startAt", "startMs", "startUtc",
                              "contestStartMs") if (t := _parse_time(src.get(k))) is not None), None)
    return {"status": str(status).upper() if status else None, "game_base": game, "start": start,
            "has_game_key": any(k in src for k in gkeys)}


async def contest_info(page: Page, slug: str) -> tuple[int, dict | None]:
    try:
        r = await asyncio.wait_for(page.evaluate("""async (u) => {
            try { const r = await fetch(u, {credentials: 'include', headers: {'Accept': 'application/json'}});
                  const t = await r.text(); let j = null; try { j = JSON.parse(t); } catch (e) {}
                  return [r.status, j]; } catch (e) { return [0, null]; } }""", f"/api/contests/{slug}"), 20)
        return int(r[0]), r[1]
    except Exception:  # noqa: BLE001
        return 0, None


def _fmt(sec: float) -> str:
    sec = int(max(0, sec))
    return f"{sec // 3600}h{sec % 3600 // 60:02d}m{sec % 60:02d}s"


async def _ensure_portal(browser: Browser, base: str, log) -> Page:
    page = await A.portal_page(browser)
    if page is None:
        page = await browser.contexts[0].new_page()
    if not C.is_portal_url(page.url):
        async with C.aaction_lock("open portal"):
            await page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
    return page


async def _ensure_login(browser: Browser, page: Page, log) -> bool:
    st, detail = await A.current_user(page)
    if st == 200:
        return True
    if st == 0:
        log(f"current-user unknown ({detail}); continuing")
        return True
    A.mark_lost("portal", f"contest arm: current-user {detail}")
    if not A.saved_credentials():
        log("LOGGED OUT and no run/login.json; waiting for a manual login")
        return False
    async with C.aaction_lock("contest arm login"):
        ok = await A.login(browser, reload_game=False, log=log)
    if ok:
        A.mark_ok("contest arm login")
    return ok


async def arm(browser: Browser, slug: str, *, at: float | None = None, now: bool = False,
              timeout_min: float = 60, log=print) -> int:
    base = cfg()["contest"].get("portal", "https://codingcontest.org").rstrip("/")
    capture_auth(browser)
    page = await _ensure_portal(browser, A.portal_base(None) if C.load_state().get("portal_base") else base, log)
    base = A.portal_base(page)
    start = at or _parse_time(cfg()["contest"].get("start_utc"))
    log(f"arming {slug} on {base}; configured start {datetime.fromtimestamp(start, timezone.utc).isoformat() if start else '?'}")
    await _ensure_login(browser, page, log)
    code, d = await contest_info(page, slug)
    api_seen = code == 200  # the API answered once: later failures are transient (load at T0), keep polling it
    info = parse_contest(d)
    log(f"/api/contests/{slug} → {code} status={info['status']} gameBaseUrl={'set' if info['game_base'] else 'empty'}")
    if info["start"] and (not start or abs(info["start"] - start) > 30) and not at:
        log(f"API start differs from contest.toml; using API start {datetime.fromtimestamp(info['start'], timezone.utc).isoformat()}")
        start = info["start"]
    C.events.emit("contest.waiting", slug=slug, start=datetime.fromtimestamp(start, timezone.utc).isoformat() if start else None,
                  status=info["status"])

    # 1. wait (keepalive every 4 min, refresh the contest every 5 min)
    last_keep = last_info = time.time()
    while not now and start and time.time() < start - 90:
        left = start - time.time()
        log(f"T-{_fmt(left)}")
        await asyncio.sleep(min(60, max(1, left - 90)))
        if time.time() - last_keep > A.keepalive_s():
            last_keep = time.time()
            page = await _ensure_portal(browser, base, log)
            await _ensure_login(browser, page, log)
        if time.time() - last_info > 300:
            last_info = time.time()
            code, d = await contest_info(page, slug)
            api_seen = api_seen or code == 200
            i2 = parse_contest(d)
            if i2["start"] and abs(i2["start"] - start) > 30 and not at:
                start = i2["start"]
                log(f"start moved to {datetime.fromtimestamp(start, timezone.utc).isoformat()}")
            if i2["status"] in RUNNING and (i2["game_base"] or not i2["has_game_key"]):
                break

    # 2. poll until RUNNING + gameBaseUrl (or, with no usable API, until the game page has a game frame)
    deadline = (start or time.time()) + timeout_min * 60
    t_last_log = 0.0
    api_ok = True
    fail_since, fails = None, 0
    while True:
        page = await _ensure_portal(browser, base, log)
        code, d = await contest_info(page, slug)
        if code == 401:
            await _ensure_login(browser, page, log)
            continue
        info = parse_contest(d)
        if code == 200 and info["status"] in ENDED:
            log(f"contest status {info['status']}: nothing to arm")
            return 1
        if code == 200 and info["status"] in RUNNING and (info["game_base"] or not info["has_game_key"]):
            break
        flaky = False
        if code == 200:
            api_seen, fail_since, fails = True, None, 0
        elif api_seen:
            fail_since, fails = fail_since or time.time(), fails + 1
            flaky = time.time() - fail_since < api_flake_s()
            if flaky and (fails == 1 or time.time() - t_last_log > 30):
                t_last_log = time.time()
                log(f"/api/contests → {code} (failing {time.time() - fail_since:.0f}s; it answered before): "
                    f"still waiting for RUNNING, giving up on the API after {api_flake_s():.0f}s")
        if (code != 200 or info["status"] is None) and not flaky:
            api_ok = False
            if not start or time.time() >= start:
                break  # unknown API: try the game page directly
        if time.time() - t_last_log > 30:
            t_last_log = time.time()
            log(f"waiting: /api/contests → {code} status={info['status']} gameBaseUrl={'set' if info['game_base'] else 'empty'}")
        if time.time() > deadline:
            log("timed out waiting for RUNNING")
            C.events.emit("bridge.error", detail="contest arm: timed out waiting for RUNNING")
            return 1
        await asyncio.sleep(min(15, 3 * 2 ** (fails - 1)) if flaky else 3)
    C.contest_running_epoch(slug)  # a new contest (or a rerun): level events dedupe from here on
    st0 = info.get("start") or start
    if st0:  # the platform's start: contest.penalty compares gameScore.timeMs with passedAt - start
        C.update_state(lambda s: s.setdefault("epoch", {}).update(contest_start=st0))
    C.events.emit("contest.running", slug=slug, game_base=info.get("game_base"), via="api" if api_ok else "time")
    log(f"contest RUNNING (gameBaseUrl {info.get('game_base') or '?'})")

    # 3. open the game page and wait for the game frame (adapter chain: engine2026 → generic)
    from . import adapters
    from .adapters.base import Ctx
    t_nav = time.time()
    ctx = Ctx(browser, log=log)
    try:
        # without the API we do not know whether the platform has flipped yet: wait longer for the game frame
        res, by = await adapters.run("enter", ctx, slug, base=base, level=1, patience_s=60 if api_ok else 300)
    except adapters.CapabilityFailed as exc:
        log(f"could not reach the game: {exc}")
        return 1
    log(f"game page up via {by}: {res.get('game') if isinstance(res, dict) else res}")

    # 4. auth token (the game's own first API calls carry it; the daemon or this listener saves it)
    for _ in range(40):
        sec = C.load_secrets()
        seen = _parse_time(sec.get("seen_at"))
        if (sec.get("authorization") or sec.get("postmessage_token")) and seen and seen >= t_nav - 1:
            break
        await asyncio.sleep(0.5)
    try:
        gi, by = await adapters.run("game_info", ctx, level=1)
        log(actions.format_game_info(gi))
    except adapters.CapabilityFailed as exc:
        log(f"no game-info: {exc}")

    # 5. level 1: the daemon does it when running (auto_download + intake); otherwise do it here
    C.emit_level_detected(1, "contest arm")
    if C.daemon_alive():
        log("bridge daemon running: waiting for its level 1 download")
        t0 = time.time()
        while time.time() - t0 < 60 and not actions._has_level_archive(1):
            await asyncio.sleep(0.5)
        if not actions._has_level_archive(1):
            log("daemon did not deliver the level 1 archive in 60s; downloading here")
            await _download_here(browser, log)
    else:
        await _download_here(browser, log)
    raw = C.level_dir(1) / "raw"
    log(f"levels/l1/raw: {sorted(p.name for p in raw.iterdir() if p.is_file()) if raw.exists() else []}")
    if not C.auto_intake():
        log("auto_intake off: run ./ccc intake 1")
        return 0
    ev = await _wait_event(lambda e: e["type"] == "level.ready" and e.get("level") == 1, 240, t_nav)
    log("level 1 ready" if ev else "no level.ready for level 1 yet (intake still running or failed)")
    return 0


def capture_auth(browser: Browser) -> None:
    """Save the game's Authorization / X-CCC-SLUG headers (same as the daemon does), so arm also
    works without the daemon."""
    def on_req(req):
        try:
            h = req.headers
            if h.get("authorization") and C.is_game_url(req.url) and "files." not in req.url:
                C.save_secrets(game_base=C.origin_of(req.url), authorization=h["authorization"], slug=h.get("x-ccc-slug"))
        except Exception:  # noqa: BLE001
            pass
    for ctx in browser.contexts:
        ctx.on("request", on_req)


async def _download_here(browser: Browser, log) -> None:
    new = []
    try:
        paths = await actions.download_level(browser, 1, announce=lambda n, ps: (C.emit_level_files(n, ps, "contest arm"),
                                                                                 new.extend(ps)), log=log)
    except Exception as exc:  # noqa: BLE001  (capability.fail already emitted)
        log(f"level 1 download failed: {exc}")
        return
    log(f"level 1 files: {[C.rel(p) for p in paths]}")
    if new and C.auto_intake():
        await asyncio.get_running_loop().run_in_executor(None, C.run_intake_blocking, 1)


async def _wait_event(pred, timeout: float, since_epoch: float) -> dict | None:
    t0 = time.time()
    while time.time() - t0 < timeout:
        for e in reversed(C.events.read(after=max(0, C.events.last_seq() - 500))):
            ts = _parse_time(e.get("ts"))
            if ts and ts >= since_epoch - 1 and pred(e):
                return e
        await asyncio.sleep(1)
    return None
