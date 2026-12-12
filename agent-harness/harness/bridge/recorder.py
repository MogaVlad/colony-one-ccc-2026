"""`bridge run`: the recorder daemon.

Attaches to the human's browser over CDP and records everything into run/capture/:
  net.jsonl        one line per finished/failed request (headers redacted) + bodies/ + assets/
  ws.jsonl         WebSocket frames          sse.jsonl   EventSource messages (CDP)
  console.jsonl    console + page errors     postmessage.jsonl  window messages (token redacted)
  dom/             game/main innerText whenever it changes
  downloads.jsonl  browser downloads (files in run/downloads/)
Detects levels, files level ZIP/PDF/inputs into levels/lN/raw/, records verdicts (also manual
ones), saves game-info, emits events. Heartbeat: run/bridge.json.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import time
from pathlib import Path

from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError, Frame, Page, Request, async_playwright

from . import actions
from . import adapters
from . import auth as A
from . import common as C
from . import net
from . import tour
from .adapters.base import Ctx
from .conn import all_pages, cdp_version, frame_fetch, pick, settle
from .downloads import DownloadTracker
from .snap import snap, snap_dir
from ..config import CAPTURE, ROOT, RUN

INIT_JS = r"""
(() => {
  try {
    if (window.__cccHooked) return;
    Object.defineProperty(window, '__cccHooked', {value: true, enumerable: false});
    const msgs = [];
    Object.defineProperty(window, '__cccMsgs', {value: msgs, enumerable: false});
    window.addEventListener('message', (e) => {
      try {
        const d = e.data;
        if (d && typeof d === 'object' && d.type === 'ccc:auth-token') {
          Object.defineProperty(window, '__cccAuth', {value: {token: d.token, contestSlug: d.contestSlug,
            contestStartMs: d.contestStartMs, serverClockOffsetMs: d.serverClockOffsetMs,
            contestDurationMinutes: d.contestDurationMinutes, origin: e.origin, at: Date.now()},
            enumerable: false, configurable: true, writable: true});
        }
        let s; try { s = JSON.stringify(d); } catch (x) { s = String(d); }
        msgs.push({origin: e.origin, at: Date.now(), data: (s || '').slice(0, 50000)});
        if (msgs.length > 300) msgs.splice(0, msgs.length - 300);
      } catch (x) {}
    }, true);
  } catch (x) {}
})();
"""

WEAK_GRACE_S = 20
TEXTY = ("json", "text/", "csv", "xml", "html", "zip", "pdf", "octet-stream", "x-7z", "gzip", "x-tar")
SKIP_TYPES = ("image", "font", "stylesheet", "media")


class Recorder:
    def __init__(self, port: int):
        self.port = port
        self.stopping = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.browser: Browser | None = None
        self.tracker: DownloadTracker | None = None
        self.attached = False
        self.game_origins: set[str] = set()
        self.game_url = None
        self.main_url = None
        self.level = None
        self.strong_seen = False
        self.last_event_ts = None
        self.hooked_ctx: set[int] = set()
        self.hooked_pages: set[int] = set()
        self.cdp_targets: dict[int, object] = {}
        self.dom_hash: dict[str, str] = {}
        self.msg_seen: dict[str, int] = {}
        self.req_time: dict[int, float] = {}
        self.intake_due: dict[int, float] = {}
        self.intake_tasks: dict[int, asyncio.Task] = {}
        self.dl_tasks: dict[int, asyncio.Task] = {}
        self.tasks: set[asyncio.Task] = set()
        self.last_auth = None
        self.probed = False
        self.attach_time = time.time()
        self.weak_pending = None
        self.handled_levels: set[int] = set()
        self.epoch_id = C.epoch().get("id")
        self.auth_busy = False
        self.verifying = False
        self.last_login_try = 0.0
        self.last_game_reload = 0.0
        self.net_verifying = False
        self.last_net_suspect = 0.0
        self.net_task: asyncio.Task | None = None
        self.tour_task: asyncio.Task | None = None
        self.last_tour_check = 0.0
        self.tour_note = ""
        self.saved_game_url = None
        self.seq = self._count_lines(CAPTURE / "net.jsonl")
        self.ws_n = 0

    # ------------------------------------------------------------------ utils
    @staticmethod
    def _count_lines(p: Path) -> int:
        try:
            with open(p, "rb") as f:
                return sum(1 for _ in f)
        except OSError:
            return 0

    def spawn(self, coro, name: str = "") -> asyncio.Task:
        t = asyncio.ensure_future(self._guard(coro, name))
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)
        return t

    async def _guard(self, coro, name):
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except PlaywrightError as exc:  # detached frames, closed targets: routine during reloads
            C.log.warning("task %s: %s", name, str(exc).splitlines()[0][:200])
        except Exception:  # noqa: BLE001
            C.log.exception("task %s failed", name)

    def touch(self) -> None:
        self.last_event_ts = C.now_iso()

    # ------------------------------------------------------------------ main loop
    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        loop.add_signal_handler(signal.SIGHUP, self.reload_adapters)
        C.ensure_capture_dirs()
        RUN.mkdir(parents=True, exist_ok=True)
        C.BRIDGE_PID.write_text(str(os.getpid()))
        st = C.load_state()
        self.level = st.get("level")
        hb = self.spawn(self.heartbeat_loop(), "heartbeat")
        was_attached = False
        try:
            while not self.stopping.is_set():
                if not cdp_version(self.port):
                    self.attached = False
                    await self._sleep(3)
                    continue
                try:
                    await self.session()
                    was_attached = True
                except Exception as exc:  # noqa: BLE001
                    C.log.exception("session error")
                    try:
                        C.events.emit("bridge.error", detail=f"session: {exc}"[:500])
                    except Exception:  # noqa: BLE001
                        pass
                if self.attached or was_attached:
                    self.attached = False
                    C.events.emit("bridge.detached", detail="browser disconnected" if not self.stopping.is_set() else "bridge stopped")
                    was_attached = False
                if not self.stopping.is_set():
                    await self._sleep(3)
        finally:
            hb.cancel()
            self.write_heartbeat()
            try:
                if C.BRIDGE_PID.read_text().strip() == str(os.getpid()):
                    C.BRIDGE_PID.unlink()
            except OSError:
                pass

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.stopping.wait(), s)
        except asyncio.TimeoutError:
            pass

    async def session(self) -> None:
        self.disconnected.clear()
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}", no_defaults=True,
                                                        is_local=True, timeout=20000)
            await settle(browser)
            self.browser = browser
            self.hooked_ctx.clear()
            self.hooked_pages.clear()
            self.cdp_targets.clear()
            self.probed = False
            self.attach_time = time.time()
            browser.on("disconnected", lambda *_: self.disconnected.set())
            self.tracker = DownloadTracker(browser, on_stored=self.on_file_stored)
            await self.tracker.start()
            for ctx in browser.contexts:
                await self.hook_context(ctx)
            self.attached = True
            ver = cdp_version(self.port) or {}
            C.events.emit("bridge.attached", detail=f"port {self.port} {ver.get('Browser', '')}")
            C.log.info("attached to %s on port %s", ver.get("Browser"), self.port)
            loops = [self.spawn(self.poll_loop(), "poll"), self.spawn(self.keepalive_loop(), "keepalive"),
                     self.spawn(self.leaderboard_loop(), "leaderboard")]
            stop_t = asyncio.ensure_future(self.stopping.wait())
            disc_t = asyncio.ensure_future(self.disconnected.wait())
            await asyncio.wait([stop_t, disc_t], return_when=asyncio.FIRST_COMPLETED)
            stop_t.cancel()
            disc_t.cancel()
            for t in loops + list(self.dl_tasks.values()):
                t.cancel()
            if self.stopping.is_set() and not self.disconnected.is_set():
                await self.tracker.stop(reset=True)
                try:
                    await browser.close()
                except Exception:  # noqa: BLE001
                    pass
            self.browser = None

    # ------------------------------------------------------------------ hooks
    async def hook_context(self, ctx: BrowserContext) -> None:
        if id(ctx) in self.hooked_ctx:
            return
        self.hooked_ctx.add(id(ctx))
        try:
            await ctx.add_init_script(INIT_JS)
        except Exception:  # noqa: BLE001
            C.log.exception("add_init_script failed")
        ctx.on("request", self.on_request)
        ctx.on("requestfinished", self.on_finished)
        ctx.on("requestfailed", self.on_failed)
        ctx.on("response", self.on_response)
        ctx.on("console", self.on_console)
        ctx.on("page", lambda pg: self.spawn(self.hook_page(pg), "hook_page"))
        for pg in ctx.pages:
            await self.hook_page(pg)

    async def hook_page(self, pg: Page) -> None:
        if id(pg) in self.hooked_pages:
            return
        self.hooked_pages.add(id(pg))
        pg.on("websocket", self.on_websocket)
        pg.on("pageerror", lambda err: C.append_jsonl(CAPTURE / "console.jsonl", {
            "ts": C.now_iso(), "type": "pageerror", "page": pg.url, "text": str(err)[:5000]}))
        pg.on("close", lambda *_: self.hooked_pages.discard(id(pg)))
        await self.attach_cdp(pg)
        # inject the message hook into already-loaded documents too
        for fr in pg.frames:
            try:
                await fr.evaluate(INIT_JS)
            except Exception:  # noqa: BLE001
                pass

    async def attach_cdp(self, target) -> None:
        """Raw CDP session per page / OOPIF frame for EventSource messages."""
        key = id(target)
        if key in self.cdp_targets:
            return
        try:
            ctx = target.context if isinstance(target, Page) else target.page.context
            s = await ctx.new_cdp_session(target)
        except Exception:  # noqa: BLE001
            return  # same-process frames have no own session; their page session covers them
        self.cdp_targets[key] = s
        url = target.url

        def on_sse(ev):
            self.touch()
            data = ev.get("data", "")
            try:
                data = json.dumps(C.redact_obj(json.loads(data)), ensure_ascii=False)
            except (ValueError, TypeError):
                pass
            C.append_jsonl(CAPTURE / "sse.jsonl", {"ts": C.now_iso(), "target": url, "event": ev.get("eventName"),
                                                  "id": ev.get("eventId"), "data": C.redact_text(data)[:200000]})
            self.spawn(self.analyze_json_text(data, "sse"), "sse-analyze")
        s.on("Network.eventSourceMessageReceived", on_sse)
        try:
            await s.send("Network.enable", {"maxPostDataSize": 65536})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ network
    def on_request(self, req: Request) -> None:
        try:
            self.req_time[id(req)] = time.time()
            url = req.url
            game = C.is_game_url(url, self.game_origins)
            if game:
                h = req.headers
                auth = h.get("authorization")
                if auth:
                    slug = h.get("x-ccc-slug")
                    key = (C.origin_of(url), auth, slug)
                    if key != self.last_auth and "files." not in C.origin_of(url):
                        self.last_auth = key
                        if C.save_secrets(game_base=C.origin_of(url), authorization=auth, slug=slug):
                            C.log.info("auth headers captured for %s", C.origin_of(url))
            m = C.SUBMIT_RE.search(url)
            if m and req.method == "POST":
                n, fid = int(m.group(1)), m.group(2)
                if not C.is_own_submit(n, fid, time.time()):
                    C.events.emit("submit.sent", level=n, file=fid, file_id=fid, via="browser")
        except Exception:  # noqa: BLE001
            C.log.exception("on_request")

    def on_response(self, resp) -> None:
        try:
            ct = resp.headers.get("content-type", "")
            if "text/event-stream" in ct:
                self._net_line(resp.request, resp, None, None, note="event-stream (messages in sse.jsonl)")
        except Exception:  # noqa: BLE001
            pass

    def on_failed(self, req: Request) -> None:
        try:
            self._net_line(req, None, None, None, error=req.failure)
        except Exception:  # noqa: BLE001
            C.log.exception("on_failed")
        self.req_time.pop(id(req), None)
        try:
            url, err = req.url, str(req.failure or "")
            if net.is_network_error(err) and (C.is_portal_url(url) or C.is_game_url(url, self.game_origins)):
                self.net_suspect(f"{err} {_short(url)}")
        except Exception:  # noqa: BLE001
            pass

    def _frame_url(self, req: Request) -> str:
        try:
            return req.frame.url
        except Exception:  # noqa: BLE001
            return ""

    def _net_line(self, req: Request, resp, body_path, req_body_path, size=None, error=None, note=None,
                  seq: int | None = None) -> int:
        if seq is None:
            self.seq += 1
            seq = self.seq
        self.touch()
        rec = {"seq": seq, "ts": C.now_iso(), "frame_url": self._frame_url(req), "method": req.method,
               "url": _redact_url(req.url), "status": resp.status if resp else None,
               "resource_type": req.resource_type,
               "content_type": resp.headers.get("content-type", "") if resp else "",
               "size": size, "game": C.is_game_url(req.url, self.game_origins),
               "req_headers": C.redact_headers(req.headers),
               "resp_headers": C.redact_headers(resp.headers) if resp else None,
               "body_path": body_path, "req_body_path": req_body_path}
        if error:
            rec["error"] = error
        if note:
            rec["note"] = note
        C.append_jsonl(CAPTURE / "net.jsonl", rec)
        return seq

    async def on_finished(self, req: Request) -> None:
        try:
            await self._finished(req)
        except Exception:  # noqa: BLE001
            C.log.exception("on_finished %s", req.url[:200])
        finally:
            self.req_time.pop(id(req), None)

    async def _finished(self, req: Request) -> None:
        resp = await req.response()
        url = req.url
        game = C.is_game_url(url, self.game_origins)
        ct = (resp.headers.get("content-type", "") if resp else "").lower()
        rt = req.resource_type
        if "text/event-stream" in ct:
            return
        self.seq += 1
        seq_hint = self.seq
        name = C.sanitize(Path(url.split("?")[0]).name or C.origin_of(url).split("//")[-1], 60)
        # request body
        req_body_path = None
        try:
            pd = req.post_data_buffer
        except Exception:  # noqa: BLE001
            pd = None
        if pd and C.AUTH_URL_RE.search(url.split("?")[0]):
            pd = None  # never store login/password request bodies
        if pd:
            rp = CAPTURE / "bodies" / f"{seq_hint}-req-{name}"
            data = C.redact_bytes_json(pd) if b"{" in pd[:2] or b"[" in pd[:2] else pd
            rp.write_bytes(data[:C.max_body_bytes()])
            req_body_path = str(rp.relative_to(RUN))
        body = None
        body_path = None
        size = None
        if resp is not None and not (300 <= resp.status < 400):
            is_js = "javascript" in ct or rt == "script"
            want = False
            if is_js:
                want = game or C.is_portal_url(url)
            elif rt in SKIP_TYPES and not ("zip" in ct or "pdf" in ct or "octet" in ct):
                want = False
            elif "text/css" in ct:
                want = False
            elif any(t in ct for t in TEXTY) or (game and rt not in SKIP_TYPES) or rt in ("xhr", "fetch", "document"):
                want = True
            if want:
                try:
                    body = await asyncio.wait_for(resp.body(), 120)
                    size = len(body)
                except Exception as exc:  # noqa: BLE001
                    C.log.debug("no body for %s: %s", url[:120], exc)
            if body is not None and len(body) <= C.max_body_bytes():
                if is_js:
                    h = hashlib.sha1(url.split("?")[0].encode()).hexdigest()[:10]
                    ap = CAPTURE / "assets" / f"{h}-{name}"
                    if not ap.exists():
                        ap.write_bytes(body)
                    body_path = str(ap.relative_to(RUN))
                else:
                    bp = CAPTURE / "bodies" / f"{seq_hint}-{name}"
                    if "." not in name:
                        ext = ".json" if "json" in ct else ".html" if "html" in ct else (
                            C._magic_ext(body[:8]) or (".txt" if "text" in ct else ".bin"))
                        bp = bp.with_name(bp.name + ext)
                    out = C.redact_bytes_json(body) if "json" in ct else body
                    if any(t in ct for t in ("json", "text", "html", "xml", "javascript")):
                        out = C.redact_bytes_text(out)
                    bp.write_bytes(out)
                    body_path = str(bp.relative_to(RUN))
        self._net_line(req, resp, body_path, req_body_path, size=size, seq=seq_hint)
        if resp is None:
            return
        self.check_auth_response(url, resp.status, body)
        self.analyze_url(req, resp, game)
        if body is not None:
            await self.analyze_body(req, resp, body, ct, game)

    def analyze_url(self, req: Request, resp, game: bool) -> None:
        if not game or resp.status >= 400 or req.resource_type not in ("xhr", "fetch", "document", "other"):
            return
        url = req.url
        m = C.SUBMIT_RE.search(url) or C.FILES_RE.search(url)
        if m:
            self.signal(int(m.group(1)), f"url {_short(url)}", strong=True)
            return
        n = C.level_from_url(url)
        if n and "files." not in url:
            self.signal(n, f"url {_short(url)}", strong=False)

    async def analyze_body(self, req: Request, resp, body: bytes, ct: str, game: bool) -> None:
        url = req.url
        # level files: ZIP/PDF from the game or its file host, per-input files from signed URLs
        fname = Path(url.split("?")[0]).name
        magic = C._magic_ext(body[:8])
        n_name = C.level_from_name(fname)
        is_level_file = bool(n_name and (fname.startswith(("in_level", "out_level", "level")) or magic))
        if (game or C.is_portal_url(url)) and (magic in (".zip", ".pdf", ".7z") or is_level_file) and resp.status == 200:
            fm = C.FILES_RE.search(url)
            n = int(fm.group(1)) if fm else (n_name or self.level)
            if n:
                name = fname if C.level_from_name(fname) else f"level-{n}{magic or '.bin'}"
                p, new = C.store_level_file(n, name, data=body)
                self.on_file_stored(n, p, new)
                if n_name:
                    self.signal(n_name, f"file {fname}", strong=True)
        if (game or C.is_portal_url(url)) and req.method == "GET" and resp.status == 200 and \
                req.resource_type in ("xhr", "fetch") and any(t in ct for t in ("json", "html", "markdown", "text/plain")):
            try:  # level descriptions / hints / rules the game fetches (maybe only after a click)
                C.save_net_statement(C.level_from_url(url) or self.level, url, body, ct)
            except Exception:  # noqa: BLE001
                C.log.exception("net-statement")
        if req.method == "POST" and ("submit" in url.lower() or C.SUBMIT_RE.search(url)) and \
                ("html" in ct or "text" in ct) and body[:1] not in (b"{", b"["):
            hv = C.parse_html_verdict(body.decode("utf-8", "replace"))
            if hv:  # unknown engine rendering verdicts as HTML
                wait = hv["evaluation"].get("isCorrect") is None and hv.get("cooldownSec")
                await self.analyze_obj(hv, url, 429 if wait else resp.status, req)
            return
        if "json" not in ct and not body[:1] in (b"{", b"["):
            return
        try:
            obj = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return
        await self.analyze_obj(obj, url, resp.status, req)

    async def analyze_json_text(self, text: str, src: str) -> None:
        try:
            obj = json.loads(text)
        except (ValueError, TypeError):
            return
        await self.analyze_obj(obj, src, 200, None)

    async def analyze_obj(self, obj, url: str, status: int, req: Request | None) -> None:
        if C.is_game_info(obj):
            hslug = None
            try:
                hslug = req.headers.get("x-ccc-slug") if req is not None else None
            except Exception:  # noqa: BLE001
                pass
            C.handle_game_info(obj, source=_short(url), slug=hslug)
            return
        m = C.SUBMIT_RE.search(url)
        if m and req is not None and req.method == "POST" and status == 429 and isinstance(obj, dict):
            C.set_cooldown(int(m.group(1)), m.group(2), obj.get("cooldownSec") or 5)
            return
        if req is not None and req.method == "POST":
            v, by = adapters.passive_verdict(url, status, obj)
            if v:
                n, fid = v.get("level") or self.level, v.get("file_id") or "unknown"
                at = self.req_time.get(id(req), time.time())
                if n and (C.is_own_submit(n, fid, at) or (fid == "unknown" and C.any_own_submit(n, at))):
                    C.log.info("verdict %s-%s is from web submit; not re-emitting", n, fid)
                elif n:
                    p = C.record_verdict(n, fid, v.get("body", obj), file=fid, status=status, source="browser")
                    C.log.info("verdict (browser, %s) %s", by, C.format_verdict(p).splitlines()[0])
                cur = C.apply_score(obj, "verdict")
                if cur:
                    self.signal(cur, "verdict score.gameScore.level", strong=True)
                return
        if isinstance(obj, dict) and isinstance(obj.get("score"), dict):
            cur = C.apply_score(obj, _short(url))
            if cur:
                self.signal(cur, f"score.gameScore.level ({_short(url)})", strong=True)
                return
        n, key = C.levels_from_json(obj, url)
        if n and req is not None and C.is_game_url(url, self.game_origins):
            self.signal(n, f"{key} ({_short(url)})", strong=key.split(":")[1] in C.STRONG_KEYS)

    # ------------------------------------------------------------------ level handling
    def sync_epoch(self) -> None:
        """Another contest started (contest arm, new slug or game id): forget this contest's level state."""
        ep = C.epoch().get("id")
        if ep != self.epoch_id:
            if self.epoch_id is not None:
                C.log.info("contest epoch changed %s → %s: resetting level state", self.epoch_id, ep)
            self.epoch_id = ep
            self.level = C.load_state().get("level")
            self.handled_levels.clear()
            self.strong_seen = False
            self.weak_pending = None
            self.dl_tasks.clear()
            self.probed = False

    def signal(self, n: int | None, source: str, strong: bool) -> None:
        """Strong signals (API fields, submit/files URLs, file names) win; weak ones (visible text,
        generic URL patterns) only count when no strong signal arrived within WEAK_GRACE_S of attach."""
        if not n:
            return
        self.sync_epoch()
        cnt = C.level_count()
        if cnt and n > cnt:
            return
        if strong:
            self.strong_seen = True
            self.weak_pending = None
        elif self.strong_seen:
            return
        elif time.time() - self.attach_time < WEAK_GRACE_S:
            self.weak_pending = (n, source)
            return
        if n < int(self.level or 0):
            return
        newly = C.emit_level_detected(n, source)
        if n > int(self.level or 0):
            self.level = n
            if not newly:
                C.update_state(lambda s: s.update(level=max(n, int(s.get("level") or 0))))
        if n not in self.handled_levels:
            # also when another process (web submit) emitted level.detected first
            self.handled_levels.add(n)
            self.spawn(self.on_new_level(n, snap=newly or not (C.level_dir(n) / "raw" / "snaps").exists()),
                       f"new-level-{n}")

    async def on_new_level(self, n: int, snap: bool = True) -> None:
        await asyncio.sleep(0.3)
        if C.level_done(n):  # e.g. a restarted daemon seeing an old level's traffic
            C.log.info("level %s already passed and delivered in this contest: no auto-download / snap", n)
            return
        if C.auto_download() and not actions._has_level_archive(n):
            self.start_download(n)
        if snap:
            try:
                await self.snap_level(n)
            except Exception:  # noqa: BLE001
                C.log.exception("auto snap failed")

    def start_download(self, n: int) -> None:
        t = self.dl_tasks.get(n)
        if t and not t.done():
            return
        self.dl_tasks[n] = self.spawn(self._download(n), f"download-{n}")

    async def _download(self, n: int) -> None:
        if self.browser is None:
            return
        C.log.info("auto-download level %s", n)
        try:
            paths = await actions.download_level(self.browser, n, announce=self.announce, log=C.log.info,
                                                 game_origins=self.game_origins)
            C.log.info("auto-download level %s done: %s", n, [C.rel(p) for p in paths])
        except adapters.CapabilityFailed as exc:
            C.log.warning("auto-download level %s failed on every layer: %s", n, exc)
        except C.ActionsHeld as exc:
            C.log.info("auto-download level %s postponed: %s", n, exc)
            await asyncio.sleep(60)
            self.dl_tasks.pop(n, None)
            if not actions._has_level_archive(n) and not C.level_done(n):
                self.start_download(n)

    def reload_adapters(self) -> None:
        adapters.load_all(force=True)
        for x in adapters.status():
            C.log.info("adapter %s: %s", x["file"], "ok " + ",".join(x["caps"]) if x["ok"] else x["error"])

    async def snap_level(self, n: int) -> None:
        # never screenshot while a re-login / reload navigates the tab (a race once left a headless tab deaf to input)
        for _ in range(60):
            if not self.auth_busy:
                break
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.0)
        if self.browser is None or self.auth_busy:
            return
        page, game = await pick(self.browser, self.game_origins)
        if page is None:
            return
        out = snap_dir(n)
        idx = await snap(page, out, game)
        C.log.info("auto snap → %s (%ss)", out, idx.get("seconds"))

    def on_file_stored(self, n: int, p: Path, new: bool) -> None:
        if new:
            self.announce(n, [p])

    def announce(self, n: int, paths: list[Path]) -> None:
        # files stay in raw/, but a passed level or a loose copy of a ZIP member triggers nothing
        paths = C.announce_filter(n, paths)
        if paths:
            C.emit_level_files(n, paths, source="bridge")
            self.schedule_intake(n)

    def schedule_intake(self, n: int) -> None:
        if not C.auto_intake():
            return
        self.intake_due[n] = time.time() + 3
        t = self.intake_tasks.get(n)
        if not t or t.done():
            self.intake_tasks[n] = self.spawn(self._intake_worker(n), f"intake-{n}")

    async def _intake_worker(self, n: int) -> None:
        t_first = time.time()
        while True:
            while time.time() < self.intake_due.get(n, 0):
                await asyncio.sleep(0.5)
            # loose inputs (the UI preloads them) usually arrive before the ZIP with the statement:
            # give the archive up to 15 s so the first level.ready already has the PDF
            while not actions._has_level_archive(n) and time.time() - t_first < 15:
                await asyncio.sleep(0.5)
            if C.level_done(n):  # passed and already intaken: a re-intake would only re-emit level.ready
                C.log.info("level %s passed meanwhile: skipping re-intake", n)
                return
            due = self.intake_due[n]
            logp = RUN / f"intake-l{n}.log"
            C.log.info("running ./ccc intake %s (log %s)", n, logp)
            rc = 1
            with open(logp, "a") as lf:
                for cmd in C.intake_commands(n):  # ./ccc intake N, then python -m harness.intake N
                    lf.write(f"\n==== {C.now_iso()} {' '.join(cmd[-3:])}\n")
                    lf.flush()
                    proc = await asyncio.create_subprocess_exec(*cmd, cwd=str(ROOT), stdout=lf, stderr=lf,
                                                                start_new_session=True)
                    rc = await proc.wait()
                    if rc == 0:
                        break
            C.log.info("intake %s exited %s", n, rc)
            if rc != 0:
                C.events.emit("bridge.error", detail=f"intake {n} exited {rc}; see {C.rel(logp)}")
            if self.intake_due.get(n) == due:
                return

    # ------------------------------------------------------------------ other streams
    def on_console(self, msg) -> None:
        try:
            loc = msg.location or {}
            C.append_jsonl(CAPTURE / "console.jsonl", {"ts": C.now_iso(), "type": msg.type,
                                                       "text": C.redact_text(msg.text)[:20000],
                                                       "url": loc.get("url"), "line": loc.get("lineNumber")})
        except Exception:  # noqa: BLE001
            pass

    def on_websocket(self, ws) -> None:
        self.ws_n += 1
        wid = self.ws_n
        url = ws.url

        def frame(direction):
            def h(payload):
                self.touch()
                if isinstance(payload, (bytes, bytearray)):
                    import base64
                    data, enc = base64.b64encode(bytes(payload)[:1_000_000]).decode(), "base64"
                else:
                    data, enc = C.redact_text(payload)[:1_000_000], "text"
                C.append_jsonl(CAPTURE / "ws.jsonl", {"ts": C.now_iso(), "ws": wid, "url": _redact_url(url),
                                                     "dir": direction, "enc": enc, "data": data})
                if enc == "text":
                    self.spawn(self.analyze_json_text(payload, f"ws {url}"), "ws-analyze")
            return h
        C.append_jsonl(CAPTURE / "ws.jsonl", {"ts": C.now_iso(), "ws": wid, "url": _redact_url(url), "dir": "open"})
        ws.on("framesent", frame("sent"))
        ws.on("framereceived", frame("recv"))
        ws.on("close", lambda *_: C.append_jsonl(CAPTURE / "ws.jsonl", {"ts": C.now_iso(), "ws": wid, "dir": "close"}))

    # ------------------------------------------------------------------ polling
    async def poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                C.log.exception("poll")
            await asyncio.sleep(C.dom_poll_s())

    async def poll_once(self) -> None:
        b = self.browser
        if b is None:
            return
        self.sync_epoch()
        for ctx in b.contexts:
            if id(ctx) not in self.hooked_ctx:
                await self.hook_context(ctx)
        if net.is_down() and (self.net_task is None or self.net_task.done()):
            self.net_task = self.spawn(self.net_loop(), "net-loop")  # also for incidents a CLI process opened
        page, game = await pick(b, self.game_origins)
        if page is None:
            return
        self.main_url = page.url
        if page.url.startswith("chrome-error://"):
            self.net_suspect("the contest tab shows the browser's network error page")
        if A.on_login_page(page.url) and not self.auth_busy:
            A.mark_lost("portal", "portal is on the login page")
        if game is not None and C.is_portal_url(page.url) and page.url != self.saved_game_url:
            self.saved_game_url = page.url
            C.update_state(lambda s: s.update(game_page_url=page.url, portal_base=C.origin_of(page.url)))
        self.maybe_recover()
        if game is not None:
            origin = C.origin_of(game.url)
            if origin not in self.game_origins:
                self.game_origins.add(origin)
                C.log.info("game frame: %s", _redact_url(game.url))
            self.game_url = game.url
            await self.attach_cdp(game)
        else:
            self.game_url = None
        for label, fr in (("game", game), ("main", page.main_frame)):
            if fr is None:
                continue
            try:
                text = await asyncio.wait_for(fr.evaluate("() => document.body ? document.body.innerText : ''"), 10)
            except Exception:  # noqa: BLE001
                continue
            # the portal shows ticking clocks: ignore digit-only changes there (not in the game frame)
            h = hashlib.sha1((text if label == "game" else re.sub(r"\d", "#", text)).encode()).hexdigest()
            if self.dom_hash.get(label) != h:
                self.dom_hash[label] = h
                (CAPTURE / "dom" / f"{C.stamp()}-{label}.txt").write_text(text, encoding="utf-8")
                self.touch()
                if label == "game":
                    n = C.first_text_level(text)
                    if n:
                        self.signal(n, "text 'Level N' in game frame", strong=False)
        for fr in page.frames:
            await self.poll_messages(fr, game)
        if self.weak_pending and not self.strong_seen and time.time() - self.attach_time >= WEAK_GRACE_S:
            n, src = self.weak_pending
            self.weak_pending = None
            self.signal(n, src, strong=False)
        if game is not None and not self.probed:
            self.probed = True
            self.spawn(self.probe(game), "probe")
        self.check_tours()

    async def poll_messages(self, fr: Frame, game: Frame | None) -> None:
        try:
            res = await asyncio.wait_for(fr.evaluate(
                "() => [window.__cccMsgs ? window.__cccMsgs.slice(-300) : null, window.__cccAuth || null]"), 5)
        except Exception:  # noqa: BLE001
            return
        msgs, auth = res
        if msgs is None:
            try:
                await fr.evaluate(INIT_JS)
            except Exception:  # noqa: BLE001
                pass
        if auth and auth.get("token"):
            if C.save_secrets(postmessage_token=auth["token"], postmessage_slug=auth.get("contestSlug"),
                              contest_start_ms=auth.get("contestStartMs"),
                              server_clock_offset_ms=auth.get("serverClockOffsetMs"),
                              contest_duration_min=auth.get("contestDurationMinutes"),
                              game_base=None if C.load_secrets().get("game_base") else C.origin_of(fr.url)):
                C.log.info("auth token captured from ccc:auth-token postMessage")
        if not msgs:
            return
        key = f"{id(fr)}"
        last = self.msg_seen.get(key, 0)
        new = [m for m in msgs if m.get("at", 0) > last]
        if not new:
            return
        self.msg_seen[key] = max(m.get("at", 0) for m in msgs)
        sec = C.load_secrets()
        for m in new:
            data = m.get("data", "")
            try:
                data = json.dumps(C.redact_obj(json.loads(data)), ensure_ascii=False)
            except (ValueError, TypeError):
                pass
            C.append_jsonl(CAPTURE / "postmessage.jsonl", {"ts": C.now_iso(), "frame": fr.url, "origin": m.get("origin"),
                                                          "data": C.redact_text(data, sec)})
        self.touch()

    async def probe(self, game: Frame) -> None:
        """Once per attach: ask the game for game-info + contestant-info (same requests the UI makes);
        the network hooks analyse the responses. Also retry a missing download of the current level."""
        await asyncio.sleep(1.0)
        if not C.load_secrets().get("authorization") and not C.load_secrets().get("postmessage_token"):
            C.log.info("no auth captured yet; reload the game page once so the bridge sees the token")
        for path in ("/game/game-info", "/api/contestant/contestant-info"):
            try:
                r = await frame_fetch(game, path)
                C.log.info("probe %s → %s", path, r.status)
            except Exception as exc:  # noqa: BLE001
                C.log.info("probe %s failed: %s", path, exc)
        n = self.level
        if n and C.auto_download() and not actions._has_level_archive(n):
            self.start_download(n)

    # ------------------------------------------------------------------ auth
    async def keepalive_loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                await self.keepalive_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                C.log.exception("keepalive")
            await asyncio.sleep(A.keepalive_s())

    async def leaderboard_loop(self) -> None:
        await asyncio.sleep(30)
        while C.leaderboard_s() > 0:
            try:
                await self.leaderboard_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                C.log.exception("leaderboard")
            await asyncio.sleep(max(30.0, C.leaderboard_s()))

    async def leaderboard_once(self) -> dict | None:
        """Scored levels only: the leaderboard is the one signal of how good our score is (school run 2026-10-23: the
        team never saw that the top was 25-32 % below it). Emits leaderboard.update (ranks, levels, scores; no names)."""
        if self.browser is None or self.auth_busy or net.is_down():
            return None
        n = int(self.level or 0)
        info = next((L for L in C.level_infos() if L["n"] == n), None)
        if not info or not info.get("optimization"):
            return None
        _, game = await pick(self.browser)
        if game is None:
            return None
        lb = await frame_fetch(game, "/api/game-engine/leaderboard?scope=WORLD")
        rows = lb.json() if lb.status == 200 else None
        if not isinstance(rows, list):
            C.log.info("leaderboard → %s", lb.status)
            return None
        ci = await frame_fetch(game, "/api/contestant/contestant-info")
        s = C.leaderboard_summary(rows, ci.json() if ci.status == 200 else None, info.get("scoreDirection"))
        C.events.emit("leaderboard.update", level=n, **s)
        C.log.info("leaderboard L%s: ours %s (rank %s), top %s, #10 %s, gap %s %%", n, s["our_score"], s["our_rank"],
                   (s["top"] or [{}])[0].get("score"), (s["top10"] or {}).get("score"), s["gap_top_pct"])
        return s

    async def keepalive_once(self) -> None:
        if self.browser is None or self.auth_busy:
            return
        if net.is_down():
            return  # the net loop probes while the network is down
        page = await A.portal_page(self.browser)
        if page is None or not C.is_portal_url(page.url):
            return
        status, detail = await A.current_user(page)
        C.log.info("keepalive current-user → %s", detail)
        if status == 0:
            ok, d = await net.portal_reachable(self.browser)
            if ok is False:
                self.net_suspect(f"keepalive: {d}")
            return
        if status == 200:
            if A.auth_state().get("kind") != "game" or A.auth_state().get("state") != "lost":
                A.mark_ok("keepalive")
        elif status == 401:
            A.mark_lost("portal", f"current-user {detail}")
            self.maybe_recover()

    def check_auth_response(self, url: str, status: int, body: bytes | None) -> None:
        if self.auth_busy:
            return
        kind = A.is_auth_failure(url, status, self.game_origins, body)
        if kind:
            if not self.verifying:
                self.verifying = True
                self.spawn(self.verify_auth(kind, f"HTTP {status} {_short(url)}"), "verify-auth")
            return
        if status == 200 and "contestant-info" in url and C.is_game_url(url, self.game_origins):
            st = A.auth_state()
            if st.get("state") == "lost" and st.get("kind") == "game":
                A.mark_ok("game API 200 after reload")
        if status == 200 and url.split("?")[0].endswith(A.CURRENT_USER) and A.auth_state().get("kind") != "game":
            A.mark_ok("current-user 200")

    async def verify_auth(self, kind: str, detail: str) -> None:
        """A 401/403 is only an incident if the session check agrees."""
        try:
            await asyncio.sleep(0.5)
            await self._verify_auth(kind, detail)
        finally:
            self.verifying = False

    async def _verify_auth(self, kind: str, detail: str) -> None:
        if self.auth_busy or self.browser is None:
            return
        page = await A.portal_page(self.browser)
        if page is not None and C.is_portal_url(page.url):
            status, d = await A.current_user(page)
            if status == 401:
                A.mark_lost("portal", f"{detail}; current-user {d}")
                self.maybe_recover()
                return
        if kind == "game":
            _, game = await pick(self.browser, self.game_origins)
            if game is None:
                return
            r = await frame_fetch(game, "/api/contestant/contestant-info")
            if r.status in (401, 403):
                A.mark_lost("game", f"{detail}; contestant-info {r.status}")
                self.maybe_recover()

    def maybe_recover(self) -> None:
        st = A.auth_state()
        if st.get("state") != "lost" or self.auth_busy or self.browser is None:
            return
        if net.is_down():
            return  # a login cannot work without network; the net loop recovers auth after net.up
        now = time.time()
        if st.get("kind") == "game":
            if now - self.last_game_reload >= 120:
                self.last_game_reload = now
                self.spawn(self.reload_game(), "reload-game")
            return
        if not A.saved_credentials() or int(st.get("failures") or 0) >= 3:
            return
        if now - self.last_login_try < A.relogin_interval_s():
            return
        self.last_login_try = now
        self.spawn(self.auto_login(), "auto-login")

    async def reload_game(self, why: str = "game token lost") -> None:
        page = await self.contest_tab()
        if page is None:
            return
        url = A.game_page_url(A.portal_base(page))
        C.log.info("%s: reloading %s", why, url)
        try:
            async with C.aaction_lock("reload game page", wait_s=30):
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except C.ActionsHeld as exc:
            C.log.info("game reload postponed: %s", exc)
            self.last_game_reload = 0
        except Exception as exc:  # noqa: BLE001
            C.log.warning("reload failed: %s", exc)

    async def auto_login(self) -> None:
        self.auth_busy = True
        try:
            C.log.info("auth lost: trying automatic re-login")
            async with C.aaction_lock("auto re-login", wait_s=150):
                ok = await A.login(self.browser, log=lambda m: C.log.info("login: %s", m))
        except C.ActionsHeld as exc:
            C.log.info("auto re-login postponed: %s", exc)
            self.last_login_try = 0
            return
        finally:
            self.auth_busy = False
        if ok:
            self.probed = False  # re-probe game-info/contestant-info with the fresh token
            self.last_login_try = 0.0  # the 2-min spacing is between failed attempts only
            A.mark_ok("auto-login")
            return
        reach, d = await net.portal_reachable(self.browser)
        if reach is False or net.is_down():
            # the portal does not answer: an outage, not a wrong password. No strike; retried after net.up
            self.last_login_try = 0.0
            net.mark_down(f"auto re-login failed and the portal does not answer ({d[:120]})")
            C.log.warning("auto re-login failed during a network outage: not counted (%s)", d[:120])
            return
        n = A.note_failure()
        C.events.emit("bridge.error", detail=f"auto re-login failed ({n}/3)")
        if n >= 3:
            A.notify("CCC: auto-login failed", "3 attempts failed; log in by hand (./ccc browser login)")

    # ------------------------------------------------------------------ UI tour (tour.py)
    def check_tours(self) -> None:
        """level.ready N in this contest and no tour yet → tour it (once per level; never during a pilot hold
        or a network outage)."""
        if not C.auto_tour() or (self.tour_task and not self.tour_task.done()) or net.is_down():
            return
        if time.time() - self.last_tour_check < 5:
            return
        self.last_tour_check = time.time()
        todo = sorted(n for n in C.emitted_levels("level.ready") - tour.toured() if not C.level_done(n))
        if not todo:
            return
        h = C.hold_info()
        if h:
            note = f"UI tour of level {todo[0]} postponed: browser held by {h.get('by')}"
            if note != self.tour_note:
                self.tour_note = note
                C.log.info(note)
            return
        self.tour_note = ""
        self.tour_task = self.spawn(self.auto_tour(todo[-1]), f"tour-{todo[-1]}")  # newest level first

    async def auto_tour(self, n: int) -> None:
        C.log.info("UI tour of level %s (level.ready)", n)
        try:
            res = await tour.run_tour(self.browser, n, max_clicks=C.tour_max_clicks(), log=C.log.info,
                                      game_origins=self.game_origins, owner="bridge-tour")
        except C.ActionsHeld as exc:
            C.log.info("UI tour of level %s interrupted (%s); it runs again after the hold", n, exc)
            return
        except Exception as exc:  # noqa: BLE001
            C.log.exception("UI tour of level %s failed", n)
            res = {"level": n, "new_info_count": 0, "clicked": 0, "revealed": 0, "map": None, "dir": None}
            C.events.emit("bridge.error", detail=f"UI tour of level {n} failed: {str(exc)[:200]}")
        tour.publish(res, "auto")
        C.log.info("UI tour of level %s: %s NEW-INFO → %s", n, res.get("new_info_count"), res.get("map"))

    # ------------------------------------------------------------------ network outages (net.py)
    async def contest_tab(self) -> Page | None:
        """The portal tab, else a tab stuck on the browser's network error page, else the picked page."""
        if self.browser is None:
            return None
        page = await A.portal_page(self.browser)
        if page is not None:
            return page
        for pg in all_pages(self.browser):
            if pg.url.startswith("chrome-error://"):
                return pg
        page, _ = await pick(self.browser, self.game_origins)
        return page

    def net_suspect(self, detail: str) -> None:
        """Something failed like a network error: confirm with two probes 3 s apart before net.down."""
        if net.is_down() or self.net_verifying or self.browser is None or time.time() - self.last_net_suspect < 10:
            return
        self.last_net_suspect = time.time()
        self.net_verifying = True
        self.spawn(self._verify_net(detail), "verify-net")

    async def _verify_net(self, detail: str) -> None:
        try:
            for i in range(2):
                ok, d = await self.probe_net(navigate=False)
                if ok is not False:
                    return
                if i == 0:
                    await asyncio.sleep(3)
            if net.mark_down(f"{detail[:150]}; probe: {d[:120]}"):
                C.log.warning("network down: probing with backoff %s s", net.backoff_s(0))
            if self.net_task is None or self.net_task.done():
                self.net_task = self.spawn(self.net_loop(), "net-loop")
        finally:
            self.net_verifying = False

    async def probe_net(self, navigate: bool) -> tuple[bool | None, str]:
        """Does the portal answer? navigate=True may reload a tab stuck on the network error page (the only
        way to test from there), under the action lock."""
        ok, d = await net.portal_reachable(self.browser)
        if ok is True or not navigate or (ok is False and await A.portal_page(self.browser) is not None):
            return ok, d  # a portal tab answered, or its own fetch failed: no navigation needed
        tab = await self.contest_tab()  # no portal tab (e.g. stuck on the network error page): reload it
        if tab is None:
            return None, "no tab"
        url = A.game_page_url(A.portal_base(None))
        try:
            async with C.aaction_lock("network probe (reload)", wait_s=10):
                await tab.goto(url, wait_until="domcontentloaded", timeout=20000)
        except C.ActionsHeld as exc:
            return None, f"held: {exc}"
        except Exception as exc:  # noqa: BLE001
            return (False if net.is_network_error(str(exc)) else None), f"reload: {str(exc)[:120]}"
        return (not tab.url.startswith("chrome-error://")), f"reload → {tab.url[:80]}"

    async def net_loop(self) -> None:
        """While net.down: probe with backoff (15 s, 30 s, 60 s, then every 60 s; never give up)."""
        attempt = 0
        while net.is_down() and not self.stopping.is_set():
            await self._sleep(net.backoff_s(attempt))
            attempt += 1
            if self.browser is None or not net.is_down():
                continue
            try:
                ok, d = await self.probe_net(navigate=True)
            except Exception as exc:  # noqa: BLE001
                ok, d = None, str(exc)[:120]
            C.log.info("network probe %d: %s (%s)", attempt, {True: "UP", False: "down"}.get(ok, "unknown"), d[:120])
            if ok:
                down_s = net.mark_up(f"probe {attempt}") or 0.0
                await self.catch_up(down_s)
                return
        if not net.is_down() and not self.stopping.is_set():
            await self.catch_up(0.0)  # closed elsewhere (a CLI action got through): still catch up

    async def catch_up(self, down_s: float) -> None:
        """After an outage: fresh page, auth, level state from the platform, every missed download."""
        C.log.info("catch-up after a %.0fs network outage", down_s)
        self.probed = False          # re-probe game-info / contestant-info
        self.last_login_try = 0.0    # a pending re-login may run at once
        self.last_game_reload = 0.0
        try:
            page = await self.contest_tab()
            _, game = await pick(self.browser, self.game_origins)
            broken = page is None or game is None or not C.is_portal_url(page.url)
            if (broken or down_s >= 20) and not self.auth_busy:
                await self.reload_game("after the network outage")
                await asyncio.sleep(3)
            await self._verify_auth("portal", "check after net.up")  # 401 → auth.lost → auto re-login
            for _ in range(150):  # let a re-login finish before the game API calls
                if A.auth_state().get("state") != "lost" and not self.auth_busy:
                    break
                await asyncio.sleep(1)
            ctx = Ctx(self.browser, log=C.log.info, game_origins=set(self.game_origins))
            try:
                st, by = await adapters.run("level_state", ctx, emit_fail=False)
                for n in st.get("passed") or []:
                    C.emit_level_passed(n, "passedAt (level_state after net.up)")
                self.signal(st.get("level"), f"level_state after net.up ({by})", strong=True)
            except Exception as exc:  # noqa: BLE001
                C.log.warning("catch-up level_state failed: %s", str(exc)[:200])
            for n in sorted(C.emitted_levels("level.detected")):
                if not C.level_done(n) and not actions._has_level_archive(n):
                    C.log.info("catch-up: level %s has no archive in this contest: downloading", n)
                    self.start_download(n)  # no-op while an earlier download task still runs
        except Exception:  # noqa: BLE001
            C.log.exception("catch-up")

    # ------------------------------------------------------------------ heartbeat
    def write_heartbeat(self) -> None:
        sec = C.load_secrets()
        C.write_json(C.BRIDGE_JSON, {
            "pid": os.getpid(), "port": self.port, "attached": self.attached, "game_frame_url": self.game_url,
            "main_url": self.main_url, "level": self.level, "last_event_ts": self.last_event_ts,
            "auth_captured": bool(sec.get("authorization") or sec.get("postmessage_token")),
            "updated": C.now_iso(), "updated_epoch": time.time(), "stopping": self.stopping.is_set()})

    async def heartbeat_loop(self) -> None:
        while True:
            try:
                self.write_heartbeat()
            except Exception:  # noqa: BLE001
                C.log.exception("heartbeat")
            await asyncio.sleep(2)


def _short(url: str) -> str:
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        return u.path[-80:] or url[:80]
    except Exception:  # noqa: BLE001
        return url[:80]


def _redact_url(url: str) -> str:
    from .downloads import redact_url
    return redact_url(url)


def main(port: int) -> None:
    C.setup_logging()
    C.log.info("bridge daemon pid %s, CDP port %s, run dir %s", os.getpid(), port, RUN)
    asyncio.run(Recorder(port).run())
