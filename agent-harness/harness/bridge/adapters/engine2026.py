"""Layer 1: the known CCC game engine (docs/PLATFORM.md: game-info, files/{url}, input/<id>,
batch file input, submit-N-<id> verdict JSON, contestant-info score, sandbox endpoint, portal auth)."""
from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from .. import actions as Act
from .. import auth as A
from .. import common as C
from ..conn import find_game_frame, frame_fetch, pick
from .base import Adapter, Ctx, NotSupported


class Engine2026(Adapter):
    name = "engine2026"

    def matches(self, game_info: dict, url: str) -> bool:
        return True  # the platform's shared engine; per-capability failures fall through to generic

    async def _game(self, ctx: Ctx):
        await ctx.refresh()
        if ctx.game is None:
            raise C.BridgeError("no game frame")
        return ctx.game

    # ------------------------------------------------------------------ enter
    async def enter(self, ctx: Ctx, slug: str, **kw):
        base = kw.get("base") or A.portal_base(ctx.page)
        url = f"{base}/contests/{slug}/game"
        page = await A.portal_page(ctx.browser) or await ctx.browser.contexts[0].new_page()
        for attempt in range(max(40, int(float(kw.get("patience_s") or 60) / 1.5))):  # ~60 s; arm without API: 300
            if attempt % 10 == 0:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                ctx.log(f"opened {url}")
            await asyncio.sleep(1.5)
            await ctx.refresh()
            if ctx.game is not None:
                break
            await Act.dismiss_cookie_banner(page, ctx.log)
        if ctx.game is None:
            return None
        C.update_state(lambda s: s.update(game_page_url=ctx.page.url, portal_base=C.origin_of(ctx.page.url)))
        ctx.page, ctx.game = await Act.prepare_ui(ctx.page, ctx.game, ctx.log)
        return {"page": ctx.page.url, "game": ctx.game.url}

    # ------------------------------------------------------------------ frames / info / state
    async def game_frame(self, ctx: Ctx):
        page, _ = await pick(ctx.browser, ctx.game_origins)
        fr = await find_game_frame(page, ctx.game_origins) if page else None
        return fr

    async def game_info(self, ctx: Ctx) -> dict:
        game = await self._game(ctx)
        r = await frame_fetch(game, "/game/game-info")
        j = r.json()
        if r.status != 200 or not C.is_game_info(j):
            raise C.BridgeError(f"GET /game/game-info → {r.status} {r.ctype}")
        C.handle_game_info(j, source="engine2026.game_info")
        return j

    async def level_state(self, ctx: Ctx) -> dict:
        game = await self._game(ctx)
        r = await frame_fetch(game, "/api/contestant/contestant-info")
        j = r.json()
        if r.status != 200 or not isinstance(j, dict):
            raise C.BridgeError(f"contestant-info → {r.status}")
        cur, passed = C.scan_score(j)
        if cur is None:
            raise C.BridgeError("contestant-info has no score.gameScore.level")
        cnt = C.level_count()
        return {"level": min(cur, cnt) if cnt else cur, "passed": passed, "raw_level": cur}

    def verdict(self, url: str, status: int, obj):
        m = C.SUBMIT_RE.search(url)
        if m and isinstance(obj, dict) and isinstance(obj.get("evaluation"), dict):
            return {"level": int(m.group(1)), "file_id": m.group(2), "body": obj}
        return None

    # ------------------------------------------------------------------ files
    async def download(self, ctx: Ctx, n: int) -> list[Path]:
        game = await self._game(ctx)
        got: list[Path] = []

        def keep(name, data):
            p = ctx.store(n, name, data)
            got.append(p)
            ctx.log(f"  stored {C.rel(p)} ({len(data)} bytes)")

        opts = ctx.options
        ok = False
        if not opts.get("ui_only"):
            try:
                ok = await Act.api_download(game, n, keep, ctx.log)
            except Exception as exc:  # noqa: BLE001
                ctx.log(f"  files API failed: {exc}")
        if opts.get("inputs") or (not ok and not opts.get("ui_only")):
            await Act.input_files(game, n, keep, ctx.log)
        if not ok and not opts.get("no_ui"):
            async with C.aaction_lock("download click", owner=opts.get("owner", "bridge")):
                ctx.page, game = await Act.prepare_ui(ctx.page, game, ctx.log)
                t0 = time.time()
                clicked = await Act.click_level_download(game, n, ctx.log)
            if clicked:
                paths = Act.verify_level_files(await Act.collect_browser_downloads(t0, ctx.log, timeout=60), n, ctx.log)
                ok = any(p.suffix.lower() in (".zip", ".pdf", ".7z") for p in paths)
                got += paths
        if not ok:
            raise C.BridgeError(f"no level {n} archive via API or 'Download Level {n}'"
                                + (f" (have {len(got)} input file(s))" if got else ""))
        return got

    async def inputs(self, ctx: Ctx, n: int) -> list[Path]:
        game = await self._game(ctx)
        got = []
        await Act.input_files(game, n, lambda name, data: got.append(ctx.store(n, name, data)), ctx.log)
        return got

    async def statement(self, ctx: Ctx, n: int) -> list[Path]:
        """The statement is level-N.pdf inside the ZIP (or a separate PDF) in levels/lN/raw/."""
        import zipfile
        raw = C.level_dir(n) / "raw"
        out = [p for p in raw.glob("*.pdf")] if raw.exists() else []
        for z in (raw.glob("*.zip") if raw.exists() else []):
            try:
                if any(x.lower().endswith(".pdf") for x in zipfile.ZipFile(z).namelist()):
                    out.append(z)
            except zipfile.BadZipFile:
                continue
        if not out:
            out = [p for p in await self.download(ctx, n) if p.suffix.lower() in (".pdf", ".zip")]
        return out

    async def sandbox(self, ctx: Ctx, n: int) -> Path:
        p = await Act.fetch_sandbox(ctx.browser, n, ctx.log)
        if p is None:
            raise C.BridgeError(f"no sandbox for level {n}")
        return p

    # ------------------------------------------------------------------ submit
    async def submit(self, ctx: Ctx, n: int, plan) -> list[dict]:
        game = await self._game(ctx)
        api = bool(ctx.options.get("api"))
        if not api:
            loc, _ = await Act._file_input(game)
            if loc is None:
                ctx.log("no file input in the game frame: using the submit API")
                api = True
        if not api and (bad := [fid for _, fid in plan if not Act.ui_slot_ok(n, fid)]):
            ctx.log(f"file id(s) {bad} do not lead with the number the game's file input assigns by: using the submit API")
            api = True
        if api:
            return await Act.submit_api(ctx.browser, n, plan, ctx.log)
        res = await Act.submit_ui(ctx.browser, n, plan, ctx.log, timeout=ctx.options.get("timeout", 90),
                                  game_origins=ctx.game_origins)
        redo = {r.get("file_id") for r in res if r.get("correct") is None and r.get("retry_api")}
        if redo and not ctx.options.get("no_api_retry"):
            ctx.log(f"UI upload of {sorted(redo)} never reached the platform: retrying through the submit API")
            again = await Act.submit_api(ctx.browser, n, [(p, f) for p, f in plan if f in redo], ctx.log)
            res = [r for r in res if r.get("file_id") not in redo] + again
        return res

    # ------------------------------------------------------------------ auth
    async def auth(self, ctx: Ctx) -> dict:
        page = await A.portal_page(ctx.browser)
        if page is None:
            raise C.BridgeError("no portal page")
        st, detail = await A.current_user(page)
        if st == 200:
            return {"logged_in": True, "detail": detail}
        if st == 0:
            raise C.BridgeError(f"current-user unknown: {detail}")
        if not ctx.options.get("login", True) or not A.saved_credentials():
            return {"logged_in": False, "detail": detail}
        ok = await A.login(ctx.browser, log=ctx.log)
        return {"logged_in": bool(ok), "detail": "re-login " + ("ok" if ok else "failed")}

    # ------------------------------------------------------------------ probes (read-only)
    @staticmethod
    def _detail(r, what: str) -> str:
        d = f"{what}: HTTP {r.status} {r.ctype}"
        if r.status >= 400 or r.status == 0:  # show why
            d += f" {C.redact_text(r.body[:200].decode('utf-8', 'replace')) or r.get('error', '')}"
        return d

    async def _probe_game_info(self, ctx: Ctx, game) -> dict:
        """game-info for the probes: the captured copy, else fetched in-frame (no events, read-only)."""
        if "probe_gi" not in ctx.options:
            gi = C.load_game_info()
            if not C.is_game_info(gi):
                r = await frame_fetch(game, "/game/game-info")
                gi = r.json() if r.status == 200 and C.is_game_info(r.json()) else {}
            ctx.options["probe_gi"] = gi
        return ctx.options["probe_gi"]

    async def _probe_level(self, ctx: Ctx, game, n: int | None) -> int:
        """--level, else the current level from contestant-info (capped at the level count), else 1."""
        if n:
            return n
        if "probe_level" not in ctx.options:
            r = await frame_fetch(game, "/api/contestant/contestant-info")
            cur, _ = C.scan_score(r.json())
            cnt = len(C.level_infos(await self._probe_game_info(ctx, game))) or None
            ctx.options["probe_level"] = min(cur, cnt) if (cur and cnt) else (cur or 1)
        return ctx.options["probe_level"]

    async def probe(self, ctx: Ctx, cap: str, n: int | None):
        await ctx.refresh()
        game = ctx.game
        if cap == "enter":
            if ctx.page is None or not C.is_portal_url(ctx.page.url):
                return False, f"main page is not the portal ({ctx.page.url if ctx.page else '-'})"
            return (game is not None), f"portal {ctx.page.url}; game frame {'up' if game else 'missing'}"
        if cap == "auth":
            page = await A.portal_page(ctx.browser)
            st, d = await A.current_user(page) if page else (0, "no page")
            return st == 200, f"current-user {d}"
        if game is None:
            return False, "no game frame"
        if cap == "game_frame":
            return True, game.url
        if cap == "game_info":
            r = await frame_fetch(game, "/game/game-info")
            j = r.json()
            ok = r.status == 200 and C.is_game_info(j)
            if ok:
                ctx.options["probe_gi"] = j
            return ok, (f"{j.get('name')}: {len(C.level_infos(j))} levels" if ok else self._detail(r, "game-info"))
        if cap == "level_state":
            r = await frame_fetch(game, "/api/contestant/contestant-info")
            cur, passed = C.scan_score(r.json())
            return cur is not None, (f"gameScore.level={cur} passed={passed}" if cur is not None
                                     else self._detail(r, "contestant-info"))
        gi = await self._probe_game_info(ctx, game)
        infos = C.level_infos(gi)
        n = await self._probe_level(ctx, game, n)
        if cap == "download":
            r = await frame_fetch(game, f"/api/contestant/level/{n}/files")
            j = r.json()
            ok = r.status == 200 and ((isinstance(j, dict) and isinstance(j.get("url"), str)) or
                                      C._magic_ext(r.body[:8]) is not None)
            return ok, (f"files L{n}: HTTP 200 {'{url}' if isinstance(j, dict) and j.get('url') else r.ctype}" if ok
                        else self._detail(r, f"files L{n}"))
        if cap == "inputs":
            ids = next((L["inputFiles"] for L in infos if L["n"] == n), [])
            if not ids:
                return False, f"no inputFiles for level {n} in game-info ({len(infos)} levels known)"
            r = await frame_fetch(game, f"/api/contestant/level/{n}/input/{ids[0]}")
            j = r.json()
            ok = r.status == 200 and isinstance(j, dict) and bool(j.get("url"))
            return ok, (f"L{n} input {ids[0]}: {{url}} ({len(ids)} inputs)" if ok else self._detail(r, f"L{n} input {ids[0]}"))
        if cap == "statement":
            raw = C.level_dir(n) / "raw"
            have = [p.name for p in raw.glob("*") if p.suffix.lower() in (".zip", ".pdf")] if raw.exists() else []
            if have:
                return True, f"L{n} raw: {have}"
            r = await frame_fetch(game, f"/api/contestant/level/{n}/files")  # the PDF ships in the level ZIP
            ok = r.status == 200
            return ok, (f"L{n}: statement PDF comes in the level ZIP (files endpoint OK)" if ok else self._detail(r, f"files L{n}"))
        if cap == "submit":
            loc, count = await Act._file_input(game)
            if loc is None:
                return False, "no input[type=file] in the game frame"
            mult = await loc.first.get_attribute("multiple") is not None
            return True, f"{count} file input(s), multiple={mult}"
        if cap == "verdict":
            vs = sorted(C.LEVELS.glob("l*/raw/verdicts/*.json"))
            if not vs:
                return True, "no verdict seen yet (nothing to parse)"
            body = (C.read_json(vs[-1], {}) or {}).get("response")
            v = C.parse_verdict(body)
            return v["correct"] is not None, f"last {vs[-1].name}: correct={v['correct']} cases={len(v['cases'])}"
        if cap == "sandbox":
            lv = [L["n"] for L in infos if L.get("sandbox")]
            if not lv:
                return True, f"no sandbox levels in game-info ({len(infos)} levels)"
            m = n if n in lv else lv[0]
            if m > n:
                return True, f"sandbox at L{m}, not unlocked yet (current L{n})"
            r = await frame_fetch(game, f"/api/contestant/level/{m}/sandbox")
            ok = r.status == 200 and len(r.body) > 50
            return ok, (f"sandbox L{m}: {len(r.body)}B" if ok else self._detail(r, f"sandbox L{m}"))
        raise NotSupported


ADAPTER = Engine2026()
