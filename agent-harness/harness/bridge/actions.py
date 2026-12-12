"""Active operations through the human's browser: download, submit, sandbox, game-info, clicks.

Shared by the CLI (`./ccc web ...`) and the recorder daemon (auto-download).
Every network request goes through `frame.evaluate(fetch)` or real UI actions in the game frame.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from playwright.async_api import Browser, Frame, Page

from . import common as C
from .conn import FetchResult, find_game_frame, frame_fetch, pick
from .downloads import wait_downloads
from ..config import LEVELS, ROOT, RUN

# Buttons we never click while looking for downloads (they upload, submit or open file dialogs).
NEVER_CLICK = re.compile(r"upload|submit|send|choose|browse|select file|delete|reset|logout|log out|leave|exit", re.I)
DOWNLOADISH = re.compile(r"download|\bzip\b|input files|level files|statement|\bpdf\b", re.I)


def _say(log, msg: str) -> None:
    (log or print)(msg)


# ---------------------------------------------------------------------------------------------
# UI helpers


async def close_modals(fr: Frame, log=None) -> int:
    """Close PrimeVue-style dialogs (the "How to Play" modal) so clicks reach the game."""
    closed = 0
    for _ in range(3):
        try:
            masks = fr.locator(".p-dialog-mask:visible, [role=dialog]:visible:not([aria-label*='ookie'])")
            if not await masks.count():
                break
            dlg = masks.first
            btn = dlg.get_by_role("button", name=re.compile(r"^\s*(close|got it|ok|okay|start|let's go|continue|×|✕)\s*$", re.I))
            if not await btn.count():
                btn = dlg.locator(".p-dialog-header-close, .p-dialog-close-button, [aria-label='Close'], [aria-label='close']")
            if await btn.count():
                await ui_click(btn.first, 3000)
            else:
                await fr.page.keyboard.press("Escape")
            closed += 1
            await asyncio.sleep(0.4)
        except Exception as exc:  # noqa: BLE001
            _say(log, f"(modal close: {exc})")
            break
    if closed:
        _say(log, f"closed {closed} modal(s)")
    return closed


COOKIE_BUTTON = re.compile(r"block third-party|reject|only (necessary|essential)|necessary only|decline", re.I)


async def dismiss_cookie_banner(page: Page, log=None) -> bool:
    """The portal's cookie dialog is a full-page mask that also blocks clicks into the game iframe."""
    try:
        dlg = page.get_by_role("dialog", name=re.compile("cookie", re.I))
        if not await dlg.count() or not await dlg.first.is_visible():
            return False
        btn = dlg.first.get_by_role("button", name=COOKIE_BUTTON)
        if not await btn.count():
            btn = dlg.first.get_by_role("button")
        await ui_click(btn.first, 3000)
        _say(log, "dismissed cookie banner")
        await asyncio.sleep(0.3)
        return True
    except Exception as exc:  # noqa: BLE001
        _say(log, f"(cookie banner: {exc})")
        return False


async def input_ok(page: Page) -> bool:
    """Does this tab receive CDP input? A virtual mouse move (not the real cursor). Background tabs of
    a headful browser get none; headless Chrome once dropped all input after a screenshot raced a
    navigation."""
    try:
        await page.evaluate("() => { window.__cccMv = 0; addEventListener('mousemove', () => { window.__cccMv++; }, {capture: true, once: true}); }")
        await page.mouse.move(3, 3)
        await page.mouse.move(5, 6)
        await asyncio.sleep(0.05)
        return bool(await page.evaluate("() => window.__cccMv"))
    except Exception:  # noqa: BLE001
        return True  # cannot tell: do not interfere


_DOM_CLICK_PAGES: set[int] = set()  # tabs that receive no CDP input: click through the DOM instead


async def ui_click(loc, timeout: float = 5000) -> None:
    """Click like a user when the tab takes input; otherwise dispatch a DOM click (works in a
    background tab and in a tab whose input pipeline is stuck)."""
    try:
        deaf = id(loc.page) in _DOM_CLICK_PAGES
    except Exception:  # noqa: BLE001
        deaf = False
    if deaf:
        await loc.dispatch_event("click", timeout=timeout)
    else:
        await loc.click(timeout=timeout)


async def prepare_ui(page: Page, fr: Frame, log=None) -> tuple[Page, Frame]:
    """Make the tab clickable and clear overlays: cookie banner on the portal, How-to-Play modal in the
    game. A tab without input is brought to the front; if it still gets none, later clicks are DOM
    clicks. Tabs are never reopened. Returns (page, frame)."""
    if not await input_ok(page):
        try:
            await page.bring_to_front()
            await asyncio.sleep(0.3)
        except Exception:  # noqa: BLE001
            pass
        if await input_ok(page):
            _DOM_CLICK_PAGES.discard(id(page))
            _say(log, "brought the game tab to the front (it was in the background)")
        else:
            if id(page) not in _DOM_CLICK_PAGES:
                _say(log, "the tab takes no mouse input: using DOM clicks")
            _DOM_CLICK_PAGES.add(id(page))
    else:
        _DOM_CLICK_PAGES.discard(id(page))
    await dismiss_cookie_banner(page, log)
    if fr is not None and fr != page.main_frame:
        await close_modals(fr, log)
    return page, fr


async def click_target(fr: Frame, target: str, timeout: float = 5000) -> str:
    """TARGET is visible text (button/link first, then any text) or css=SELECTOR."""
    if target.startswith("css="):
        loc = fr.locator(target[4:]).first
        await ui_click(loc, timeout)
        return f"clicked {target}"
    cands = [fr.get_by_role("button", name=target, exact=True), fr.get_by_role("link", name=target, exact=True),
             fr.get_by_role("tab", name=target, exact=True), fr.get_by_text(target, exact=True),
             fr.get_by_role("button", name=target), fr.get_by_role("link", name=target), fr.get_by_text(target)]
    for loc in cands:
        try:
            n = await loc.count()
        except Exception:  # noqa: BLE001
            continue
        for i in range(n):
            el = loc.nth(i)
            if await el.is_visible():
                await ui_click(el, timeout)
                return f"clicked {target!r} ({i + 1}/{n} match)"
    raise C.BridgeError(f"nothing visible matches {target!r}")


# ---------------------------------------------------------------------------------------------
# Download


def _cd_filename(headers: dict) -> str | None:
    cd = (headers or {}).get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    return unquote(m.group(1).strip()) if m else None


def _url_name(url: str) -> str:
    return unquote(Path(urlparse(url).path).name)


def _has_level_archive(n: int) -> bool:
    return C.has_level_archive(n)  # epoch-aware: an archive from an earlier contest does not count


def _signed_url(res: FetchResult) -> str | None:
    j = res.json()
    return j["url"] if isinstance(j, dict) and isinstance(j.get("url"), str) else None


def _python_get(url: str, timeout: float = 180) -> bytes | None:
    """Plain GET of a pre-signed public URL (SAS): no cookies, no auth headers, nothing spoofed."""
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout) as r:
            return r.read() if r.status == 200 else None
    except Exception:  # noqa: BLE001
        return None


async def fetch_signed(game: Frame, url: str, name: str, log, browser_download: bool = True) -> bytes | None:
    """Bytes of a signed file URL (files.codingcontest.org):
    1. in-frame fetch (works when the file host allows the game origin, e.g. the mock)
    2. a browser download via <a href=url download> in the game frame, as the game UI does (no CORS;
       caught by the CDP download tracker). Only for archives: a renderable file would navigate the frame
    3. a plain GET of the pre-signed URL from Python."""
    r = await frame_fetch(game, url, with_auth=False)
    if r.status == 200 and r.body:
        return r.body
    _say(log, f"  in-frame fetch of the signed URL failed (status={r.status} {r.get('error', '')}): CORS; "
              + ("browser download" if browser_download else "direct GET"))
    if browser_download:
        t0 = time.time()
        try:
            await game.evaluate("""([u, n]) => { const a = document.createElement('a'); a.href = u; a.download = n;
                a.rel = 'noopener'; a.style.display = 'none'; document.body.appendChild(a); a.click(); a.remove(); }""",
                                [url, name])
            want = _url_name(url)
            recs = await wait_downloads(t0, timeout=10, want=1, settle=0.3)  # blocked auto-downloads: fall through
            for rec in recs:
                if rec.get("path") and (Path(rec["path"]).name.startswith(Path(want).stem) or rec.get("suggested") in (want, name)):
                    data = Path(rec["path"]).read_bytes()
                    _say(log, f"  browser download of {want}: {len(data)} bytes")
                    return data
            _say(log, "  browser download did not arrive (no download tracker?)")
        except Exception as exc:  # noqa: BLE001
            _say(log, f"  browser download failed: {exc}")
    data = await asyncio.get_running_loop().run_in_executor(None, _python_get, url)
    if data:
        _say(log, f"  direct GET of the signed URL: {len(data)} bytes")
    return data


async def download_level(browser: Browser, n: int, *, announce, fallback: bool = True, inputs: bool = False,
                         ui_only: bool = False, log=None, game_origins=None) -> list[Path]:
    """Level N's files into levels/lN/raw/ through the adapter chain (engine2026 → generic).
    `announce(n, [new paths])` emits level.files (+ intake)."""
    from . import adapters
    from .adapters.base import Ctx
    ctx = Ctx(browser, log=log or print, announce=announce, game_origins=set(game_origins or ()),
              options={"inputs": inputs, "ui_only": ui_only, "no_ui": not fallback})
    res, _ = await adapters.run("download", ctx, n, level=n)
    return res


async def api_download(game: Frame, n: int, keep, log) -> bool:
    """Engine: in-frame GET /api/contestant/level/N/files → ZIP, or JSON {url} → signed file (fetch_signed)."""
    r = await frame_fetch(game, f"/api/contestant/level/{n}/files")
    _say(log, f"GET /api/contestant/level/{n}/files → {r.status} {r.ctype} {len(r.body)}B {r.get('error', '')}")
    if r.status == 200 and C._magic_ext(r.body[:8]) in (".zip", ".7z", ".pdf"):
        keep(_cd_filename(r.get("headers", {})) or f"level-{n}{C._magic_ext(r.body[:8])}", r.body)
        return True
    url = _signed_url(r) if r.status == 200 else None
    if url:
        name = _url_name(url) or f"level-{n}.zip"
        if C.level_from_name(name) not in (None, n):
            raise C.BridgeError(f"files endpoint for level {n} returned {name}")
        if not C.level_from_name(name):
            name = f"level-{n}{Path(name).suffix or '.zip'}"
        data = await fetch_signed(game, url, name, log)
        if data:
            keep(name if C._magic_ext(data[:8]) or Path(name).suffix else f"level-{n}.zip", data)
            return True
    return False


async def input_files(game: Frame, n: int, keep, log) -> int:
    """Engine: /api/contestant/level/N/input/<id> → {url} → file (in-frame fetch, else direct GET),
    for each game-info input id."""
    ids = next((L["inputFiles"] for L in C.level_infos() if L["n"] == n), [])
    got = 0
    for fid in ids:
        try:
            r = await frame_fetch(game, f"/api/contestant/level/{n}/input/{fid}")
            if r.status != 200:
                _say(log, f"  input {fid}: HTTP {r.status}")
                continue
            url = _signed_url(r)
            data = await fetch_signed(game, url, f"in_level-{n}_{fid}.txt", log, browser_download=False) if url \
                else (r.body if r.json() is None else None)
            if data:
                keep(f"in_level-{n}_{fid}.txt", data)
                got += 1
        except Exception as exc:  # noqa: BLE001
            _say(log, f"  input {fid} failed: {exc}")
    return got


def file_levels(p: Path) -> set[int]:
    """Level numbers a downloaded file proves: its name, and for archives the member names."""
    import zipfile
    out = set()
    if (n := C.level_from_name(p.name)):
        out.add(n)
    if p.suffix.lower() == ".zip":
        try:
            for m in zipfile.ZipFile(p).namelist():
                if (k := C.level_from_name(Path(m).name)):
                    out.add(k)
        except (zipfile.BadZipFile, OSError):
            pass
    return out


def verify_level_files(paths: list[Path], n: int, log) -> list[Path]:
    """Keep only files that prove they belong to level N; never report another level's files as N's."""
    good, wrong = [], []
    for p in paths:
        lv = file_levels(p)
        (good if n in lv else wrong).append((p, lv))
    for p, lv in wrong:
        _say(log, f"  {p.name} is not level {n} (levels in name/members: {sorted(lv) or 'none'}); ignored")
    return [p for p, _ in good]


async def collect_browser_downloads(t0: float, log, timeout: float = 90) -> list[Path]:
    """Level files that browser downloads (CDP-tracked by the daemon or this process) put into raw/."""
    recs = await wait_downloads(t0, timeout=timeout, want=1, settle=3)
    out = []
    for rec in recs:
        if rec.get("level_path"):
            p = Path(rec["level_path"])
            out.append(p)
            _say(log, f"  browser download → {C.rel(p)}" + ("" if rec.get("new") else " (already had)"))
    if not recs:
        _say(log, f"  no browser download completed within {timeout:.0f}s")
    return out


_SHOWN_LEVEL_JS = r"""() => {
  const t = (document.body && document.body.innerText) || '';
  const m = t.match(/(?:download|zip|files)\b[^\n\d]{0,25}?(?:level|stage|round)\s*(\d+)/i)
         || ((document.querySelector('[class*=picker-label], [class*=picker-trigger]') || {}).innerText || '').match(/(\d+)/);
  let viewing = null;
  for (const e of document.querySelectorAll('button, [role=tab], a, li')) {
    const txt = (e.innerText || '').trim();
    const mm = txt.match(/^(?:level|stage|round)?\s*(\d{1,2})$/i);
    if (!mm) continue;
    const c = String(e.className || '');
    if (/viewing|selected|current/i.test(c) || e.getAttribute('aria-selected') === 'true' || e.getAttribute('aria-current')
        || (/active/i.test(c) && !/inactive/i.test(c))) { viewing = +mm[1]; if (/viewing|selected/i.test(c)) break; }
  }
  return {download: m ? +m[1] : null, viewing};
}"""


async def shown_level(fr: Frame) -> int | None:
    """The level the game UI currently shows ("Download Level N", picker label, viewing tab)."""
    try:
        d = await fr.evaluate(_SHOWN_LEVEL_JS)
    except Exception:  # noqa: BLE001
        return None
    return d.get("download") or d.get("viewing")


async def select_level(fr: Frame, n: int, log) -> bool:
    """Make the game UI show level N: level boxes ("1".."6"), a level picker (trigger → "Level N"), or
    tabs "Level/Stage/Round N". Verifies afterwards. Clicks only inside the game frame."""
    if await shown_level(fr) == n:
        return True
    num = re.compile(rf"^\s*{n}\s*$")
    named = re.compile(rf"^\s*(level|stage|round|part|task|puzzle)\s*{n}\s*$", re.I)
    attempts = [
        lambda: fr.locator("button[class*=level-box], [class*=level-nav] button").filter(has_text=num),
        lambda: fr.locator("button.level-tab, [role=tab], [class*=level-tab]").filter(has_text=named),
        lambda: fr.get_by_role("button", name=named),
    ]
    for make in attempts:
        loc = make()
        try:
            for i in range(min(await loc.count(), 10)):
                el = loc.nth(i)
                if await el.is_visible():
                    await ui_click(el, 4000)
                    await asyncio.sleep(0.6)
                    if await shown_level(fr) == n:
                        _say(log, f"  selected level {n} in the game UI")
                        return True
        except Exception:  # noqa: BLE001
            continue
    # a dropdown picker: open it, then pick "Level N"
    try:
        trig = fr.locator("[class*=picker-trigger], [aria-haspopup=listbox], [aria-haspopup=menu]").first
        if await trig.count() and await trig.is_visible():
            await ui_click(trig, 3000)
            await asyncio.sleep(0.4)
            item = fr.locator("[class*=picker-item], [role=option], [role=menuitem]").filter(has_text=named).first
            if await item.count():
                await ui_click(item, 3000)
                await asyncio.sleep(0.6)
                if await shown_level(fr) == n:
                    _say(log, f"  selected level {n} via the level picker")
                    return True
    except Exception:  # noqa: BLE001
        pass
    _say(log, f"  could not make the game UI show level {n} (it shows {await shown_level(fr)})")
    return False


async def click_level_download(fr: Frame, n: int, log) -> int:
    """Engine UI: select level N, then click "Download Level N" (never another level's button)."""
    await select_level(fr, n, log)
    exact = re.compile(rf"download\s+level\s*{n}\b", re.I)
    loc = fr.get_by_role("button", name=exact)
    if not await loc.count():
        loc = fr.get_by_text(exact)
    for i in range(await loc.count()):
        el = loc.nth(i)
        if await el.is_visible():
            await ui_click(el, 5000)
            _say(log, f"  clicked 'Download Level {n}'")
            return 1
    return 0


_OFFSITE = re.compile(r"certificate|leaderboard|ranking|profile|account|settings|log ?out|sign ?out|help|faq|rules|"
                      r"privacy|imprint|terms|contact", re.I)


async def click_generic_download(fr: Frame, log, n: int | None = None, limit: int = 3) -> int:
    """Generic: inside the GAME FRAME only, click download-like controls: a[download], buttons, and links
    to files (zip/pdf/txt/csv/blob:/data:). Never links that leave the game (portal pages) and never
    controls that name another level."""
    if fr.parent_frame is None:
        raise C.BridgeError("refusing to click download controls outside the game frame")
    other_level = re.compile(r"\b(?:level|stage|round)\s*(\d+)\b", re.I)
    clicked = 0
    for sel in ("a[download]", "button", "[role=button]", "a[href]"):
        loc = fr.locator(sel)
        for i in range(min(await loc.count(), 200)):
            el = loc.nth(i)
            try:
                txt = (await el.inner_text(timeout=1000)).strip()
                if sel != "a[download]" and (not DOWNLOADISH.search(txt) or NEVER_CLICK.search(txt)):
                    continue
                if _OFFSITE.search(txt):
                    continue
                if n is not None and (m := other_level.search(txt)) and int(m.group(1)) != n:
                    continue  # "Download Level 2" when level 4 is wanted
                if sel == "a[href]":
                    href = (await el.get_attribute("href")) or ""
                    if not re.search(r"(\.(zip|pdf|txt|csv|tsv|json|7z)(\?|$))|^(blob|data):", href, re.I):
                        continue  # a navigation link, not a file
                if not await el.is_visible():
                    continue
                await ui_click(el, 5000)
                clicked += 1
                _say(log, f"  clicked {sel} {txt[:60]!r}")
                await asyncio.sleep(0.5)
            except Exception:  # noqa: BLE001
                continue
            if clicked >= limit:
                return clicked
    return clicked


# ---------------------------------------------------------------------------------------------
# Submit


def resolve_path(p: str, n: int) -> Path:
    q = Path(p)
    if q.is_absolute() and q.exists():
        return q
    for base in (Path.cwd(), ROOT, LEVELS.parent, C.level_dir(n) / "submit"):
        if (base / q).exists():
            return (base / q).resolve()
    if (C.level_dir(n) / "submit" / q.name).exists():
        return (C.level_dir(n) / "submit" / q.name).resolve()
    raise C.BridgeError(f"file not found: {p}")


def plan_files(n: int, files: list[str], manifest: bool, file_id: str | None, force: bool) -> list[tuple[Path, str]]:
    """[(path, file_id)] from --manifest, --file-id, level.json upload map, or out_level-N_<id>.txt names."""
    plan: list[tuple[Path, str]] = []
    if manifest:
        mp = C.level_dir(n) / "submit" / "MANIFEST.json"
        m = C.read_json(mp)
        if not m:
            raise C.BridgeError(f"cannot read {mp}")
        if not m.get("gate_pass") and not force:
            raise C.BridgeError(f"{C.rel(mp)}: gate_pass is not true (cand={m.get('cand')}); use --force to override")
        for f in m.get("files", []):
            plan.append((resolve_path(f["path"], n), f.get("file_id") or C.file_id_from_name(f["path"])))
    upload = (C.read_json(C.level_dir(n) / "level.json", {}) or {}).get("upload") or {}
    by_out = {v.get("name"): v.get("file_id") for v in upload.values() if isinstance(v, dict)}
    for f in files:
        p = resolve_path(f, n)
        fid = file_id or by_out.get(p.name) or C.file_id_from_name(p.name)
        if not fid:
            raise C.BridgeError(f"cannot tell the file id of {p.name}; use --file-id")
        plan.append((p, fid))
    if file_id and len(files) > 1:
        raise C.BridgeError("--file-id only makes sense with a single file")
    if not plan:
        raise C.BridgeError("nothing to submit (give FILES or --manifest)")
    for p, fid in plan:
        m = re.match(r"out_level-(\d+)_", p.name)
        if m and int(m.group(1)) != n:
            raise C.BridgeError(f"{p.name} looks like level {m.group(1)}, not {n}")
    return plan


async def _wait_cooldowns(n: int, plan, log) -> None:
    left = C.rate_limited_left()
    if left > 0:  # the platform said slow down: no submit at all until the back-off ends (autopilot holds)
        raise C.BridgeError(f"submits rate-limited by the platform for {left:.0f} s more (submit.rate_limited)")
    for _, fid in plan:
        left = C.cooldown_left(n, fid)
        if left > 0:
            _say(log, f"cooldown for {n}-{fid}: waiting {left:.1f}s")
            await asyncio.sleep(left + 0.3)
        slot = C.submit_slot_wait()
        if slot > 0:
            _say(log, f"submit cap ({C._policy_num('max_submits_per_min', 20):g}/min): waiting {slot:.1f}s for {n}-{fid}")
            await asyncio.sleep(slot)
        C.note_submit()


def _sha(path) -> str | None:
    try:
        return C.file_sha256(Path(path))
    except (OSError, TypeError):
        return None


def _record(n, fid, path, status, body, source, log) -> dict:
    if status == 200 and isinstance(body, dict):
        p = C.record_verdict(n, fid, body, file=C.rel(path), status=status, source=source, sha=_sha(path))
    else:
        msg = body.get("error") or body.get("message") if isinstance(body, dict) else str(body)[:300]
        if status == 413:
            msg = f"file too large (maxSizeMb={body.get('maxSizeMb') if isinstance(body, dict) else '?'})"
        if C.is_rate_limit(status, body, msg):
            C.note_rate_limit(n, fid, status, str(msg))
        p = dict(level=n, file=C.rel(path), file_id=fid, correct=None, score=None, message=f"HTTP {status}: {msg}",
                 cooldown_s=(body or {}).get("cooldownSec") if isinstance(body, dict) else None, cases=[],
                 n_cases=0, n_failed=0, error=True, source=source)
        C.events.emit("submit.result", **p)
    _say(log, C.format_verdict(p))
    return p


async def submit_api(browser: Browser, n: int, plan, log=None) -> list[dict]:
    """In-frame fetch POST /api/contestant/submit-N-ID (multipart `solution`)."""
    _, game = await pick(browser)
    if game is None:
        raise C.BridgeError("no game frame found")
    await _wait_cooldowns(n, plan, log)
    async with C.aaction_lock("submit api"):
        return await _submit_api_locked(game, n, plan, log)


async def _submit_api_locked(game, n: int, plan, log) -> list[dict]:
    results = []
    for path, fid in plan:
        data = path.read_bytes()
        C.mark_own_submit(n, fid, True)
        try:
            C.events.emit("submit.sent", level=n, file=C.rel(path), file_id=fid, via="api", sha256=_sha(path))
            for attempt in range(2):
                r = await frame_fetch(game, f"/api/contestant/submit-{n}-{fid}", method="POST",
                                      upload={"field": "solution", "filename": f"out_level-{n}_{fid}.txt",
                                              "type": "text/plain"}, upload_data=data)
                body = r.json() if r.body else None
                if r.status == 429 and attempt == 0:
                    cd = float((body or {}).get("cooldownSec") or r.get("headers", {}).get("retry-after") or 5)
                    _say(log, f"{n}-{fid}: 429 cooldown {cd}s, waiting once")
                    C.set_cooldown(n, fid, cd)
                    await asyncio.sleep(cd + 0.5)
                    continue
                break
            if r.status == 0:
                body = {"error": r.get("error")}
            results.append(_record(n, fid, path, r.status, body if body is not None else r.body[:300].decode("utf-8", "replace"),
                                   "cli-api", log))
        finally:
            C.mark_own_submit(n, fid, False)
    return results


def ui_slot_ok(n: int, fid: str) -> bool:
    """The engine's file input assigns a file to a case by the LAST number in its filename (PLATFORM.md); Birds ids
    lead with that number (0-example, 1-a, 1-main). An id without one (a, b) or with a later number (2-b10) would land
    in another slot, so such ids go through the submit API instead."""
    lead = re.match(r"(\d+)", fid)
    nums = re.findall(r"\d+", f"out_level-{n}_{fid}.txt")
    return bool(lead and nums and int(nums[-1]) == int(lead.group(1)))


async def _file_input(game: Frame):
    for sel in ("input[type=file][multiple]", "input[type=file]"):
        loc = game.locator(sel)
        if await loc.count():
            return loc, await loc.count()
    return None, 0


async def submit_ui(browser: Browser, n: int, plan, log=None, timeout: float = 90, generic: bool = False,
                    game_origins=None) -> list[dict]:
    """Main path on the real platform: set_input_files on the game's (multiple) file input with files
    named out_level-N_<id>.txt; the game auto-assigns and auto-submits each. Verdicts are the
    submit-N-<id> JSON responses. If nothing is sent within 6 s, click the nearest submit buttons.
    generic=True: any POST from the game whose JSON looks like a verdict counts (files in order)."""
    page, game = await pick(browser, game_origins)
    if game is None:
        raise C.BridgeError("no game frame found")
    if generic and len(plan) > 1:
        loc, _ = await _file_input(game)
        if loc is not None and await loc.first.get_attribute("multiple") is None:
            out = []
            for item in plan:  # single-file input: one at a time
                out += await submit_ui(browser, n, [item], log, timeout, generic, game_origins)
            return out
    await _wait_cooldowns(n, plan, log)
    lock = C.aaction_lock("submit ui")
    await lock.__aenter__()  # held for the UI interaction only, released before waiting for verdicts
    locked_ui = True
    try:
        page, game = await prepare_ui(page, game, log)
        if not generic:
            page, game = await ensure_level_tab(browser, page, game, n, log, game_origins)
    except BaseException:
        await lock.__aexit__(None, None, None)
        raise
    stage = C.RUN / "submit-staging" / C.stamp()
    stage.mkdir(parents=True, exist_ok=True)
    staged = []
    for path, fid in plan:
        dst = stage / f"out_level-{n}_{fid}.txt"
        shutil.copyfile(path, dst)
        staged.append((path, fid, dst))

    pending = {fid: (path, dst) for path, fid, dst in staged}
    results: dict[str, dict] = {}
    retry: list[str] = []
    resp_q: asyncio.Queue = asyncio.Queue()
    pat = re.compile(rf"submit-{n}-([^/?#]+)")
    any_level = re.compile(r"submit-(\d+)-([^/?#]+)")

    game_origin = C.origin_of(game.url)

    seen: set[str] = set()  # file ids whose submit request went out (by URL)

    def on_response(resp):
        if resp.request.method != "POST":
            return
        if any_level.search(resp.url) or (generic and C.origin_of(resp.url) == game_origin):
            mm = any_level.search(resp.url)
            if mm:
                seen.add(unquote(mm.group(2)))
            resp_q.put_nowait(resp)

    page.on("response", on_response)
    loc, count = await _file_input(game)
    if not loc:
        page.remove_listener("response", on_response)
        await lock.__aexit__(None, None, None)
        raise C.BridgeError("no input[type=file] in the game frame; try --api")
    for _, fid, _ in staged:
        C.mark_own_submit(n, fid, True)
        C.events.emit("submit.sent", level=n, file=C.rel(pending[fid][0]), file_id=fid, via="ui",
                      sha256=_sha(pending[fid][0]))
    try:
        dom_before = await game.evaluate("() => document.body.innerText")
        slot_before = await _slot_texts(game, list(pending))
        await _open_details(game)
        multiple = await loc.first.get_attribute("multiple") is not None
        if multiple or count == 1:
            files = [str(d) for _, _, d in staged]
            if not multiple and len(files) > 1:
                raise C.BridgeError("the single file input does not take multiple files; submit one at a time or use --api")
            await loc.first.set_input_files(files)
            _say(log, f"set_input_files({', '.join(Path(f).name for f in files)})")
            if not multiple:
                await _click_slot_submit(game, loc.first, staged[0][1], seen, log)
        else:
            await _per_file_inputs(game, loc, count, staged, log, seen)
        await lock.__aexit__(None, None, None)
        locked_ui = False
        t_sent = time.time()
        deadline = t_sent + timeout
        clicked_submit = False
        while pending and time.time() < deadline:
            try:
                resp = await asyncio.wait_for(resp_q.get(), 0.5)
            except asyncio.TimeoutError:
                # the UI may show the verdict without any recognisable network answer: read each slot
                for fid, (correct, msg) in (await _dom_verdicts(game, list(pending), slot_before)).items():
                    if fid in pending and resp_q.empty():
                        path, _ = pending.pop(fid)
                        _say(log, f"{n}-{fid}: verdict from the page: {msg[:120]}")
                        body = {"evaluation": {"isCorrect": correct, "fileMessage": msg, "cases": []}, "_format": "dom"}
                        results[fid] = _record(n, fid, path, 200, body, "dom", log)
                if pending and not clicked_submit and time.time() > t_sent + 6 and len(results) == 0 and not seen:
                    clicked_submit = True
                    async with C.aaction_lock("submit ui click", wait_s=10):
                        await _click_submit_buttons(game, log)
                continue
            if os.environ.get("CCC_BRIDGE_IGNORE_NET_VERDICTS") == "1":  # tests: force the DOM path
                continue
            m = pat.search(resp.url)
            try:
                body = await resp.json()
            except Exception:  # noqa: BLE001
                raw = (await resp.body()).decode("utf-8", "replace")
                body = C.parse_html_verdict(raw) or raw[:300]  # HTML/text verdicts (unknown engines)
            wrong = any_level.search(resp.url)
            if not m and wrong and int(wrong.group(1)) != n:
                fid = unquote(wrong.group(2))
                if fid in pending:  # the game UI showed another level: our file went to level M
                    path, _ = pending.pop(fid)
                    msg = f"WRONG LEVEL: the game UI submitted {path.name} to level {wrong.group(1)}, not {n}"
                    _say(log, msg)
                    p = dict(level=n, file=C.rel(path), file_id=fid, correct=None, score=None, message=msg, cooldown_s=None,
                             cases=[], n_cases=0, n_failed=0, error=True, source="cli-ui", retry_api=True)
                    C.events.emit("submit.result", **p)
                    results[fid] = p
                continue
            if m:
                fid = unquote(m.group(1))
            elif generic and isinstance(body, dict) and C.looks_like_verdict(body) and pending:
                fid = next(iter(pending))  # unknown URL scheme: verdicts arrive in upload order
            else:
                continue
            if fid not in pending:
                continue
            path, dst = pending[fid]
            if isinstance(body, dict) and body.get("_format") == "html" and body["evaluation"].get("isCorrect") is None \
                    and body.get("cooldownSec"):
                resp_status = 429  # an HTML "slow down" fragment
            else:
                resp_status = resp.status
            if resp_status == 429 and fid not in retry:
                cd = float((body or {}).get("cooldownSec") or 5) if isinstance(body, dict) else 5.0
                _say(log, f"{n}-{fid}: 429 cooldown {cd}s; resubmitting once after it")
                C.set_cooldown(n, fid, cd)
                retry.append(fid)
                await asyncio.sleep(cd + 0.5)
                seen.discard(fid)
                async with C.aaction_lock("submit ui retry", wait_s=30):
                    if multiple or count == 1:
                        await loc.first.set_input_files([str(dst)])
                        if not multiple:
                            await _click_slot_submit(game, loc.first, fid, seen, log)
                    else:
                        await _per_file_inputs(game, loc, count, [(path, fid, dst)], log, seen)
                deadline = max(deadline, time.time() + 30)
                continue
            results[fid] = _record(n, fid, path, resp.status, body, "generic-ui" if generic else "cli-ui", log)
            pending.pop(fid)
        if pending:
            await asyncio.sleep(1.5)
            dom_after = await game.evaluate("() => document.body.innerText")
            before = set(dom_before.splitlines())
            diff = [ln for ln in dom_after.splitlines() if ln.strip() and ln not in before]
            msg = " | ".join(diff)[:1500] or "(no visible change)"
            for fid, (path, _) in pending.items():
                _say(log, f"{n}-{fid}: no submit response seen within {timeout:.0f}s. DOM change: {msg}")
                # retry_api: the game never sent a submit request for this file (e.g. it put the file in another
                # slot), so an API upload is the first real one; when it did send one, only the verdict is missing
                p = dict(level=n, file=C.rel(path), file_id=fid, correct=None, score=None, message=f"no API verdict; DOM: {msg}",
                         cooldown_s=None, cases=[], n_cases=0, n_failed=0, error=True, source="cli-ui",
                         retry_api=fid not in seen)
                C.events.emit("submit.result", **p)
                results[fid] = p
        await _ui_level_passed(game, n)
    finally:
        if locked_ui:
            await lock.__aexit__(None, None, None)
        page.remove_listener("response", on_response)
        for _, fid, _ in staged:
            C.mark_own_submit(n, fid, False)
    return list(results.values())


_SLOT_TEXT_JS = """(fids) => {
  const out = {};
  const esc = (v) => (window.CSS && CSS.escape) ? CSS.escape(v) : v;
  for (const fid of fids) {
    let el = document.querySelector(`[data-slot="${esc(fid)}"], [data-file-id="${esc(fid)}"]:not(.verdict), [data-file="${esc(fid)}"]:not(.result)`);
    if (!el) {
      const word = /[A-Za-z0-9-]/;
      const hasTok = (t) => { let i = t.indexOf(fid);
        while (i >= 0) { if (!word.test(t[i - 1] || ' ') && !word.test(t[i + fid.length] || ' ')) return true; i = t.indexOf(fid, i + 1); }
        return false; };
      const cands = [...document.querySelectorAll('li, tr, [class*=slot], [class*=row], [class*=file], div')]
        .filter(e => { const t = e.innerText || ''; return t.length < 800 && hasTok(t); });
      cands.sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);
      el = cands[0];
    }
    out[fid] = el ? (el.innerText || '').trim().slice(0, 800) : null;
  }
  return out;
}"""
_FINAL_OK = re.compile(r"\b(accepted|correct|passed|solved|success)\b", re.I)
_FINAL_BAD = re.compile(r"\b(rejected|incorrect|not correct|wrong|failed|error)\b", re.I)
_TRANSIENT = re.compile(r"(checking|evaluating|uploading|submitting|pending|queued|in progress|wait\s*\d|cooldown|slow down)", re.I)


async def _slot_texts(game: Frame, fids: list[str]) -> dict:
    try:
        return await asyncio.wait_for(game.evaluate(_SLOT_TEXT_JS, fids), 5)
    except Exception:  # noqa: BLE001
        return {}


async def _dom_verdicts(game: Frame, fids: list[str], before: dict) -> dict:
    """{fid: (correct, message)} for slots whose text changed to a final verdict since the upload."""
    out = {}
    now = await _slot_texts(game, fids)
    for fid in fids:
        t, b = now.get(fid), before.get(fid)
        if not t or t == b:
            continue
        bad, ok = _FINAL_BAD.search(t), _FINAL_OK.search(t)
        if not bad and not ok:
            continue
        if _TRANSIENT.search(t) and not (bad or ok):
            continue
        line = next((ln.strip() for ln in t.splitlines() if _FINAL_BAD.search(ln) or _FINAL_OK.search(ln)), t)
        out[fid] = (False if bad else True, line[:300] if len(line) > 3 else t[:300])
    return out


_PASSED_RE = re.compile(r"\b(?:level|stage|round)\s*(\d{1,2})\s*(?:is\s*)?(?:passed|cleared|completed?|solved)\b", re.I)


async def _ui_level_passed(game: Frame, n: int) -> None:
    """The page itself says the level is done ("Level N passed!", "Stage N cleared"): level.passed."""
    try:
        text = await asyncio.wait_for(game.evaluate("() => document.body ? document.body.innerText : ''"), 5)
    except Exception:  # noqa: BLE001
        return
    for m in _PASSED_RE.finditer(text or ""):
        if int(m.group(1)) == n:
            C.emit_level_passed(n, f"UI: {m.group(0)}")
            return


async def ensure_level_tab(browser: Browser, page: Page, game: Frame, n: int, log, game_origins=None):
    """The game submits to the level it shows. Select level N (level boxes, picker, tabs); when that is
    impossible (UI not refreshed after API submits), reload the game page once and try again."""
    for attempt in range(2):
        if await select_level(game, n, log):
            return page, game
        if attempt == 0:
            _say(log, f"level {n} not selectable: reloading the game page")
            await page.reload(wait_until="domcontentloaded")
            for _ in range(30):
                await asyncio.sleep(0.5)
                page2, game2 = await pick(browser, game_origins)
                if game2 is not None and not game2.is_detached():
                    try:
                        if await game2.locator("input[type=file]").count():
                            page, game = page2, game2
                            break
                    except Exception:  # noqa: BLE001
                        continue
            page, game = await prepare_ui(page, game, log)
    _say(log, f"WARNING: could not select level {n}; the game will use the level it shows ({await shown_level(game)})")
    return page, game


_SLOT_CTX_JS = """(el) => { const box = el.closest('[data-slot], [data-file-id], [data-file], form, li, tr, .card, section, div') || el;
    return [el.name, el.id, el.getAttribute('data-file-id') || '', box.getAttribute('data-slot') || '',
            box.getAttribute('data-file-id') || '', box.getAttribute('data-file') || '', box.innerText || ''].join(' '); }"""


async def _open_details(game: Frame) -> None:
    """Controls hidden in closed <details> are not clickable; open them (harmless UI state)."""
    try:
        await game.evaluate("() => document.querySelectorAll('details:not([open])').forEach(d => { d.open = true; })")
    except Exception:  # noqa: BLE001
        pass


async def _click_slot_submit(game: Frame, inp, fid: str, seen: set, log, wait_s: float = 1.0) -> None:
    """If choosing the file did not send it, click the submit-like button of the input's own slot."""
    t0 = time.time()
    while time.time() - t0 < wait_s:
        if fid in seen:
            return
        await asyncio.sleep(0.2)
    key = f"ccc{int(time.time() * 1000) % 10**9}"
    found = await inp.evaluate("""(el, key) => {
        const re = /submit|evaluate|upload|send|check|grade|run/i;
        for (let box = el.parentElement; box && box !== document.body; box = box.parentElement) {
            const btns = [...box.querySelectorAll('button, input[type=submit], [role=button]')]
                .filter(b => re.test(b.innerText || b.value || b.getAttribute('aria-label') || '') && !b.disabled);
            if (btns.length) { btns[0].setAttribute('data-ccc-click', key); return (btns[0].innerText || btns[0].value || '').trim(); }
        }
        return null; }""", key)
    if found is None:
        return
    btn = game.locator(f"[data-ccc-click='{key}']").first
    try:
        await btn.scroll_into_view_if_needed(timeout=2000)
        await ui_click(btn, 4000)
        _say(log, f"clicked {found!r} for {fid}")
    except Exception as exc:  # noqa: BLE001
        _say(log, f"(slot button for {fid}: {str(exc).splitlines()[0][:120]})")
    finally:
        # never wait on the marked element: the UI may already have re-rendered the slot
        try:
            await game.evaluate("(k) => document.querySelectorAll(`[data-ccc-click='${k}']`)"
                                ".forEach(b => b.removeAttribute('data-ccc-click'))", key)
        except Exception:  # noqa: BLE001
            pass


async def _per_file_inputs(game: Frame, loc, count: int, staged, log, seen: set | None = None) -> None:
    """Several single-file inputs (one slot per file id): match each to its file id by the slot's
    data attributes / text, choose the file, and click the slot's own submit button if needed."""
    ctx = []
    for i in range(count):
        ctx.append(await loc.nth(i).evaluate(_SLOT_CTX_JS))
    for path, fid, dst in staged:
        exact = [i for i, c in enumerate(ctx) if re.search(rf"(^|\s){re.escape(fid)}(\s|$)", c)]
        idx = exact[0] if exact else next((i for i, c in enumerate(ctx) if fid in c), None)
        if idx is None:
            raise C.BridgeError(f"cannot match a file input to id {fid}; use --api")
        await loc.nth(idx).set_input_files(str(dst))
        _say(log, f"set_input_files[{idx}] {dst.name}")
        await _click_slot_submit(game, loc.nth(idx), fid, seen if seen is not None else set(), log)


async def _click_submit_buttons(game: Frame, log) -> None:
    loc = game.get_by_role("button", name=re.compile(r"submit|upload|evaluate|send", re.I))
    for i in range(min(await loc.count(), 10)):
        el = loc.nth(i)
        try:
            if await el.is_visible() and await el.is_enabled():
                await ui_click(el, 3000)
                _say(log, f"clicked submit button {i}")
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------------------------
# game-info, sandbox


async def fetch_game_info(browser: Browser, log=None) -> dict | None:
    _, game = await pick(browser)
    if game is None:
        raise C.BridgeError("no game frame found")
    r = await frame_fetch(game, "/game/game-info")
    j = r.json()
    if r.status != 200 or not C.is_game_info(j):
        _say(log, f"GET /game/game-info → {r.status} {r.ctype} {r.body[:200]!r}")
        return None
    C.handle_game_info(j, source="web game-info")
    return j


def format_game_info(gi: dict) -> str:
    lines = [f"{gi.get('name')} ({gi.get('id')}), {(gi.get('levelsInfo') or {}).get('count')} levels"]
    for L in C.level_infos(gi):
        lines.append(f"  L{L['n']}: optimization={L['optimization']} sandbox={L['sandbox']} "
                     f"dir={L['scoreDirection']} files={','.join(L['inputFiles'])} unscored={','.join(L['unscoredFiles'])}")
    return "\n".join(lines)


async def fetch_sandbox(browser: Browser, n: int, log=None) -> Path | None:
    _, game = await pick(browser)
    if game is None:
        raise C.BridgeError("no game frame found")
    r = await frame_fetch(game, f"/api/contestant/level/{n}/sandbox")
    _say(log, f"GET /api/contestant/level/{n}/sandbox → {r.status} {r.ctype} {len(r.body)}B {r.get('error', '')}")
    if r.status != 200 or not r.body:
        return None
    body = r.body
    j = r.json()
    if isinstance(j, dict) and isinstance(j.get("url"), str):
        r2 = await frame_fetch(game, j["url"], with_auth=False)
        body = r2.body if r2.status == 200 else b""
    if not body:
        return None
    raw = C.level_dir(n) / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    p = raw / "sandbox.html"
    if p.exists() and p.read_bytes() != body:
        p.rename(raw / f"sandbox-{C.stamp()}.html")
    p.write_bytes(body)
    _say(log, f"saved {C.rel(p)}")
    return p


SANDBOX_ORIGIN = "http://ccc-sandbox.local"
_HOST_HTML = """<!doctype html><html><head><meta charset="utf-8"><style>html,body{margin:0;background:#fff}
iframe{width:900px;height:900px;border:0;display:block}</style></head><body><iframe id="sb"></iframe></body></html>"""


async def sandbox_render(n: int, input_path: Path, solution_path: Path, out: Path | None, *,
                         html_path: Path | None = None, feedback: dict | None = None, wait_s: float = 2.0,
                         width: int = 900, log=None) -> Path:
    """Load the level's sandbox HTML in our OWN headless Chromium (never the human's browser), post
    {input, solution, feedback} after ccc:sandbox-ready (as the game does), screenshot it."""
    from playwright.async_api import async_playwright

    html_path = html_path or (C.level_dir(n) / "raw" / "sandbox.html")
    if not html_path.exists():
        raise C.BridgeError(f"{html_path} missing; run ./ccc web sandbox {n} first")
    html = html_path.read_text(encoding="utf-8", errors="replace")
    inp = input_path.read_text(encoding="utf-8", errors="replace")
    sol = solution_path.read_text(encoding="utf-8", errors="replace")
    if out is None:
        out = C.level_dir(n) / "raw" / "sandbox-renders" / f"{solution_path.stem}-{C.stamp()}.png"
    out.parent.mkdir(parents=True, exist_ok=True)
    msgs: list = []
    console: list = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": width + 40, "height": 1000})
            page.on("console", lambda m: console.append(f"[{m.type}] {m.text}"))
            await page.expose_function("__cccMsg", lambda m: msgs.append(m))
            # A real (routed) origin for the host page: a blob:null iframe posting to an
            # about:blank parent crashes headless Chromium, and the game also uses an origin-bound blob.
            host = _HOST_HTML.replace("900px", f"{width}px")

            async def route(r):
                if r.request.url.rstrip("/") == SANDBOX_ORIGIN:
                    await r.fulfill(status=200, content_type="text/html", body=host)
                else:
                    await r.fulfill(status=404, content_type="text/plain", body="not available offline")
            await page.route(f"{SANDBOX_ORIGIN}/**", route)
            await page.goto(SANDBOX_ORIGIN + "/")
            await page.evaluate("""(html) => {
                window.addEventListener('message', (e) => { let s; try { s = JSON.stringify(e.data); } catch (x) { s = String(e.data); }
                    window.__cccMsg(s); });
                const blob = new Blob([html], {type: 'text/html'});
                document.getElementById('sb').src = URL.createObjectURL(blob);
            }""", html)
            t0 = time.time()
            while time.time() - t0 < 15 and not any("ccc:sandbox-ready" in m for m in msgs):
                await asyncio.sleep(0.1)
            ready = any("ccc:sandbox-ready" in m for m in msgs)
            _say(log, "sandbox ready" if ready else "no ccc:sandbox-ready within 15s; posting anyway")
            payload = {"input": inp, "solution": sol}
            if feedback is not None:
                payload["feedback"] = feedback
            await page.evaluate("(m) => document.getElementById('sb').contentWindow.postMessage(m, '*')", payload)
            await asyncio.sleep(wait_s)
            fr = page.frames[1] if len(page.frames) > 1 else None
            if fr is not None:
                h = await fr.evaluate("() => Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)")
                h = max(300, min(int(h or 900), 12000))
                await page.evaluate("(h) => { document.getElementById('sb').style.height = h + 'px'; }", h)
                await asyncio.sleep(0.5)
            await page.locator("#sb").screenshot(path=str(out))
            text = await fr.evaluate("() => document.body ? document.body.innerText : ''") if fr else ""
            fields = await fr.evaluate("""() => [...document.querySelectorAll('[data-ccc-input],[data-ccc-solution],[data-ccc-feedback]')]
                .map(e => ({attrs: [...e.attributes].map(a => a.name).filter(a => a.startsWith('data-ccc')), len: (e.value || e.textContent || '').length}))""") if fr else []
        finally:
            await browser.close()
    side = out.with_suffix(".json")
    side.write_text(json.dumps({"input": str(input_path), "solution": str(solution_path), "ready": ready,
                                "messages": msgs[:200], "console": console[:200], "fields": fields,
                                "text": text[:20000]}, ensure_ascii=False, indent=1), encoding="utf-8")
    _say(log, f"screenshot {C.rel(out)}  (+ {side.name}: text, messages, console)")
    if text.strip():
        _say(log, "visible text:\n" + "\n".join("  " + ln for ln in text.strip().splitlines()[:40]))
    return out
