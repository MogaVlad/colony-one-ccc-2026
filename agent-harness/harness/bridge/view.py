"""`./ccc browser view`: a tiny READ-ONLY live view of the contest browser for the human at the venue.

An HTML page with an MJPEG stream (CDP Page.startScreencast of the game/portal tab, a few frames/s, JPEG q≈60)
and the last 20 events, under a red banner with the latest human.ask / health.failed ("the team needs you") until
the human answers (a later `human` event). No input of any kind reaches the browser: the server answers GET only, and the CDP
session only starts/acks the screencast. Binds to 127.0.0.1 by default, never to 0.0.0.0. Runs as the systemd --user service ccc-view-<port>.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import common as C
from ..config import RUN

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CCC live view</title><style>
:root{color-scheme:dark}body{margin:0;background:#111;color:#ddd;font:13px/1.4 system-ui,sans-serif}
main{display:flex;flex-wrap:wrap;gap:10px;padding:10px}#screen{flex:3 1 640px;min-width:0}
#screen img{width:100%;height:auto;border:1px solid #333;background:#000}
aside{flex:1 1 300px;min-width:0}pre{white-space:pre-wrap;word-break:break-word;margin:0;font:12px/1.45 ui-monospace,monospace}
h1{font-size:14px;margin:0 0 6px}#st{color:#8a8;margin-bottom:6px}
#alert{display:none;background:#a00;color:#fff;padding:8px 12px;font-weight:600;white-space:pre-wrap}</style></head><body>
<div id="alert"></div><main>
<section id="screen"><h1>Contest browser (read-only)</h1><div id="st">…</div><img src="/stream" alt="live view"></section>
<aside><h1>Last 20 events</h1><pre id="ev">…</pre></aside></main><script>
async function tick(){try{const h=await (await fetch('/healthz',{cache:'no-store'})).json();
document.getElementById('st').textContent=`${h.page||'no tab'} · frame ${h.frame_age_s==null?'-':h.frame_age_s+'s'} old · ${h.viewers} viewer(s)`;
const e=await (await fetch('/events',{cache:'no-store'})).json();
document.getElementById('ev').textContent=e.map(x=>`${x.t} ${x.type}${x.level!=null?' L'+x.level:''} ${x.info}`).join('\\n')||'(none)';
const a=await (await fetch('/alert',{cache:'no-store'})).json(),b=document.getElementById('alert');
b.style.display=a&&a.type?'block':'none';if(a&&a.type)b.textContent=`THE TEAM NEEDS YOU · ${a.t} (${Math.round(a.age_s/60)} min ago) · ${a.type}: ${a.text}`;}
catch(err){document.getElementById('st').textContent='view server unreachable'}}
tick();setInterval(tick,2000);</script></body></html>"""

MAX_VIEWERS = 8


def resolve_bind(bind: str) -> str:
    """'127.0.0.1'/'localhost', or an explicit address. Never 0.0.0.0 / ::."""
    if bind == "localhost":
        bind = "127.0.0.1"
    try:
        ip = ipaddress.ip_address(bind)
    except ValueError as exc:
        raise C.BridgeError(f"--bind {bind!r}: not 127.0.0.1 or an IP address") from exc
    if ip.is_unspecified:
        raise C.BridgeError("refusing to bind the live view to all interfaces (0.0.0.0 / ::)")
    return str(ip)


def unit_name(port: int) -> str:
    return f"ccc-view-{port}"


def last_events(n: int = 20) -> list[dict]:
    """The last n events, one short line each (events are already redacted; redacted again for safety)."""
    p = RUN / "events.jsonl"
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 256_000))
            lines = f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        info = []
        for k in ("file_id", "correct", "score", "message", "summary", "reason", "detail", "source", "worker",
                  "state", "capability", "down_s", "kind"):
            v = e.get(k)
            if v not in (None, "", [], {}):
                info.append(f"{k}={v}" if k in ("correct", "score", "down_s", "kind", "state", "worker") else str(v))
        out.append({"t": str(e.get("ts", ""))[11:19], "type": e.get("type"), "level": e.get("level"),
                    "info": C.redact_text(" · ".join(info))[:220]})
    return out


ALERT_TYPES = ("human.ask", "health.failed")


def last_alert(tail_bytes: int = 2_000_000) -> dict:
    """The latest human.ask / health.failed event, unless the human answered after it (a later `human` /
    `human.<x>` event other than human.ask). {} when there is nothing to show."""
    p = RUN / "events.jsonl"
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - tail_bytes))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = str(e.get("type") or "")
        if t in ALERT_TYPES:
            text = e.get("text") or " · ".join(str(e[k]) for k in ("component", "reason", "detail") if e.get(k))
            ts = str(e.get("ts", ""))
            try:
                age = time.time() - datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                age = 0.0
            return {"t": ts[11:19], "type": t, "text": C.redact_text(str(text))[:400], "age_s": round(age)}
        if t == "human" or (t.startswith("human.") and t not in ALERT_TYPES):
            return {}  # answered
    return {}


class View:
    def __init__(self, cdp_port: int, fps: float, quality: int):
        self.cdp_port, self.fps, self.quality = cdp_port, max(0.5, min(fps, 10.0)), quality
        self.frame: bytes | None = None
        self.frame_seq = 0
        self.frame_at = 0.0
        self.page_url = ""
        self.viewers = 0
        self.new_frame = asyncio.Event()

    # ---- screencast -------------------------------------------------------------------------
    def _set_frame(self, data: bytes) -> None:
        self.frame, self.frame_at = data, time.time()
        self.frame_seq += 1
        self.new_frame.set()
        self.new_frame = asyncio.Event()

    async def screencast_loop(self) -> None:
        from .conn import connect, pick
        while True:
            try:
                async with connect(self.cdp_port) as browser:
                    await self._cast(browser, pick)
            except Exception as exc:  # noqa: BLE001
                C.log.info("view: %s; reconnecting", str(exc)[:160])
            self.page_url = ""
            await asyncio.sleep(3)

    async def _cast(self, browser, pick) -> None:
        last_ack = [0.0]
        while browser.is_connected():
            page, _ = await pick(browser)
            if page is None:
                await asyncio.sleep(3)
                continue
            session = await page.context.new_cdp_session(page)

            def on_frame(params, session=session):
                try:
                    self._set_frame(base64.b64decode(params["data"]))
                except Exception:  # noqa: BLE001
                    pass
                # Chrome sends the next frame only after this ack: delaying it caps the rate at the source
                delay = max(0.0, 1.0 / self.fps - (time.time() - last_ack[0]))

                async def ack():
                    await asyncio.sleep(delay)
                    last_ack[0] = time.time()
                    try:
                        await session.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
                    except Exception:  # noqa: BLE001
                        pass
                asyncio.ensure_future(ack())
            session.on("Page.screencastFrame", on_frame)
            try:  # a first frame even when nothing repaints
                shot = await session.send("Page.captureScreenshot", {"format": "jpeg", "quality": self.quality})
                self._set_frame(base64.b64decode(shot["data"]))
            except Exception:  # noqa: BLE001
                pass
            await session.send("Page.startScreencast", {"format": "jpeg", "quality": self.quality,
                                                         "maxWidth": 1600, "maxHeight": 1000, "everyNthFrame": 1})
            self.page_url = page.url.split("?")[0][:120]
            C.log.info("view: screencast of %s", self.page_url)
            try:
                while browser.is_connected() and not page.is_closed():
                    await asyncio.sleep(5)
                    now, _ = await pick(browser)
                    if now is not None and now != page:
                        break  # the contest tab changed: follow it
                    self.page_url = page.url.split("?")[0][:120]
            finally:
                try:
                    await session.send("Page.stopScreencast")
                    await session.detach()
                except Exception:  # noqa: BLE001
                    pass

    # ---- HTTP (GET only) --------------------------------------------------------------------
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        except Exception:  # noqa: BLE001
            writer.close()
            return
        try:
            method, path = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")[:2]
        except ValueError:
            method, path = "", ""
        path = path.split("?")[0]
        try:
            if method not in ("GET", "HEAD"):
                await self._send(writer, 405, b"read-only view: GET only\n", "text/plain", {"Allow": "GET, HEAD"})
            elif path == "/":
                await self._send(writer, 200, PAGE.encode(), "text/html; charset=utf-8")
            elif path == "/frame.jpg":
                await self._send(writer, 200 if self.frame else 503, self.frame or b"no frame yet\n",
                                 "image/jpeg" if self.frame else "text/plain")
            elif path == "/events":
                await self._send(writer, 200, json.dumps(last_events()).encode(), "application/json")
            elif path == "/alert":
                await self._send(writer, 200, json.dumps(last_alert()).encode(), "application/json")
            elif path == "/healthz":
                h = {"page": self.page_url, "frames": self.frame_seq, "viewers": self.viewers, "fps_cap": self.fps,
                     "frame_age_s": round(time.time() - self.frame_at, 1) if self.frame_at else None}
                await self._send(writer, 200, json.dumps(h).encode(), "application/json")
            elif path == "/stream":
                await self._stream(writer)
            else:
                await self._send(writer, 404, b"not found\n", "text/plain")
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def _send(self, writer, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}.get(code, "")
        hdr = [f"HTTP/1.1 {code} {reason}", f"Content-Type: {ctype}", f"Content-Length: {len(body)}",
               "Cache-Control: no-store", "Connection: close", "X-Content-Type-Options: nosniff"]
        hdr += [f"{k}: {v}" for k, v in (extra or {}).items()]
        writer.write(("\r\n".join(hdr) + "\r\n\r\n").encode() + body)
        await writer.drain()

    async def _stream(self, writer) -> None:
        if self.viewers >= MAX_VIEWERS:
            await self._send(writer, 503, b"too many viewers\n", "text/plain")
            return
        self.viewers += 1
        try:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\n"
                         b"Cache-Control: no-store\r\nConnection: close\r\n\r\n")
            sent = -1
            while True:
                if self.frame is not None and self.frame_seq != sent:
                    sent = self.frame_seq
                    writer.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(self.frame)).encode() + b"\r\n\r\n" + self.frame + b"\r\n")
                    await writer.drain()
                    await asyncio.sleep(1.0 / self.fps)
                try:  # next frame, or re-send the last one every 2 s so the viewer stays alive
                    await asyncio.wait_for(self.new_frame.wait(), 2)
                except asyncio.TimeoutError:
                    sent = -1
        finally:
            self.viewers -= 1


async def serve(port: int, bind_ip: str, cdp_port: int, fps: float, quality: int) -> None:
    v = View(cdp_port, fps, quality)
    server = await asyncio.start_server(v.handle, host=bind_ip, port=port, reuse_address=True)
    C.log.info("view: http://%s:%s/ (read-only, CDP %s, ≤%.1f fps, JPEG q%s)", bind_ip, port, cdp_port, v.fps, quality)
    cast = asyncio.ensure_future(v.screencast_loop())
    try:
        async with server:
            await server.serve_forever()
    finally:
        cast.cancel()


def url_for(bind_ip: str, port: int) -> str:
    host = socket.gethostname() if not bind_ip.startswith("127.") else bind_ip
    return f"http://{host}:{port}/  (= http://{bind_ip}:{port}/)"


def health(bind_ip: str, port: int, timeout: float = 2) -> dict | None:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{bind_ip}:{port}/healthz", timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001
        return None


def log_path(port: int) -> Path:
    return RUN / f"view-{port}.log"
