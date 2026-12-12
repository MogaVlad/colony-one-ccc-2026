"""Connecting to the human's browser over CDP, picking pages/frames, and in-frame fetch.

All active requests go through `frame.evaluate(fetch(...))` inside the real browser, so the site
sees exactly what the game itself would send (same origin, cookies, Referer, Sec-Fetch-*).
"""
from __future__ import annotations

import asyncio
import base64
import json
import secrets as _secrets
import urllib.request
from contextlib import asynccontextmanager
from urllib.parse import urljoin

from playwright.async_api import Browser, Frame, Page, async_playwright

from . import common as C

PULL_CHUNK = 6 * 1024 * 1024  # bytes per page->python transfer
PUSH_CHUNK = 4 * 1024 * 1024  # bytes per python->page transfer


def cdp_version(port: int, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001
        return None


@asynccontextmanager
async def connect(port: int | None = None):
    """Attach to the running browser. `no_defaults` keeps Playwright from touching download
    behaviour, focus or media emulation of the human's browser."""
    port = C.cdp_port(port)
    if not cdp_version(port):
        raise C.BridgeError(f"no browser answering CDP on 127.0.0.1:{port} (./ccc browser start?)")
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", no_defaults=True,
                                                    is_local=True, timeout=20000)
        await settle(browser)
        try:
            yield browser
        finally:
            try:
                await browser.close()  # only disconnects for CDP-attached browsers
            except Exception:  # noqa: BLE001
                pass


async def settle(browser: Browser, timeout: float = 3.0) -> None:
    """Right after attaching, OOPIF frames briefly have an empty URL; wait for them."""
    t0 = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - t0 < timeout:
        if all(fr.url for pg in all_pages(browser) for fr in pg.frames if not fr.is_detached()):
            return
        await asyncio.sleep(0.03)


def all_pages(browser: Browser) -> list[Page]:
    out = []
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if pg.url.startswith(("devtools://", "chrome-extension://", "chrome://", "chrome-untrusted://")):
                continue
            out.append(pg)
    return out


async def frame_title(fr: Frame) -> str:
    try:
        el = await asyncio.wait_for(fr.frame_element(), 3)
        return (await el.get_attribute("title")) or ""
    except Exception:  # noqa: BLE001
        return ""


async def find_game_frame(page: Page, game_origins: set[str] | None = None) -> Frame | None:
    subs = [f for f in page.frames if f != page.main_frame and not f.is_detached()]
    for fr in subs:
        if C.is_game_url(fr.url, game_origins):
            return fr
    for fr in subs:
        if (await frame_title(fr)).strip().lower() == C.GAME_FRAME_TITLE.lower():
            return fr
    return None


async def pick(browser: Browser, game_origins: set[str] | None = None) -> tuple[Page | None, Frame | None]:
    """(main page, game frame). Prefers a page that hosts the game frame."""
    pages = all_pages(browser)
    for pg in pages:
        fr = await find_game_frame(pg, game_origins)
        if fr:
            return pg, fr
    for pg in pages:
        if C.is_portal_url(pg.url):
            return pg, None
    for pg in pages:
        if pg.url.startswith("http"):
            return pg, None
    return (pages[0] if pages else None), None


async def resolve_frame(browser: Browser, which: str | None) -> tuple[Page, Frame]:
    """which: game | main | <substring of a frame url>; default game, else main."""
    page, game = await pick(browser)
    if page is None:
        raise C.BridgeError("no open page in the browser")
    if which in (None, "", "auto"):
        return page, game or page.main_frame
    if which == "game":
        if not game:
            raise C.BridgeError("no game frame found (is the game iframe loaded?)")
        return page, game
    if which == "main":
        return page, page.main_frame
    for pg in all_pages(browser):
        for fr in pg.frames:
            if which in fr.url:
                return pg, fr
    raise C.BridgeError(f"no frame whose url contains {which!r}")


# ---------------------------------------------------------------------------------------------
# In-frame fetch

_FETCH_JS = r"""
async ({url, method, headers, body, upload}) => {
  const opts = {method, headers: headers || {}, credentials: 'same-origin'};
  try {
    if (upload) {
      const store = window.__cccUp || {};
      const parts = (store[upload.key] || []).map(b => { const s = atob(b); const a = new Uint8Array(s.length);
        for (let i = 0; i < s.length; i++) a[i] = s.charCodeAt(i); return a; });
      delete store[upload.key];
      const fd = new FormData();
      fd.append(upload.field, new Blob(parts, {type: upload.type || 'text/plain'}), upload.filename);
      opts.body = fd;
    } else if (body !== null && body !== undefined) {
      opts.body = body;
    }
    const r = await fetch(url, opts);
    const buf = new Uint8Array(await r.arrayBuffer());
    if (!window.__cccDl) Object.defineProperty(window, '__cccDl', {value: {}, enumerable: false, configurable: true});
    const key = 'k' + Math.random().toString(36).slice(2);
    window.__cccDl[key] = buf;
    const hdrs = {}; r.headers.forEach((v, k) => { hdrs[k] = v; });
    return {status: r.status, statusText: r.statusText, url: r.url, redirected: r.redirected,
            headers: hdrs, size: buf.length, key};
  } catch (e) {
    return {error: String(e && e.message || e)};
  }
}
"""

_PULL_JS = r"""
({key, start, end}) => {
  const sub = window.__cccDl[key].subarray(start, end);
  let s = '';
  for (let i = 0; i < sub.length; i += 0x8000) s += String.fromCharCode.apply(null, sub.subarray(i, i + 0x8000));
  return btoa(s);
}
"""

_FREE_JS = "(key) => { if (window.__cccDl) delete window.__cccDl[key]; }"

_PUSH_JS = r"""
({key, b64}) => {
  if (!window.__cccUp) Object.defineProperty(window, '__cccUp', {value: {}, enumerable: false, configurable: true});
  (window.__cccUp[key] = window.__cccUp[key] || []).push(b64);
}
"""


class FetchResult(dict):
    @property
    def status(self) -> int:
        return int(self.get("status") or 0)

    @property
    def body(self) -> bytes:
        return self.get("body", b"")

    @property
    def ctype(self) -> str:
        return (self.get("headers") or {}).get("content-type", "")

    def json(self):
        try:
            return json.loads(self.body)
        except (ValueError, UnicodeDecodeError):
            return None


def frame_origin(fr: Frame) -> str:
    return C.origin_of(fr.url)


def same_origin_url(fr: Frame, url: str, secrets: dict | None = None) -> str:
    """Absolute URL. Relative paths resolve against the frame's own origin (the game API is same-origin
    with the game; a stale secrets.game_base from another game must never redirect calls)."""
    if url.startswith(("http://", "https://")):
        return url
    base = frame_origin(fr) if fr.url.startswith("http") else ((secrets or {}).get("game_base") or "")
    return urljoin(base.rstrip("/") + "/", url.lstrip("/")) if url.startswith("/") else urljoin(fr.url, url)


async def acquire_game_token(fr: Frame, log=None) -> bool:
    """Fresh game token from the portal, exactly like the portal's own fetchGameToken:
    POST /api/game-token {contestSlug} with credentials + X-XSRF-TOKEN, in the PORTAL page (fr's main frame).
    contestSlug = the contest name in the portal URL /contests/<name>/game. Saved to run/secrets.json."""
    import re
    page = fr.page
    main = page.main_frame
    m = re.search(r"/contests/([^/?#]+)", main.url)
    sec = C.load_secrets()
    from ..config import cfg
    slug = m.group(1) if m else (sec.get("slug") or sec.get("postmessage_slug") or cfg()["contest"].get("slug"))
    try:
        status, text = await asyncio.wait_for(main.evaluate("""async (slug) => {
            const x = (document.cookie.match(/(?:^|;\\s*)XSRF-TOKEN=([^;]+)/) || [])[1];
            const h = {'Content-Type': 'application/json', 'Accept': 'application/json'};
            if (x) h['X-XSRF-TOKEN'] = decodeURIComponent(x);
            try {
              const r = await fetch('/api/game-token', {method: 'POST', credentials: 'include', headers: h,
                                                        body: JSON.stringify({contestSlug: slug})});
              return [r.status, await r.text()];
            } catch (e) { return [0, String(e)]; } }""", slug), 20)
    except Exception as exc:  # noqa: BLE001
        status, text = 0, str(exc)
    tok = None
    if status == 200:
        try:
            j = json.loads(text)
            if isinstance(j, dict):
                tok = j.get("token") or j.get("gameToken") or (j.get("data") or {}).get("token")
                slug = j.get("contestSlug") or slug  # the portal's own answer wins over the URL
        except ValueError:
            tok = text.strip().strip('"') if text and len(text) < 4000 and " " not in text.strip() else None
    if not tok:
        (log or C.log.info)(f"game-token for {slug}: HTTP {status} {C.redact_text(text or '')[:150]}")
        return False
    C.save_secrets(authorization=tok, slug=slug, game_base=frame_origin(fr), token_source="api/game-token")
    (log or C.log.info)(f"fresh game token from the portal for {slug}")
    return True


async def frame_fetch(fr: Frame, url: str, *, method: str = "GET", headers: dict | None = None,
                      body: str | None = None, upload: dict | None = None, upload_data: bytes | None = None,
                      with_auth: bool = True, timeout: float = 180) -> FetchResult:
    """fetch() inside `fr`. Adds captured auth headers when the URL is same-origin with the game."""
    sec = C.load_secrets()
    full = same_origin_url(fr, url, sec)
    auth = with_auth and C.origin_of(full) == frame_origin(fr) and fr != fr.page.main_frame
    stale = sec.get("game_base") and sec["game_base"] != frame_origin(fr)  # token of another game (e.g. training)
    if auth and (not C.auth_headers(sec).get("Authorization") or stale):
        # no token yet (the game loaded before any bridge ran) or one for another game: ask the portal
        if await acquire_game_token(fr):
            sec = C.load_secrets()
    res = await _frame_fetch_once(fr, full, method, headers, body, upload, upload_data, auth, sec, timeout)
    if auth and res.status in (400, 401, 403):
        before = C.auth_headers(sec).get("Authorization")
        if await acquire_game_token(fr) and C.auth_headers().get("Authorization") != before:
            # only re-send with a different token (a submit rejected for auth was not counted)
            res = await _frame_fetch_once(fr, full, method, headers, body, upload, upload_data, auth, C.load_secrets(), timeout)
    return res


async def _frame_fetch_once(fr: Frame, full: str, method, headers, body, upload, upload_data, auth: bool, sec: dict,
                            timeout: float) -> FetchResult:
    hdrs = dict(headers or {})
    if auth:
        for k, v in C.auth_headers(sec).items():
            hdrs.setdefault(k, v)
    up = None
    if upload is not None:
        key = "u" + _secrets.token_hex(6)
        data = upload_data or b""
        for i in range(0, max(len(data), 1), PUSH_CHUNK):
            await fr.evaluate(_PUSH_JS, {"key": key, "b64": base64.b64encode(data[i:i + PUSH_CHUNK]).decode()})
        up = {**upload, "key": key}
    meta = await asyncio.wait_for(
        fr.evaluate(_FETCH_JS, {"url": full, "method": method, "headers": hdrs, "body": body, "upload": up}),
        timeout)
    if meta.get("error"):
        return FetchResult(status=0, error=meta["error"], url=full, headers={}, body=b"")
    size, key = int(meta["size"]), meta["key"]
    chunks = []
    try:
        for start in range(0, size, PULL_CHUNK):
            b64 = await fr.evaluate(_PULL_JS, {"key": key, "start": start, "end": min(size, start + PULL_CHUNK)})
            chunks.append(base64.b64decode(b64))
    finally:
        try:
            await fr.evaluate(_FREE_JS, key)
        except Exception:  # noqa: BLE001
            pass
    meta["body"] = b"".join(chunks)
    meta["request_url"] = full
    return FetchResult(meta)
