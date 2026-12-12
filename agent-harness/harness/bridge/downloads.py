"""Browser downloads via CDP (`Browser.setDownloadBehavior` allowAndName + download events).

Chrome saves each download as run/downloads/<guid>; on completion we rename it to its suggested
name, attribute it to a level, copy it into levels/lN/raw/ and append a record to
run/capture/downloads.jsonl. Whoever owns the tracker (the daemon, or a `web` command when no
daemon runs) does the storing; everybody else just tails downloads.jsonl.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path

from playwright.async_api import Browser

from . import common as C
from ..config import CAPTURE, DOWNLOADS

LOG = CAPTURE / "downloads.jsonl"


def redact_url(url: str) -> str:
    return re.sub(r"(?i)([?&](sig|signature|token|se|sp|sv|st|skoid|sktid|skt|ske|sks|skv|X-Amz-[A-Za-z]+)=)[^&]+",
                  r"\1<redacted>", url or "")


class DownloadTracker:
    def __init__(self, browser: Browser, on_stored=None):
        self.browser = browser
        self.cdp = None
        self.pending: dict[str, dict] = {}
        self.on_stored = on_stored  # callback(level, path, is_new)

    async def start(self) -> None:
        DOWNLOADS.mkdir(parents=True, exist_ok=True)
        self.cdp = await self.browser.new_browser_cdp_session()
        self.cdp.on("Browser.downloadWillBegin", self._begin)
        self.cdp.on("Browser.downloadProgress", self._progress)
        await self.assert_behavior()

    async def assert_behavior(self) -> None:
        await self.cdp.send("Browser.setDownloadBehavior", {
            "behavior": "allowAndName", "downloadPath": str(DOWNLOADS.resolve()), "eventsEnabled": True})

    async def stop(self, reset: bool = True) -> None:
        if self.cdp is None:
            return
        try:
            if reset:
                await self.cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
            await self.cdp.detach()
        except Exception:  # noqa: BLE001
            pass
        self.cdp = None

    def _begin(self, ev: dict) -> None:
        self.pending[ev["guid"]] = {**ev, "begin": time.time()}
        C.append_jsonl(LOG, {"ts": C.now_iso(), "state": "begin", "guid": ev["guid"],
                             "url": redact_url(ev.get("url", "")), "suggested": ev.get("suggestedFilename")})
        C.log.info("download begins: %s", ev.get("suggestedFilename"))

    def _progress(self, ev: dict) -> None:
        if ev.get("state") in ("completed", "canceled"):
            asyncio.ensure_future(self._finish(ev))

    async def _finish(self, ev: dict) -> None:
        try:
            info = self.pending.pop(ev["guid"], {"guid": ev["guid"]})
            rec = {"ts": C.now_iso(), "epoch": time.time(), "state": ev["state"], "guid": ev["guid"],
                   "url": redact_url(info.get("url", "")), "suggested": info.get("suggestedFilename"),
                   "bytes": ev.get("receivedBytes")}
            if ev["state"] == "completed":
                src = Path(ev.get("filePath") or DOWNLOADS / ev["guid"])
                for _ in range(40):
                    if src.exists():
                        break
                    await asyncio.sleep(0.25)
                name = C.sanitize(info.get("suggestedFilename") or ev["guid"], 120)
                dst = DOWNLOADS / name
                k = 1
                while dst.exists():
                    dst = DOWNLOADS / f"{Path(name).stem}-{k}{Path(name).suffix}"
                    k += 1
                os.replace(src, dst)
                rec["path"] = str(dst)
                n = (C.level_from_name(name) or C.level_from_url(info.get("url", ""))
                     or C.detected_level())
                if n and C.interesting_level_file(name):
                    p, new = C.store_level_file(n, name, src=dst)
                    rec.update(level=n, level_path=str(p), new=new)
                    if self.on_stored:
                        self.on_stored(n, p, new)
            C.append_jsonl(LOG, rec)
            C.log.info("download %s: %s", ev["state"], rec.get("path") or rec.get("suggested"))
        except Exception:  # noqa: BLE001
            C.log.exception("download finish failed")


def read_completed(since: float) -> list[dict]:
    out = []
    if not LOG.exists():
        return out
    with open(LOG, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("state") == "completed" and float(r.get("epoch", 0)) >= since:
                out.append(r)
    return out


async def wait_downloads(since: float, timeout: float, want: int = 1, settle: float = 2.0) -> list[dict]:
    """Wait until at least `want` downloads completed after `since` (then a short settle)."""
    deadline = time.time() + timeout
    got = []
    while time.time() < deadline:
        got = read_completed(since)
        if len(got) >= want:
            await asyncio.sleep(settle)
            return read_completed(since)
        await asyncio.sleep(0.3)
    return got
