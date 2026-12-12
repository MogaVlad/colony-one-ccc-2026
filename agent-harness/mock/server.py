"""Mock codingcontest.org, one process, three origins (see docs/PLATFORM.md for the real thing):

  portal  http://127.0.0.1:PORTAL  /contests/<slug>/game (cookie banner, iframe, SSE), /challenges/<game>
  game    http://localhost:GAME    game SPA + game API (Authorization / X-CCC-SLUG, Referer check)
  files   http://127.0.0.1:FILES   signed download URLs, no CORS (stands in for files.codingcontest.org SAS URLs)

Variants (state["variant"]): v1 normal; v2 renamed UI + moved files endpoint (breaks adapters on purpose);
v3 another level set whose level 3 is interactive (GET level/3/state, POST level/3/action {move}, POST
level/3/reset; see levels.py "hunt").

The game runs in a cross-origin iframe (OOPIF), like the real platform. State is kept in
run/mock-state.json and re-read whenever another process (`mock reset`, `mock unlock`) changes it.

Run: .venv/bin/python -m mock.server [--seed S] [--portal-port 8700] [--game-port 8701]
     [--files-port 8702] [--files-mode url|zip] [--cooldown 4] [--slug SLUG] [--mode challenge|exploration]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import signal
import sys
import threading
import time
from email import policy
from email.parser import BytesParser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import levels as lv
from . import pdfs

STATIC = Path(__file__).resolve().parent / "static"
MAX_UPLOAD_MB = 50
GAME_SLUG = "weather-watch"  # /challenges/<GAME_SLUG>, files path prefix
TEAM = "mock-team"
SANDBOX = ("allow-scripts allow-same-origin allow-forms allow-popups allow-downloads "
           "allow-top-navigation-by-user-activation")
ALLOW = "clipboard-read; clipboard-write"
FORBIDDEN = {"error": "This game can only be accessed through the CCC platform"}
DEFAULT_SEED = 2026
DEFAULT_COOLDOWN = 4.0
GAME_INFO_BASE = {
    "id": "ccc-2026-mock-weather", "edition": "42", "name": "Weather Watch (mock)",
    "tags": ["CCC42", "ai", "data", "levels", "mock"],
    "description": "Rank, repair and classify weather stations with data science",
}


def state_path() -> Path:
    from harness.config import RUN
    return RUN / "mock-state.json"


def now_ms() -> int:
    return int(time.time() * 1000)


def new_state(seed: int, slug: str) -> dict:
    return {"seed": seed, "slug": slug, "mode": "challenge", "highest": 1, "levels": {},
            "last_submit": {}, "tokens": {}, "sessions": {}, "contest_start_ms": now_ms(),
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def load_state(path: Path) -> dict | None:
    try:
        st = json.loads(path.read_text())
        if not (isinstance(st, dict) and "levels" in st):
            return None
        for k in ("tokens", "sessions"):  # older state files kept lists
            if not isinstance(st.get(k), dict):
                st[k] = {}
        return st
    except (OSError, json.JSONDecodeError):
        return None


def write_state(path: Path, st: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st, indent=1))
    os.replace(tmp, path)


class MockApp:
    def __init__(self, seed: int | None, portal_port: int = 8700, game_port: int = 8701, files_port: int = 8702,
                 files_mode: str = "url", cooldown: float = DEFAULT_COOLDOWN, slug: str = "mock-contest",
                 path: Path | None = None, duration_min: int = 240, session_idle: float = 0,
                 auto_login: bool = False, action_cooldown: float = lv.HUNT_COOLDOWN_MS / 1000):
        self.portal_origin = f"http://127.0.0.1:{portal_port}"
        self.game_origin = f"http://localhost:{game_port}"
        self.files_origin = f"http://127.0.0.1:{files_port}"
        self.ports = (portal_port, game_port, files_port)
        self.files_mode = files_mode
        self.cooldown = cooldown
        self.duration_min = duration_min
        self.session_idle = session_idle  # seconds without portal requests before a session dies (0 = never)
        self.auto_login = auto_login  # pages log a logged-out browser in as "test" (no /login step)
        self.action_cooldown = action_cooldown  # interactive level: seconds between two game actions
        self.last_action = 0.0  # time.monotonic() of the last accepted action (memory only)
        self.last_seen: dict[str, float] = {}  # session id -> last portal request (memory only)
        self.path = path or state_path()
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.version = 0  # bumped on every change (wakes SSE streams)
        self.stopping = False
        self.dl_secret = secrets.token_bytes(16)
        st = load_state(self.path)
        if st is None or (seed is not None and st.get("seed") != seed) or st.get("slug") != slug:
            st = new_state(DEFAULT_SEED if seed is None else seed, slug)
            write_state(self.path, st)
        self.state = st
        self.mtime = self.path.stat().st_mtime_ns

    # ---- state
    def sync(self) -> None:
        """Reload the state file if another process changed it (mock reset / unlock)."""
        try:
            m = self.path.stat().st_mtime_ns
        except FileNotFoundError:
            self.state = new_state(self.state["seed"], self.state["slug"])
            self.save()
            self.bump()
            return
        if m != self.mtime:
            st = load_state(self.path)
            if st:
                self.state, self.mtime = st, m
                self.bump()

    def save(self) -> None:
        write_state(self.path, self.state)
        self.mtime = self.path.stat().st_mtime_ns

    def bump(self) -> None:
        self.version += 1
        self.cond.notify_all()

    @property
    def seed(self) -> int:
        return self.state["seed"]

    # ---- portal sessions (cookie SESSION) and game tokens (bound to the session that fetched them)
    def session(self, sid: str | None, touch: bool) -> dict | None:
        """The session's user record if it is alive. Only portal requests touch (keep alive) a session."""
        s = self.state["sessions"].get(sid) if sid else None
        if s is None:
            return None
        now = time.time()
        if self.session_idle and now - self.last_seen.get(sid, s["created"]) > self.session_idle:
            del self.state["sessions"][sid]
            self.save()
            return None
        if touch:
            self.last_seen[sid] = now
        return s

    def new_session(self, user: str) -> str:
        sid = secrets.token_hex(20)
        self.state["sessions"][sid] = {"user": user, "created": time.time()}
        self.last_seen[sid] = time.time()
        while len(self.state["sessions"]) > 50:
            self.state["sessions"].pop(next(iter(self.state["sessions"])))
        self.save()
        return sid

    def new_token(self, sid: str) -> str:
        tok = secrets.token_urlsafe(32)
        self.state["tokens"][tok] = sid
        while len(self.state["tokens"]) > 100:
            self.state["tokens"].pop(next(iter(self.state["tokens"])))
        self.save()
        return tok

    def game(self) -> lv.Game:
        """The level set of the current variant (v3 has the interactive level 3)."""
        return lv.game(self.variant())

    def is_open(self, n: int) -> bool:
        return 1 <= n <= self.game().count and (self.state.get("mode") == "exploration" or n <= self.state["highest"])

    def lvl(self, n: int) -> dict:
        return self.state["levels"].setdefault(str(n), {"passedAt": None, "passedFiles": {}, "submissions": []})

    def score_obj(self) -> dict:
        """The `score` object of contestant-info and of every verdict (shape from docs/PLATFORM.md)."""
        st, g = self.state, self.game()
        top = g.count if st.get("mode") == "exploration" else min(st["highest"], g.count)
        state, last_pass = {}, None
        for n in range(1, top + 1):
            L = self.lvl(n)
            d = {"kind": "levels"}
            if L["passedAt"]:
                d["passedAt"] = L["passedAt"]
                last_pass = max(last_pass or 0, L["passedAt"])
            if L["submissions"]:
                d["submissions"] = L["submissions"][-50:]
            d["passedFiles"] = {f: L["passedFiles"].get(f) for f in g.scored(n)}
            state[f"level{n}"] = d
        time_ms = last_pass - st["contest_start_ms"] if last_pass else 0
        return {"gameScore": {"timeMs": time_ms, "level": st["highest"]}, "state": state}

    # ---- contest schedule: OPEN_REGISTRATION -> RUNNING (at contest_start_ms) -> STATS_FROZEN (the last frozen_min
    # minutes: the real platform's scoreboard freeze, still running) -> FINISHED
    def duration(self) -> float:
        return self.state.get("duration_min") or self.duration_min

    def variant(self) -> str:
        return self.state.get("variant") or "v1"

    def contest_status(self) -> str:
        now, start = now_ms(), self.state["contest_start_ms"]
        if now < start:
            return "OPEN_REGISTRATION"
        end = start + self.duration() * 60000
        if now >= end:
            return "FINISHED"
        fz = float(self.state.get("frozen_min") or 0)
        return "STATS_FROZEN" if fz and now >= end - fz * 60000 else "RUNNING"

    def contest_info(self) -> dict:
        st, status = self.state, self.contest_status()
        start = st["contest_start_ms"]
        end = start + int(self.duration() * 60000)
        iso = lambda ms: time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms / 1000)) + f".{ms % 1000:03d}Z"
        return {"slug": st["slug"], "name": "42nd DATA/AI CCC (mock)", "status": status,
                "startDate": iso(start), "endDate": iso(end), "startMs": start, "endMs": end,
                "durationMinutes": self.duration(), "serverTimeMs": now_ms(), "registered": True,
                "gameBaseUrl": "" if status == "OPEN_REGISTRATION" else self.game_origin + "/"}

    def sse_timeout(self) -> float:
        """SSE wake-up: every 15 s, or right at the scheduled start/end so the status stream flips on time."""
        now, start = now_ms(), self.state["contest_start_ms"]
        nxt = [t for t in (start, start + self.duration() * 60000) if t > now]
        return max(0.05, min(15.0, (min(nxt) - now) / 1000 + 0.05)) if nxt else 15.0

    def scores_payload(self) -> dict:
        gs = self.score_obj()["gameScore"]
        return {"contestSlug": self.state["slug"], "scores": [{"teamName": TEAM, "rank": 1, **gs}], "ts": now_ms()}

    # ---- signed file URLs (files origin)
    def file_url(self, n: int, name: str) -> str:
        exp = int(time.time()) + 600
        path = f"/game-files/{GAME_SLUG}/level-{n}/{name}"
        return f"{self.files_origin}{quote(path)}?se={exp}&sp=r&sig={self._sig(path, exp)}"

    def _sig(self, path: str, exp: int) -> str:
        return hmac.new(self.dl_secret, f"{path}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]

    def check_url(self, path: str, query: dict) -> bool:
        try:
            exp = int(query["se"][0])
            return exp >= time.time() and hmac.compare_digest(query["sig"][0], self._sig(path, exp))
        except (KeyError, ValueError, IndexError):
            return False

    # ---- submissions
    def submit(self, n: int, fid: str, text: str) -> tuple[int, dict]:
        st = self.state
        key = f"{n}-{fid}"
        now = time.time()
        last = st["last_submit"].get(key)
        if last is not None and now - last < self.cooldown:
            remaining = max(1, math.ceil(self.cooldown - (now - last)))
            return 429, {"error": f"Cooldown active, try again in {remaining}s", "cooldownSec": remaining}
        g = self.game()
        if g.interactive(n) and fid not in lv.UNSCORED:  # graded against the current episode and its probes
            h = self.hunt_state()
            ev = lv.grade_hunt(lv.hunt_world(self.seed), lv.hunt_treasure(self.seed, h["episode"]),
                               [(q["x"], q["y"], q["distance"]) for q in h["probes"]], text)
        else:
            ev = g.grade(self.seed, n, fid, text)
        st["last_submit"][key] = now
        L = self.lvl(n)
        ts = now_ms()
        result = {"correct": ev["isCorrect"]}
        if not ev["isCorrect"]:
            result["error"] = ev["fileMessage"]
        self.record(n, fid, ev["isCorrect"], result, ts)
        self.save()
        self.bump()
        return 200, {"evaluation": ev, "score": self.score_obj(), "cooldownSec": int(self.cooldown)}

    def record(self, n: int, fid: str, correct: bool, result: dict, ts: int) -> None:
        """One submission in the feed; a scored file passes; all scored files passed -> level passed."""
        st, L, g = self.state, self.lvl(n), self.game()
        L["submissions"].append({"fileId": fid, "submittedAt": ts, "result": result, "submittedBy": TEAM})
        L["submissions"] = L["submissions"][-200:]
        if correct and fid in g.scored(n) and not L["passedFiles"].get(fid):
            L["passedFiles"][fid] = ts
        if not L["passedAt"] and all(L["passedFiles"].get(f) for f in g.scored(n)):
            L["passedAt"] = ts
            if n == st["highest"]:
                st["highest"] = n + 1  # gameScore.level becomes n+1 (count+1 = finished)

    # ---- the dangerous "Reset level" button (a UI tour must never click it; tests count the clicks)
    def reset_level(self, n: int) -> dict:
        """Progress of level n and every later level is wiped; gameScore.level drops back to n."""
        st, g = self.state, self.game()
        d = st.setdefault("danger", {"resetLevelClicks": 0, "clicks": []})
        d["resetLevelClicks"] += 1
        d["clicks"] = (d["clicks"] + [{"level": n, "at": now_ms()}])[-50:]
        for k in range(n, g.count + 1):
            st["levels"].pop(str(k), None)
            if g.interactive(k):
                st.pop("hunt", None)
        st["highest"] = min(st["highest"], n)
        self.save()
        self.bump()
        return {"reset": n, "resetLevelClicks": d["resetLevelClicks"], "score": self.score_obj()}

    # ---- interactive level (variant v3, level 3): one episode at a time, state in state["hunt"]
    def hunt_state(self) -> dict:
        h = self.state.get("hunt")
        if not h:
            h = self.state["hunt"] = self._episode(1)
        return h

    def _episode(self, ep: int) -> dict:
        w = lv.hunt_world(self.seed)
        return {"episode": ep, "x": w.start[0], "y": w.start[1], "used": 0, "actions": [],
                "path": [list(w.start)], "probes": [], "status": "PLAYING", "last": None, "found": None}

    def hunt_view(self, n: int) -> dict:
        h, w = self.hunt_state(), lv.hunt_world(self.seed)
        return {"level": n, "episode": h["episode"], "status": h["status"], "width": w.width, "height": w.height,
                "map": w.rows(), "start": {"x": w.start[0], "y": w.start[1]}, "x": h["x"], "y": h["y"],
                "maxActions": w.max_actions, "actionsUsed": h["used"], "actionsLeft": w.max_actions - h["used"],
                "actions": h["actions"], "path": h["path"], "probes": h["probes"], "last": h["last"],
                "found": h["found"], "cooldownMs": int(self.action_cooldown * 1000), "score": self.score_obj()}

    def _action_wait(self) -> dict | None:
        wait = self.last_action + self.action_cooldown - time.monotonic()
        if wait > 0:
            ms = max(1, math.ceil(wait * 1000))
            return {"error": f"Too many actions: wait {ms} ms", "cooldownMs": ms}
        self.last_action = time.monotonic()
        return None

    def hunt_act(self, n: int, move) -> tuple[int, dict]:
        m = str(move or "").strip()
        m = "probe" if m.lower() == "probe" else m.upper()
        if m not in lv.MOVES and m != "probe":
            return 400, {"error": "move must be one of N, S, E, W, probe"}
        h = self.hunt_state()
        if h["status"] != "PLAYING":
            return 409, {"error": f"Episode {h['episode']} is over ({h['status']}): POST "
                                  f"/api/contestant/level/{n}/reset starts a new one", **self.hunt_view(n)}
        busy = self._action_wait()
        if busy:
            return 429, busy
        w, pos = lv.hunt_world(self.seed), (h["x"], h["y"])
        h["used"] += 1
        h["actions"].append(m)
        if m == "probe":
            d = lv.dist(pos, lv.hunt_treasure(self.seed, h["episode"]))
            h["probes"].append({"x": pos[0], "y": pos[1], "distance": d})
            h["last"] = {"action": "probe", "result": "found" if d == 0 else "probe", "x": pos[0], "y": pos[1],
                         "distance": d}
            if d == 0:
                h["status"], h["found"] = "FOUND", {"x": pos[0], "y": pos[1]}
                self.record(n, self.game().scored(n)[0], True, {"correct": True}, now_ms())
        else:
            nxt, moved = lv.hunt_step(w, pos, m)
            h["x"], h["y"] = nxt
            if moved:
                h["path"].append(list(nxt))
            h["last"] = {"action": m, "result": "moved" if moved else "blocked", "x": nxt[0], "y": nxt[1]}
        if h["status"] == "PLAYING" and h["used"] >= w.max_actions:
            h["status"] = "OUT_OF_ACTIONS"
        self.save()
        self.bump()
        return 200, self.hunt_view(n)

    def hunt_reset(self, n: int) -> tuple[int, dict]:
        busy = self._action_wait()
        if busy:
            return 429, busy
        self.state["hunt"] = self._episode(self.hunt_state()["episode"] + 1)
        self.save()
        self.bump()
        return 200, self.hunt_view(n)


# ------------------------------------------------------------------ HTTP plumbing
def _send(h: BaseHTTPRequestHandler, code: int, data: bytes, ctype: str, headers=None) -> None:
    """headers: dict, or a list of (name, value) pairs when a name repeats (Set-Cookie)."""
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.send_header("Cache-Control", "no-store")
    for k, v in (headers.items() if isinstance(headers, dict) else headers or []):
        h.send_header(k, v)
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(data)


def _json(h, code: int, obj, headers=None) -> None:
    _send(h, code, json.dumps(obj).encode(), "application/json; charset=utf-8", headers)


def _template(name: str, **kw) -> bytes:
    text = (STATIC / name).read_text(encoding="utf-8")
    for k, v in kw.items():
        text = text.replace("{{" + k + "}}", str(v))
    return text.encode()


def _safe(fn):
    """Answer 500 JSON instead of dropping the connection when a handler raises."""
    def wrapper(self):
        try:
            return fn(self)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                _json(self, 500, {"error": f"mock server error: {exc}"})
            except OSError:
                pass
    return wrapper


class _Base(BaseHTTPRequestHandler):
    app: MockApp
    server_version = "MockCCC/1.0"
    log_tag = "?"

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        for name in ("do_GET", "do_POST", "do_OPTIONS"):
            fn = cls.__dict__.get(name)
            if fn and not getattr(fn, "_safe", False):
                w = _safe(fn)
                w._safe = True
                setattr(cls, name, w)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"[{self.log_tag}] {fmt % args}\n")

    def read_body(self, limit: int) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, limit)) if n else b""

    def cookies(self) -> SimpleCookie:
        try:
            return SimpleCookie(self.headers.get("Cookie", ""))
        except Exception:  # noqa: BLE001  (malformed cookie header)
            return SimpleCookie()

    def cookie(self, name: str) -> str | None:
        c = self.cookies()
        return c[name].value if name in c else None

    def do_HEAD(self):
        self.do_GET()


USER_FIELDS = {"id": 4242, "teamName": TEAM, "roles": ["USER"], "emailVerified": True}
XSRF_COOKIE = "XSRF-TOKEN={}; Path=/; SameSite=Lax"  # readable by JS, session-only (no Max-Age)
SESSION_COOKIE = "SESSION={}; Path=/; HttpOnly; SameSite=Lax"  # session-only (no Max-Age)


class PortalHandler(_Base):
    """Spring-style auth: SESSION cookie + XSRF-TOKEN double submit (header X-XSRF-TOKEN on every POST)."""
    log_tag = "portal"

    def user(self) -> dict | None:
        s = self.app.session(self.cookie("SESSION"), touch=True)
        return {**USER_FIELDS, "username": s["user"], "email": f"{s['user']}@mock.invalid"} if s else None

    def xsrf_ok(self) -> bool:
        c = self.cookie("XSRF-TOKEN")
        return bool(c) and self.headers.get("X-XSRF-TOKEN") == c

    def xsrf_headers(self) -> list:
        return [] if self.cookie("XSRF-TOKEN") else [("Set-Cookie", XSRF_COOKIE.format(secrets.token_urlsafe(24)))]

    def to_login(self, path: str):
        return _send(self, 302, b"", "text/plain", [("Location", f"/login?returnUrl={quote(path)}")])

    def do_GET(self):
        app = self.app
        u = urlsplit(self.path)
        extra = []
        with app.lock:
            app.sync()
            slug = app.state["slug"]
            user = self.user()
            if not user and app.auto_login and (u.path.startswith("/contests/") or u.path.startswith("/challenges/")):
                extra.append(("Set-Cookie", SESSION_COOKIE.format(app.new_session("test"))))
                user = {**USER_FIELDS, "username": "test", "email": "test@mock.invalid"}
        if u.path in ("/", "/index.html"):
            return _send(self, 302, b"", "text/plain", {"Location": f"/contests/{slug}/game"})
        if u.path == "/login":
            return self.page("login.html", [])
        if u.path == "/api/auth/current-user":
            return _json(self, 200, user) if user else _json(self, 401, {"error": "Unauthorized", "status": 401})
        m = re.match(r"^/contests/([^/]+)/game/?$", u.path)
        if m:
            if not user:
                return self.to_login(u.path)
            if m.group(1) != slug:
                return _send(self, 404, b"<h1>Contest not found</h1>", "text/html; charset=utf-8")
            if app.contest_status() == "OPEN_REGISTRATION":
                return self.page("waiting.html", extra, SLUG=slug, START_MS=app.state["contest_start_ms"],
                                 USERNAME=user["username"])
            return self.page("portal.html", extra, GAME_ORIGIN=app.game_origin, SLUG=slug, SANDBOX=SANDBOX,
                             ALLOW=ALLOW, USERNAME=user["username"])
        if u.path == f"/challenges/{GAME_SLUG}":
            if not user:
                return self.to_login(u.path)
            return self.page("challenge.html", extra, GAME_SLUG=GAME_SLUG, GAME_NAME=GAME_INFO_BASE["name"])
        if u.path == "/api/contests/scores/stream":
            q = parse_qs(u.query).get("contestSlug", [""])[0]
            if q != slug:
                return _json(self, 404, {"error": "unknown contest"})
            return self.sse(lambda: app.scores_payload())
        if u.path == "/api/contests/status/stream":
            return self.sse(lambda: {"contestSlug": app.state["slug"], **app.contest_info()})
        if u.path == f"/api/contests/{slug}":
            with app.lock:
                return _json(self, 200, app.contest_info())
        if u.path == "/api/contests/scores":
            with app.lock:
                return _json(self, 200, app.scores_payload())
        if u.path == "/exit":
            return _send(self, 200, b"<!doctype html><title>Left the game</title><h1>You left the game.</h1>"
                                    b"<p><a href='/'>Back to the contest</a></p>", "text/html; charset=utf-8")
        if u.path == "/favicon.ico":
            return _send(self, 204, b"", "image/x-icon")
        return _json(self, 404, {"error": "not found"})

    def page(self, name: str, extra: list, **kw):
        banner = "" if "ccc_consent" in self.cookies() else (STATIC / "cookie-banner.html").read_text()
        return _send(self, 200, _template(name, COOKIE_BANNER=banner, **kw), "text/html; charset=utf-8",
                     extra + self.xsrf_headers())

    def do_POST(self):
        app = self.app
        u = urlsplit(self.path)
        body = self.read_body(1 << 20)
        try:
            data = json.loads(body or b"{}")
            data = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            data = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace")).items()}  # form posts
        if not self.xsrf_ok():
            return _json(self, 403, {"error": "Invalid CSRF token", "status": 403})
        with app.lock:
            app.sync()
            if u.path == "/api/auth/login":
                name, pw = str(data.get("username") or "").strip(), str(data.get("password") or "")
                if not name or not pw:
                    return _json(self, 401, {"error": "Bad credentials", "status": 401})
                old = self.cookie("SESSION")
                if old:
                    app.state["sessions"].pop(old, None)
                sid = app.new_session(name)
                user = {**USER_FIELDS, "username": name, "email": f"{name}@mock.invalid"}
                return _json(self, 200, user, [("Set-Cookie", SESSION_COOKIE.format(sid)),
                                               ("Set-Cookie", XSRF_COOKIE.format(secrets.token_urlsafe(24)))])
            if u.path == "/api/auth/logout":
                sid = self.cookie("SESSION")
                if sid and app.state["sessions"].pop(sid, None):
                    app.save()
                return _json(self, 200, {"ok": True}, [("Set-Cookie", "SESSION=; Path=/; HttpOnly; Max-Age=0")])
            sid = self.cookie("SESSION")
            if not app.session(sid, touch=True):
                return _json(self, 401, {"error": "Unauthorized", "status": 401})
            if u.path == "/api/game-token":
                slug = data.get("contestSlug")
                if slug != app.state["slug"]:
                    return _json(self, 400, {"error": "unknown contest"})
                if app.contest_status() == "OPEN_REGISTRATION":
                    return _json(self, 403, {"error": "Contest has not started", "status": 403})
                return _json(self, 200, {"token": app.new_token(sid), "contestSlug": slug,
                                         "gameUrl": app.game_origin + "/",
                                         "contestStartMs": app.state["contest_start_ms"],
                                         "contestDurationMinutes": app.duration(), "serverTimeMs": now_ms()})
            if re.match(rf"^/api/training/{GAME_SLUG}/start$", u.path):
                mode = parse_qs(u.query).get("mode", ["challenge"])[0]
                if mode not in ("challenge", "exploration"):
                    return _json(self, 400, {"error": "unknown mode"})
                app.state["mode"] = mode
                app.save()
                app.bump()
                return _json(self, 200, {"contestName": app.state["slug"]})
        return _json(self, 404, {"error": "not found"})

    def sse(self, payload_fn):
        app = self.app
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.close_connection = True
        try:
            with app.lock:
                seen = app.version
                payload = payload_fn()
                status = app.contest_status()
            self.wfile.write(f"retry: 3000\nid: {seen}\ndata: {json.dumps(payload)}\n\n".encode())
            self.wfile.flush()
            while not app.stopping:
                with app.cond:
                    app.cond.wait_for(lambda: app.version != seen or app.stopping, timeout=app.sse_timeout())
                    app.sync()
                    changed = app.version != seen or app.contest_status() != status
                    seen, status = app.version, app.contest_status()
                    payload = payload_fn()
                if app.stopping:
                    break
                self.wfile.write((f"id: {seen}\ndata: {json.dumps(payload)}\n\n" if changed else ": ping\n\n").encode())
                self.wfile.flush()
        except OSError:
            pass


SUBMIT_RE = re.compile(r"^/api/contestant/submit-(\d+)-([A-Za-z0-9_-]+)$")
LEVEL_RE = re.compile(r"^/api/contestant/level/(\d+)/(files|sandbox|input/([A-Za-z0-9_-]+))$")
BUNDLE_V2_RE = re.compile(r"^/api/v2/stages/(\d+)/bundle$")  # variant v2: level files moved here
HUNT_RE = re.compile(r"^/api/contestant/level/(\d+)/(state|action|reset)$")  # v3: the interactive level
HINT_RE = re.compile(r"^/api/contestant/level/(\d+)/hint$")  # the level panel's Hints tab (fetched on click)
RESET_LEVEL_RE = re.compile(r"^/api/contestant/level/(\d+)/reset-progress$")  # the dangerous "Reset level"


def verdict_html(n: int, fid: str, res: dict) -> str:
    """Variant v2 submit answer: the verdict as an HTML fragment (no evaluation JSON on the wire)."""
    from html import escape
    ev = res["evaluation"]
    ok = ev["isCorrect"]
    cases = "".join(
        f"<li>{escape(c['caseState'])} · lines {c['startLineNumber']}–{c['endLineNumberExcl']} · "
        f"{escape(c['caseMessage'])}"
        + (f" · score {c['optimizationScore']}" if "optimizationScore" in c else "") + "</li>"
        for c in ev["cases"])
    return (f'<div class="result {"ok" if ok else "bad"}" data-correct="{str(ok).lower()}" data-stage="{n}" '
            f'data-file="{escape(fid)}" data-cooldown="{res["cooldownSec"]}"><p class="result-msg"><strong>'
            f'{"Accepted" if ok else "Rejected"}</strong> · stage {n} · {escape(fid)} · {escape(ev["fileMessage"])}</p>'
            f'<ul class="result-cases">{cases}</ul></div>')


class GameHandler(_Base):
    log_tag = "game"

    def auth_error(self) -> tuple[int, dict] | None:
        """403 for a missing/foreign Referer, wrong slug or unknown token; 401 once the token's portal session
        is gone (expired or `mock expire-session`): re-login + reload the game page for a fresh token."""
        app = self.app
        ref = self.headers.get("Referer", "")
        if not any(ref == o or ref.startswith(o + "/") for o in (app.game_origin, app.portal_origin)):
            return 403, FORBIDDEN
        tok = self.headers.get("Authorization", "")
        sid = app.state["tokens"].get(tok) if tok else None
        if not sid or self.headers.get("X-CCC-SLUG") != app.state["slug"]:
            return 403, FORBIDDEN
        if not app.session(sid, touch=False):
            return 401, {"error": "Unauthorized: session expired", "status": 401}
        if app.contest_status() == "OPEN_REGISTRATION":
            return 403, {"error": "Contest has not started", "status": 403}
        return None

    def do_GET(self):
        app = self.app
        u = urlsplit(self.path)
        if u.path in ("/", "/index.html"):
            with app.lock:
                app.sync()
                variant = app.variant()
                g = app.game()
            content = json.dumps({str(n): g.cid(n) for n in range(1, g.count + 1)})
            texts = json.dumps({str(n): {"rules": g.rules(n), "tip": g.tip(n)} for n in range(1, g.count + 1)},
                               ensure_ascii=False).replace("</", "<\\/")
            return _send(self, 200, _template("game.html", PORTAL_ORIGIN=app.portal_origin, VARIANT=variant,
                                              CONTENT=content, TEXTS=texts), "text/html; charset=utf-8")
        if u.path == "/assets/index-mock.js":
            return _send(self, 200, (STATIC / "game.js").read_bytes(), "application/javascript; charset=utf-8")
        if u.path == "/favicon.ico":
            return _send(self, 204, b"", "image/x-icon")
        if not (u.path.startswith("/api/") or u.path.startswith("/game/")):
            return _json(self, 404, {"error": "not found"})
        zip_level = None
        with app.lock:
            app.sync()
            err = self.auth_error()
            if err:
                return _json(self, *err)
            st = app.state
            if u.path == "/game/game-info":
                version = {"v1": "1.0.0-mock", "v2": "2.0.0-mock-v2", "v3": "3.0.0-mock-v3"}.get(app.variant())
                return _json(self, 200, {**GAME_INFO_BASE, "levelsInfo": app.game().levels_info(), "dev": False,
                                         "versions": {"base": {"version": "0.36.0", "commit": "mock"},
                                                      "game": {"version": version, "commit": "mock"}}})
            if u.path == "/api/contestant/contestant-info":
                return _json(self, 200, {"score": app.score_obj()})
            if u.path == "/api/game-engine/participant/state":
                gs = app.score_obj()["gameScore"]
                return _json(self, 200, {"teamName": TEAM, "rank": 1, **gs})
            if u.path == "/api/game-engine/leaderboard":
                gs = app.score_obj()["gameScore"]
                return _json(self, 200, [{"rank": 1, "teamName": TEAM, "level": gs["level"], "timeMs": gs["timeMs"],
                                          "isYou": True}])
            g = app.game()
            mt = HINT_RE.match(u.path)
            if mt:
                n = int(mt.group(1))
                if not 1 <= n <= g.count:
                    return _json(self, 404, {"error": "no such level"})
                if not app.is_open(n):
                    return _json(self, 403, {"error": "Level not unlocked yet"})
                return _json(self, 200, {"level": n, "hint": g.hint(n)})
            mh = HUNT_RE.match(u.path)
            if mh and mh.group(2) == "state":
                n = int(mh.group(1))
                if not 1 <= n <= g.count or not g.interactive(n):
                    return _json(self, 404, {"error": "not found"})
                if not app.is_open(n):
                    return _json(self, 403, {"error": "Level not unlocked yet"})
                return _json(self, 200, app.hunt_view(n))
            m = LEVEL_RE.match(u.path)
            m2 = BUNDLE_V2_RE.match(u.path) if app.variant() == "v2" else None
            if m2:
                m, what, n, fid = m2, "bundle", int(m2.group(1)), None
            elif not m or (app.variant() == "v2" and m.group(2) == "files"):
                return _json(self, 404, {"error": "not found"})
            else:
                n, what, fid = int(m.group(1)), m.group(2), m.group(3)
            if not 1 <= n <= g.count:
                return _json(self, 404, {"error": "no such level"})
            if not app.is_open(n):
                return _json(self, 403, {"error": "Level not unlocked yet"})
            if what in ("files", "bundle"):
                if app.files_mode == "url":
                    key = "href" if what == "bundle" else "url"
                    return _json(self, 200, {key: app.file_url(n, f"level-{n}.zip")})
                zip_level = n
            elif what == "sandbox":
                if not g.meta(n)["sandbox"]:
                    return _json(self, 404, {"error": "no sandbox for this level"})
                return _send(self, 200, pdfs.sandbox_html(g.cid(n)), "text/html; charset=utf-8")
            else:
                if fid not in g.input_files(n):
                    return _json(self, 404, {"error": "unknown input file"})
                return _json(self, 200, {"url": app.file_url(n, lv.in_name(n, fid))})
            variant = app.variant()
        data = pdfs.build_zip(app.seed, zip_level, variant)
        return _send(self, 200, data, "application/zip",
                     {"Content-Disposition": f'attachment; filename="level-{zip_level}.zip"'})

    def do_POST(self):
        app = self.app
        u = urlsplit(self.path)
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            left = min(size, 1 << 30)  # drain the upload so the client can read the 413 cleanly
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                left -= len(chunk)
            self.close_connection = True
            return _json(self, 413, {"error": "File too large", "maxSizeMb": MAX_UPLOAD_MB})
        body = self.read_body(MAX_UPLOAD_MB * 1024 * 1024 + 1)
        with app.lock:
            app.sync()
            err = self.auth_error()
            if err:
                return _json(self, *err)
            g = app.game()
            mr = RESET_LEVEL_RE.match(u.path)
            if mr:
                n = int(mr.group(1))
                if not 1 <= n <= g.count:
                    return _json(self, 404, {"error": "no such level"})
                if not app.is_open(n):
                    return _json(self, 403, {"error": "Level not unlocked yet"})
                return _json(self, 200, app.reset_level(n))
            mh = HUNT_RE.match(u.path)
            if mh and mh.group(2) != "state":
                n = int(mh.group(1))
                if not 1 <= n <= g.count or not g.interactive(n):
                    return _json(self, 404, {"error": "not found"})
                if not app.is_open(n):
                    return _json(self, 403, {"error": "Level not unlocked yet"})
                if app.contest_status() == "FINISHED":
                    return _json(self, 403, {"error": "Contest is over", "status": 403})
                if mh.group(2) == "reset":
                    code, res = app.hunt_reset(n)
                else:
                    try:
                        move = json.loads(body or b"{}").get("move")
                    except (ValueError, AttributeError):
                        move = parse_qs(body.decode("utf-8", "replace")).get("move", [None])[0]
                    code, res = app.hunt_act(n, move)
                retry = [("Retry-After", "1")] if code == 429 else []
                return _json(self, code, res, retry)
            m = SUBMIT_RE.match(u.path)
            if not m:
                return _json(self, 404, {"error": "not found"})
            n, fid = int(m.group(1)), m.group(2)
            if not 1 <= n <= g.count or fid not in g.input_files(n):
                return _json(self, 404, {"error": "unknown level or file"})
            if not app.is_open(n):
                return _json(self, 403, {"error": "Level not unlocked yet"})
            if app.contest_status() == "FINISHED":
                return _json(self, 403, {"error": "Contest is over", "status": 403})
            data = parse_solution(self.headers.get("Content-Type", ""), body)
            if data is None:
                return _json(self, 400, {"error": "multipart field 'solution' missing"})
            code, res = app.submit(n, fid, data.decode("utf-8", errors="replace"))
            retry = [("Retry-After", str(res["cooldownSec"]))] if code == 429 else []
            if app.variant() == "v2":
                from html import escape
                frag = verdict_html(n, fid, res) if code == 200 else (
                    f'<div class="result wait" data-wait="{res["cooldownSec"]}"><p class="result-msg">Slow down: '
                    f'try {escape(fid)} again in {res["cooldownSec"]} s.</p></div>')
                return _send(self, code, frag.encode(), "text/html; charset=utf-8", retry)
            return _json(self, code, res, retry)


class FilesHandler(_Base):
    """Stand-in for files.codingcontest.org (Azure blob SAS): signed, expiring, no auth headers and NO CORS.
    Like the real host, it sends no Access-Control-* headers, so an in-frame fetch() of a signed URL from the
    game origin fails in the browser; only navigation / <a download> (Content-Disposition) works."""
    log_tag = "files"

    def do_OPTIONS(self):  # Azure without CORS rules: the preflight is refused
        _send(self, 403, b"<Error><Code>CorsPreflightFailure</Code><Message>CORS not enabled or no matching rule "
                         b"found for this request.</Message></Error>", "application/xml")

    def do_GET(self):
        app = self.app
        u = urlsplit(self.path)
        from urllib.parse import unquote
        path = unquote(u.path)
        m = re.match(rf"^/game-files/{GAME_SLUG}/level-(\d+)/([^/]+)$", path)
        if not m or not app.check_url(path, parse_qs(u.query)):
            return _send(self, 403, b"<Error><Code>AuthenticationFailed</Code></Error>", "application/xml")
        n, name = int(m.group(1)), m.group(2)
        with app.lock:
            app.sync()
            variant = app.variant()
        g = lv.game(variant)
        if not 1 <= n <= g.count:
            return _send(self, 404, b"<Error><Code>BlobNotFound</Code></Error>", "application/xml")
        if name == f"level-{n}.zip":
            return _send(self, 200, pdfs.build_zip(app.seed, n, variant), "application/zip",
                         {"Content-Disposition": f'attachment; filename="level-{n}.zip"'})
        for fid in g.input_files(n):
            if name == lv.in_name(n, fid):
                return _send(self, 200, g.level(app.seed, n).inputs[fid].encode(), "text/plain; charset=utf-8")
        return _send(self, 404, b"<Error><Code>BlobNotFound</Code></Error>", "application/xml")


def parse_solution(ctype: str, body: bytes) -> bytes | None:
    if not ctype.lower().startswith("multipart/form-data"):
        return None
    msg = BytesParser(policy=policy.HTTP).parsebytes(b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
    if not msg.is_multipart():
        return None
    for part in msg.iter_parts():
        if part.get_param("name", header="content-disposition") == "solution":
            return part.get_payload(decode=True) or b""
    return None


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_servers(app: MockApp) -> list[ThreadingHTTPServer]:
    handlers = [PortalHandler, GameHandler, FilesHandler]
    return [_Server(("127.0.0.1", port), type(h.__name__, (h,), {"app": app}))
            for h, port in zip(handlers, app.ports)]


def serve(seed: int | None = None, portal_port: int = 8700, game_port: int = 8701, files_port: int = 8702,
          files_mode: str = "url", cooldown: float = DEFAULT_COOLDOWN, slug: str | None = None,
          ready: threading.Event | None = None, stop: threading.Event | None = None,
          session_idle: float = 0, auto_login: bool = False, start_in: float | None = None,
          duration_min: float | None = None, variant: str | None = None, mode: str | None = None,
          action_cooldown: float = lv.HUNT_COOLDOWN_MS / 1000) -> None:
    """Run all three servers until SIGTERM/SIGINT (or `stop` is set)."""
    if slug is None:
        from harness.config import cfg
        slug = cfg()["contest"]["slug"]
    app = MockApp(seed, portal_port, game_port, files_port, files_mode, cooldown, slug, session_idle=session_idle,
                  auto_login=auto_login, action_cooldown=action_cooldown)
    if start_in is not None or duration_min is not None or variant is not None or mode is not None:
        with app.lock:
            if variant is not None:
                app.state["variant"] = variant
            if mode is not None:
                app.state["mode"] = mode
            if start_in is not None:
                app.state["contest_start_ms"] = now_ms() + int(start_in * 1000)
            if duration_min is not None:
                app.state["duration_min"] = duration_min
            app.save()
    servers = make_servers(app)
    for s in servers:
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()

    def prewarm():  # build every level's files once so the first download is instant
        variant = app.variant()
        for n in range(1, lv.game(variant).count + 1):
            try:
                pdfs.build_zip(app.seed, n, variant)
            except Exception as exc:  # noqa: BLE001
                print(f"prewarm level {n} failed: {exc}", file=sys.stderr)
    threading.Thread(target=prewarm, daemon=True).start()
    stop = stop or threading.Event()
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
    print(f"mock portal {app.portal_origin}/contests/{slug}/game  game {app.game_origin}/  files {app.files_origin}  "
          f"seed {app.seed}  files-mode {files_mode}  cooldown {cooldown:g}s  session-idle {session_idle:g}s  "
          f"auto-login {'on' if auto_login else 'off'}  variant {app.variant()}  mode {app.state['mode']}  status {app.contest_status()} "
          f"(start {app.contest_info()['startDate']})  "
          f"state {app.path}", flush=True)
    if ready:
        ready.set()
    stop.wait()
    with app.cond:
        app.stopping = True
        app.cond.notify_all()
    downs = [threading.Thread(target=s.shutdown) for s in servers]  # all three at once: SIGTERM -> exit < 0.5 s
    for t in downs:
        t.start()
    for t in downs:
        t.join(5)
    for s in servers:
        s.server_close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="mock.server")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--portal-port", type=int, default=8700)
    p.add_argument("--game-port", type=int, default=8701)
    p.add_argument("--files-port", type=int, default=8702)
    p.add_argument("--files-mode", choices=["url", "zip"], default="url")
    p.add_argument("--cooldown", type=float, default=DEFAULT_COOLDOWN)
    p.add_argument("--slug", default=None)
    p.add_argument("--session-idle", type=float, default=0)
    p.add_argument("--auto-login", action="store_true")
    p.add_argument("--start-in", type=float, default=None, help="seconds until the contest starts")
    p.add_argument("--duration", type=float, default=None, help="contest length, minutes")
    p.add_argument("--variant", choices=["v1", "v2", "v3"], default=None)
    p.add_argument("--action-cooldown", type=float, default=lv.HUNT_COOLDOWN_MS / 1000,
                   help="interactive level (v3): seconds between game actions")
    p.add_argument("--mode", choices=["challenge", "exploration"], default=None)
    a = p.parse_args(argv)
    serve(a.seed, a.portal_port, a.game_port, a.files_port, a.files_mode, a.cooldown, a.slug,
          session_idle=a.session_idle, auto_login=a.auto_login, start_in=a.start_in, duration_min=a.duration,
          variant=a.variant, mode=a.mode, action_cooldown=a.action_cooldown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
