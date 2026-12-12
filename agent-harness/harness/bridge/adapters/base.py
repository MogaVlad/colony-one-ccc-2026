"""Adapter interface (docs/ADAPTIVE.md). One async method per capability, plus read-only probes.

Contract for every capability method:
  - return a truthy result on success
  - raise NotSupported (or leave the base method in place) when this adapter has no way to do it:
    the dispatcher moves on silently
  - raise anything else, or return None/[]/False, when it tried and failed: the dispatcher records
    it in `tried` and moves on; when nothing is left it emits `capability.fail`
  - never submit twice: `submit` must raise BEFORE uploading anything if it cannot do the job
    (e.g. no file input), so the next layer can try; once uploaded, return what it saw

Writing a live adapter during the contest (`live_<game>.py` in this folder, hot-loaded):

    from harness.bridge.adapters.base import Adapter, Ctx, NotSupported
    class Live(Adapter):
        name = "live_mygame"
        def matches(self, game_info, url): return "mygame" in url
        async def download(self, ctx, n):
            ...                                  # use ctx.page / ctx.game / helpers below
            return [ctx.store(n, "level-3.zip", data)]
    ADAPTER = Live()

Then check it: `./ccc bridge doctor --web --cap download`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from playwright.async_api import Browser, Frame, Page

from .. import common as C
from ..conn import pick

CAPS = ("enter", "game_frame", "game_info", "download", "inputs", "statement", "submit", "verdict",
        "level_state", "sandbox", "auth")
# take run/actions.lock (clicks, uploads, navigation). `download` locks only around its click parts,
# so API downloads never wait behind a running submit.
ACTION_CAPS = {"enter", "auth"}  # submit locks inside: the UI part only, never while waiting for verdicts


class NotSupported(Exception):
    """This adapter does not implement the capability (not a failure)."""


class CapabilityFailed(Exception):
    def __init__(self, capability: str, tried: list):
        self.capability, self.tried = capability, tried
        super().__init__(f"{capability}: all adapters failed: " +
                         "; ".join(f"{t['adapter']}: {t['error']}" for t in tried))


class NetworkDown(CapabilityFailed):
    """Failed because the portal is unreachable (net.down), not because the site changed: no capability.fail;
    the daemon recovers by itself once the network is back."""


@dataclass
class Ctx:
    """What an adapter gets: the connected browser and helpers. Re-pick frames with `await ctx.refresh()`."""
    browser: Browser
    log: Callable[[str], Any] = print
    announce: Callable[[int, list], Any] | None = None   # (level, [new paths]) → level.files (+ intake)
    game_origins: set = field(default_factory=set)
    in_daemon: bool = False
    page: Page | None = None
    game: Frame | None = None
    options: dict = field(default_factory=dict)          # per-call options, e.g. {"api": True, "ui_only": True}

    async def refresh(self) -> "Ctx":
        self.page, self.game = await pick(self.browser, self.game_origins)
        return self

    def store(self, n: int, name: str, data: bytes) -> Path:
        """Save a level file into levels/lN/raw/ (dedup by content); announce it when new."""
        p, new = C.store_level_file(n, name, data=data)
        if new and self.announce:
            self.announce(n, [p])
        return p


class Adapter:
    name = "base"

    def matches(self, game_info: dict, url: str) -> bool:
        return True

    # ---- capabilities (override what you can do) ------------------------------------------
    async def enter(self, ctx: Ctx, slug: str, **kw):
        """Reach the game page at T0. Returns truthy when the game frame is up."""
        raise NotSupported

    async def game_frame(self, ctx: Ctx) -> Frame:
        raise NotSupported

    async def game_info(self, ctx: Ctx) -> dict:
        raise NotSupported

    async def download(self, ctx: Ctx, n: int) -> list[Path]:
        """Level N's files (ZIP/PDF/inputs) into levels/lN/raw/ via ctx.store / browser downloads."""
        raise NotSupported

    async def inputs(self, ctx: Ctx, n: int) -> list[Path]:
        raise NotSupported

    async def statement(self, ctx: Ctx, n: int) -> list[Path]:
        raise NotSupported

    async def submit(self, ctx: Ctx, n: int, plan: list[tuple[Path, str]]) -> list[dict]:
        """plan = [(path, file_id)]. Returns one verdict payload per file (common.record_verdict)."""
        raise NotSupported

    def verdict(self, url: str, status: int, obj) -> dict | None:
        """Passive: if this response is a verdict, return {level, file_id, body}; else None. Sync."""
        return None

    async def level_state(self, ctx: Ctx) -> dict:
        """{"level": current level, "passed": [levels]}"""
        raise NotSupported

    async def sandbox(self, ctx: Ctx, n: int) -> Path:
        raise NotSupported

    async def auth(self, ctx: Ctx) -> dict:
        """{"logged_in": bool, ...}; may log in again when credentials exist."""
        raise NotSupported

    # ---- read-only probes for `bridge doctor --web` ----------------------------------------
    async def probe(self, ctx: Ctx, cap: str, n: int | None) -> tuple[bool, str]:
        raise NotSupported
