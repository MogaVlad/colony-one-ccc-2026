"""Layer 2: game-agnostic heuristics (docs/ADAPTIVE.md): any game iframe, any download-ish control +
browser downloads, any input[type=file] + submit buttons, any JSON that looks like a verdict, DOM text."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from .. import actions as Act
from .. import auth as A
from .. import common as C
from ..conn import all_pages, frame_title, pick
from ..snap import snap, snap_dir
from .base import Adapter, Ctx, NotSupported


class Generic(Adapter):
    name = "generic"

    async def _game(self, ctx: Ctx):
        await ctx.refresh()
        if ctx.game is None:
            ctx.game = await self.game_frame(ctx)
        if ctx.game is None:
            raise C.BridgeError("no game-like iframe")
        return ctx.game

    async def enter(self, ctx: Ctx, slug: str, **kw):
        base = kw.get("base") or A.portal_base(ctx.page)
        page = await A.portal_page(ctx.browser) or await ctx.browser.contexts[0].new_page()
        for url in (f"{base}/contests/{slug}/game", f"{base}/contests/{slug}", base + "/"):
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(3)
            await Act.dismiss_cookie_banner(page, ctx.log)
            fr = await self.game_frame(ctx)
            if fr is not None:
                ctx.page, ctx.game = page, fr
                await Act.close_modals(fr, ctx.log)
                return {"page": page.url, "game": fr.url}
        return None

    async def game_frame(self, ctx: Ctx):
        """Known hosts / title first (conn.pick); else the largest visible iframe of the portal page."""
        page, fr = await pick(ctx.browser, ctx.game_origins)
        if fr is not None:
            return fr
        best, area = None, 0
        # only the contest tab (portal page), never iframes of unrelated tabs
        pages = [pg for pg in all_pages(ctx.browser) if C.is_portal_url(pg.url)] or ([page] if page else [])
        for pg in pages:
            for f in pg.frames:
                if f == pg.main_frame or f.is_detached() or not f.url.startswith("http"):
                    continue
                try:
                    box = await (await f.frame_element()).bounding_box()
                except Exception:  # noqa: BLE001
                    continue
                a = (box or {}).get("width", 0) * (box or {}).get("height", 0)
                if a > area and a > 200 * 200:
                    best, area = f, a
        if best is not None:
            ctx.game_origins.add(C.origin_of(best.url))
        return best

    async def game_info(self, ctx: Ctx) -> dict:
        gi = C.load_game_info()  # captured passively by the recorder from the game's own traffic
        if not gi:
            raise C.BridgeError("no game-info captured")
        return gi

    async def level_state(self, ctx: Ctx) -> dict:
        game = await self._game(ctx)
        text = await game.evaluate("() => document.body ? document.body.innerText : ''")
        n = C.first_text_level(text)
        if not n:
            raise C.BridgeError("no 'Level N' text in the game frame")
        return {"level": n, "passed": [], "source": "text"}

    def verdict(self, url: str, status: int, obj):
        if status == 200 and C.looks_like_verdict(obj):
            m = C.SUBMIT_RE.search(url)
            return {"level": int(m.group(1)) if m else C.level_from_url(url),
                    "file_id": m.group(2) if m else "unknown", "body": obj}
        return None

    async def download(self, ctx: Ctx, n: int) -> list[Path]:
        if ctx.options.get("no_ui"):
            raise NotSupported
        game = await self._game(ctx)
        async with C.aaction_lock("download click", owner=ctx.options.get("owner", "bridge")):
            ctx.page, game = await Act.prepare_ui(ctx.page, game, ctx.log)
            await Act.select_level(game, n, ctx.log)  # the UI downloads the level it shows
            t0 = time.time()
            clicked = await Act.click_generic_download(game, ctx.log, n=n)
        if not clicked:
            raise C.BridgeError("no download-like control in the game frame")
        paths = await Act.collect_browser_downloads(t0, ctx.log, timeout=60)
        if not paths:
            raise C.BridgeError("clicked download controls but no browser download arrived")
        good = Act.verify_level_files(paths, n, ctx.log)
        if not good:  # never report another level's files as level N
            raise C.BridgeError(f"downloaded {[p.name for p in paths]}, none of which is level {n}")
        return good

    async def statement(self, ctx: Ctx, n: int) -> list[Path]:
        """No PDF: snapshot the game DOM (text, hidden text, ARIA, screenshots) into levels/lN/raw/snaps/."""
        await self._game(ctx)
        out = snap_dir(n)
        await snap(ctx.page, out, ctx.game)
        p = out / "game_text.txt"
        if not p.exists() or p.stat().st_size < 20:
            raise C.BridgeError("game frame has no text")
        return [p]

    async def sandbox(self, ctx: Ctx, n: int) -> Path:
        """An iframe inside the game frame (blob: or .sandbox-frame): save its HTML."""
        game = await self._game(ctx)
        for fr in game.child_frames:
            if fr.url.startswith("blob:") or "sandbox" in (fr.name or "") or "sandbox" in (await frame_title(fr)).lower():
                html = await fr.content()
                raw = C.level_dir(n) / "raw"
                raw.mkdir(parents=True, exist_ok=True)
                p = raw / "sandbox.html"
                p.write_text(html, encoding="utf-8")
                ctx.log(f"saved {C.rel(p)} from the embedded sandbox frame ({fr.url[:60]})")
                return p
        raise C.BridgeError("no sandbox iframe inside the game frame")

    async def submit(self, ctx: Ctx, n: int, plan) -> list[dict]:
        game = await self._game(ctx)
        loc, _ = await Act._file_input(game)
        if loc is None:
            raise C.BridgeError("no input[type=file] anywhere in the game frame")
        return await Act.submit_ui(ctx.browser, n, plan, ctx.log, timeout=ctx.options.get("timeout", 90),
                                   generic=True, game_origins=ctx.game_origins)

    async def auth(self, ctx: Ctx) -> dict:
        page, _ = await pick(ctx.browser)
        if page is None:
            raise C.BridgeError("no page")
        lost = A.on_login_page(page.url) or bool(re.search(r"/(login|signin)\b", page.url))
        return {"logged_in": not lost, "detail": f"page {page.url}"}

    async def probe(self, ctx: Ctx, cap: str, n: int | None):
        if cap == "game_frame":
            fr = await self.game_frame(ctx)
            return fr is not None, (fr.url if fr else "no iframe")
        if cap == "enter":
            page, _ = await pick(ctx.browser)
            return page is not None and page.url.startswith("http"), f"page {page.url if page else '-'}"
        if cap == "auth":
            r = await self.auth(ctx)
            return r["logged_in"], r["detail"]
        try:
            game = await self._game(ctx)
        except C.BridgeError as exc:
            return False, str(exc)
        if cap == "level_state":
            text = await game.evaluate("() => document.body ? document.body.innerText : ''")
            n2 = C.first_text_level(text)
            return n2 is not None, f"text level {n2}"
        if cap == "download":
            loc = game.locator("a[download], button, a, [role=button]")
            cnt = 0
            for i in range(min(await loc.count(), 200)):
                try:
                    t = (await loc.nth(i).inner_text(timeout=500)).strip()
                except Exception:  # noqa: BLE001
                    continue
                if Act.DOWNLOADISH.search(t) and not Act.NEVER_CLICK.search(t):
                    cnt += 1
            return cnt > 0, f"{cnt} download-like control(s)"
        if cap == "submit":
            loc, count = await Act._file_input(game)
            return loc is not None, f"{count} file input(s)"
        if cap == "statement":
            t = await game.evaluate("() => document.body ? document.body.innerText.length : 0")
            return t > 50, f"{t} chars of visible game text"
        if cap == "verdict":
            return True, "DOM text diff fallback always available"
        if cap == "sandbox":
            subs = [f.url[:50] for f in game.child_frames]
            return True, f"{len(subs)} child frame(s) in the game frame"
        if cap == "game_info":
            gi = C.load_game_info()
            return bool(gi), "captured game-info present" if gi else "no game-info captured"
        raise NotSupported


ADAPTER = Generic()
