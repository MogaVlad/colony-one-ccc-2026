"""Shared helpers for the bridge: config, paths, secrets, level attribution, events, verdicts.

Everything here is synchronous and safe to call from both the daemon (recorder.py) and the
one-shot `./ccc web ...` commands. Cross-process coordination goes through small JSON files in
run/ guarded by fcntl locks, and through the event log (harness/events.py).
"""
from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from .. import events
from ..config import CAPTURE, DOWNLOADS, LEVELS, ROOT, RUN, SECRETS, cfg, expand, level_dir

log = logging.getLogger("bridge")


class BridgeError(Exception):
    """An expected failure with a message for the user (no traceback)."""

# ---------------------------------------------------------------------------------------------
# Config (contest.toml [bridge]/[browser]) with code defaults and env overrides for tests.

# localhost:8701 / 127.0.0.1:8702 = the mock's game and files host (./ccc mock serve)
DEFAULT_GAME_HOSTS = ["*.codingcontest.org", "localhost:8701", "127.0.0.1:8702"]
# Hosts that match the game patterns but are the portal itself (never the game frame).
DEFAULT_NOT_GAME_HOSTS = ["codingcontest.org", "www.codingcontest.org", "register.codingcontest.org"]
GAME_FRAME_TITLE = "Game Visualizer"

BROWSER_JSON = RUN / "browser.json"
BRIDGE_JSON = RUN / "bridge.json"       # heartbeat
BRIDGE_PID = RUN / "bridge.pid"
BRIDGE_LOG = RUN / "bridge.log"
BRIDGE_STATE = RUN / "bridge-state.json"  # detected level + per-level verdict state
COOLDOWNS = RUN / "bridge-cooldowns.json"
INFLIGHT = RUN / "bridge-own-submits.json"  # submits made by `web submit` (daemon skips re-emitting)
LOCK = RUN / "bridge.lock"
LOGIN_JSON = RUN / "login.json"  # {username, password} for auto re-login; 0600, never printed


def bcfg() -> dict:
    return cfg().get("bridge", {}) or {}


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def auto_download() -> bool:
    return _env_bool("CCC_BRIDGE_AUTO_DOWNLOAD", bool(bcfg().get("auto_download", True)))


def auto_intake() -> bool:
    return _env_bool("CCC_BRIDGE_AUTO_INTAKE", bool(bcfg().get("auto_intake", True)))


def dom_poll_s() -> float:
    return float(bcfg().get("dom_poll_s", 3))


def max_body_bytes() -> int:
    return int(bcfg().get("max_body_bytes", 300_000_000))


def game_host_patterns() -> list[str]:
    pats = list(bcfg().get("game_hosts", DEFAULT_GAME_HOSTS))
    extra = os.environ.get("CCC_BRIDGE_GAME_HOSTS", "")
    pats += [p.strip() for p in extra.split(",") if p.strip()]
    return pats


def not_game_hosts() -> list[str]:
    return list(bcfg().get("not_game_hosts", DEFAULT_NOT_GAME_HOSTS))


DEFAULT_PORTAL_HOSTS = ["codingcontest.org", "*.codingcontest.org", "127.0.0.1:8700"]


def is_portal_url(url: str) -> bool:
    pats = list(bcfg().get("portal_hosts", DEFAULT_PORTAL_HOSTS))
    pats += [p.strip() for p in os.environ.get("CCC_BRIDGE_PORTAL_HOSTS", "").split(",") if p.strip()]
    try:
        u = urlparse(url)
    except ValueError:
        return False
    return u.scheme in ("http", "https") and any(
        _host_match(u.netloc.lower(), (u.hostname or "").lower(), p) for p in pats)


def cdp_port(override: int | None = None) -> int:
    """--port > env CCC_CDP_PORT > contest.toml [browser].cdp_port."""
    if override:
        return int(override)
    env = os.environ.get("CCC_CDP_PORT")
    if env:
        return int(env)
    return int(cfg().get("browser", {}).get("cdp_port", 9222))


def profile_dir(override: str | None = None) -> Path:
    p = override or os.environ.get("CCC_BROWSER_PROFILE") or cfg().get("browser", {}).get(
        "profile_dir", "~/.ccc-browser")
    return expand(p).resolve()


# ---------------------------------------------------------------------------------------------
# Small IO helpers


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def stamp() -> str:
    """Filesystem-friendly local timestamp with ms, sortable."""
    t = time.time()
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + f"-{int(t * 1000) % 1000:03d}"


def read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(p: Path, data, mode: int | None = None) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode or 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, p)


def append_jsonl(p: Path, obj: dict) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
        fcntl.flock(f, fcntl.LOCK_UN)


@contextmanager
def locked(path: Path = LOCK):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:  # zombies count as dead
        st = Path(f"/proc/{int(pid)}/stat").read_text().split(")")[-1].split()
        return st[0] != "Z"
    except OSError:
        return True


def sanitize(name: str, maxlen: int = 80) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "x"
    return name[-maxlen:]


def rel(p: Path) -> str:
    """Path relative to the repo root when possible (for events), else absolute."""
    p = Path(p).resolve()
    for base in (ROOT, LEVELS.parent):
        try:
            return str(p.relative_to(base.resolve()))
        except ValueError:
            pass
    return str(p)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------------------------
# Hosts / frames


def _host_match(netloc: str, hostname: str, pat: str) -> bool:
    pat = pat.lower()
    target = netloc if ":" in pat else hostname
    return fnmatch.fnmatch(target, pat)


def is_game_url(url: str, extra_origins: set[str] | None = None) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https"):
        return False
    netloc, hostname = u.netloc.lower(), (u.hostname or "").lower()
    if extra_origins and f"{u.scheme}://{netloc}" in extra_origins:
        return True
    if any(_host_match(netloc, hostname, p) for p in not_game_hosts()):
        return False
    return any(_host_match(netloc, hostname, p) for p in game_host_patterns())


def origin_of(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}"


# ---------------------------------------------------------------------------------------------
# Secrets (auth headers). Only this module touches run/secrets.json.


def load_secrets() -> dict:
    return read_json(SECRETS, {}) or {}


def save_secrets(**kw) -> bool:
    """Merge values into run/secrets.json (chmod 600). Returns True when something changed.
    A changed contest slug (X-CCC-SLUG) marks a new contest epoch."""
    with locked():
        cur = load_secrets()
        new = {**cur, **{k: v for k, v in kw.items() if v is not None}}
        if new == cur:
            return False
        new["seen_at"] = now_iso()
        write_json(SECRETS, new, mode=0o600)
    if kw.get("slug"):
        note_contest(slug=kw["slug"], reason="contest slug changed")
    return True


def auth_headers(secrets: dict | None = None) -> dict:
    s = secrets if secrets is not None else load_secrets()
    h = {}
    tok = s.get("authorization") or s.get("postmessage_token")
    if tok:
        h["Authorization"] = tok
    slug = s.get("slug") or s.get("postmessage_slug")
    if slug:
        h["X-CCC-SLUG"] = slug
    return h


SECRET_HEADER_RE = re.compile(r"^(authorization|proxy-authorization|cookie|set-cookie|x-xsrf-token|x-csrf-token|"
                              r"x-auth-token|x-api-key)$", re.I)
SECRET_KEY_RE = re.compile(r"token|authorization|password|passwd|secret|cookie|jwt|session|credential", re.I)


PASSWORD_KEY_RE = re.compile(r"pass(word|wd)?$|^pw$|^pwd$|signinPassword", re.I)
AUTH_URL_RE = re.compile(r"/(auth|login|signin|logout|register|password)\b", re.I)


def redact_headers(h: dict | None) -> dict:
    return {k: ("<redacted>" if SECRET_HEADER_RE.match(k) else v) for k, v in (h or {}).items()}


def redact_obj(o, depth: int = 0):
    """Redact credential-looking string values under secret-looking keys (JSON bodies, messages)."""
    if depth > 12:
        return o
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if isinstance(v, str) and v and PASSWORD_KEY_RE.search(str(k)):
                out[k] = "<redacted>"
            elif isinstance(v, str) and SECRET_KEY_RE.search(str(k)) and len(v) >= 12 and " " not in v:
                out[k] = "<redacted>"
            else:
                out[k] = redact_obj(v, depth + 1)
        return out
    if isinstance(o, list):
        return [redact_obj(v, depth + 1) for v in o]
    return o


def _with_login(s: dict) -> dict:
    pw = (read_json(LOGIN_JSON, {}) or {}).get("password")
    return {**s, "login_password": pw} if pw else s


# token shapes redacted even when the value is not a known secret: Bearer tokens, JWTs, SAS query values
_TOKEN_PATTERNS = [
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 <redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "<redacted-jwt>"),
    (re.compile(r"(?i)([?&](?:sig|se|st|sp|sv|sr|skoid|sktid|skt|ske|sks|skv|spr|rscd|rsct)=)[^&\s\"'<>]+"),
     r"\1<redacted>"),
]


def redact_text(text: str, secrets: dict | None = None) -> str:
    """Remove literal secret values and token-shaped strings from free text."""
    s = _with_login(secrets if secrets is not None else load_secrets())
    for k in ("authorization", "postmessage_token", "login_password"):
        v = s.get(k)
        if v and len(v) >= (6 if k == "login_password" else 8):
            text = text.replace(v, "<redacted>")
            if v.lower().startswith("bearer "):
                text = text.replace(v[7:], "<redacted>")
    for rx, rep in _TOKEN_PATTERNS:
        text = rx.sub(rep, text)
    return text


def redact_bytes_text(data: bytes, secrets: dict | None = None) -> bytes:
    """Literal secret values removed from a text body (best effort, bodies up to 20 MB)."""
    s = _with_login(secrets if secrets is not None else load_secrets())
    vals = [v for k in ("authorization", "postmessage_token", "login_password") if (v := s.get(k)) and len(v) >= 6]
    if not vals or len(data) > 20_000_000:
        return data
    for v in vals:
        for x in {v, v[7:] if v.lower().startswith("bearer ") else v}:
            data = data.replace(x.encode(), b"<redacted>")
    return data


def redact_bytes_json(data: bytes) -> bytes:
    try:
        obj = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return data
    red = redact_obj(obj)
    if red == obj:
        return data
    return json.dumps(red, ensure_ascii=False).encode()


# ---------------------------------------------------------------------------------------------
# Level attribution

NAME_LEVEL_RES = [re.compile(r"(?<![a-z])level[-_ ]?(\d{1,2})(?!\d)", re.I),
                  re.compile(r"(?<![a-z])lvl[-_ ]?(\d{1,2})(?!\d)", re.I)]
URL_LEVEL_RES = [re.compile(r"/levels?/(\d{1,2})(?:/|$|\?)", re.I),
                 re.compile(r"submit-(\d{1,2})-", re.I),
                 re.compile(r"(?<![a-z])level[-_]?(\d{1,2})(?!\d)", re.I)]
TEXT_LEVEL_RE = re.compile(r"\bLevel\s*[:#]?\s*(\d{1,2})\b", re.I)
SUBMIT_RE = re.compile(r"submit-(\d{1,2})-([^/?#]+)", re.I)
FILES_RE = re.compile(r"/levels?/(\d{1,2})/files", re.I)


def level_from_name(name: str) -> int | None:
    for r in NAME_LEVEL_RES:
        m = r.search(name)
        if m and 0 < int(m.group(1)) < 100:
            return int(m.group(1))
    return None


def level_from_url(url: str) -> int | None:
    path = urlparse(url).path
    for r in URL_LEVEL_RES:
        m = r.search(path)
        if m and 0 < int(m.group(1)) < 100:
            return int(m.group(1))
    return None


STRONG_KEYS = ("currentLevel", "highestLevel", "levelNumber")
WEAK_KEYS = ("level", "maxLevel")


def levels_from_json(obj, url: str = "") -> tuple[int | None, str | None]:
    """Level from a game API JSON body. Looks at dicts outside lists, depth <= 2.

    currentLevel/highestLevel/levelNumber win over level/maxLevel; game-info style responses
    (which may describe all levels) only count the strong keys."""
    strong, weak = [], []

    def walk(o, depth):
        if depth > 2 or not isinstance(o, dict):
            return
        for k, v in o.items():
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
                n = int(v)
                if 0 < n < 100:
                    if k in STRONG_KEYS:
                        strong.append((n, k))
                    elif k in WEAK_KEYS:
                        weak.append((n, k))
            elif isinstance(v, dict):
                walk(v, depth + 1)

    walk(obj, 0)
    if strong:
        n, k = max(strong)
        return n, f"json:{k}"
    if weak and "game-info" not in url and "gameinfo" not in url.lower():
        n, k = max(weak)
        return n, f"json:{k}"
    return None, None


def first_text_level(text: str) -> int | None:
    m = TEXT_LEVEL_RE.search(text or "")
    return int(m.group(1)) if m and 0 < int(m.group(1)) < 100 else None


# ---------------------------------------------------------------------------------------------
# Bridge state (detected level etc.), shared between daemon and CLI


def load_state() -> dict:
    return read_json(BRIDGE_STATE, {}) or {}


def update_state(fn) -> dict:
    with locked():
        st = load_state()
        fn(st)
        write_json(BRIDGE_STATE, st)
        return st


def detected_level() -> int | None:
    st = load_state()
    if st.get("level"):
        return int(st["level"])
    hb = read_json(BRIDGE_JSON, {}) or {}
    if hb.get("level"):
        return int(hb["level"])
    lv = [e.get("level") for e in events.read(after=epoch_since_seq(), types=["level.detected"]) if e.get("level")]
    if lv:
        return max(lv)
    if epoch().get("id"):
        return None  # a fresh contest epoch: old level folders say nothing about this contest
    from ..config import current_level
    return current_level()


# ---------------------------------------------------------------------------------------------
# Contest epochs: one run/ can see several contests (a practice game in the morning, then the real
# contest). Level events are deduplicated per epoch only. A new epoch starts on contest.running
# (contest arm) or when the contest slug / game id changes (a missing component is just filled in).


def epoch() -> dict:
    return load_state().get("epoch") or {}


def epoch_since_seq() -> int:
    return int(epoch().get("since_seq") or 0)


def epoch_since_time() -> float:
    return float(epoch().get("since_epoch") or 0)


def new_epoch(reason: str, slug: str | None = None, game_id: str | None = None) -> dict:
    """Start a new contest epoch now: earlier level.* events and per-level state no longer count."""
    import uuid
    with locked():
        st = load_state()
        old = st.get("epoch") or {}
        ep = {"id": uuid.uuid4().hex[:12], "slug": slug or None, "game_id": game_id or None,
              "since_seq": events.last_seq(), "since": now_iso(), "since_epoch": time.time(), "reason": reason}
        st["epoch"] = ep
        for k in ("level", "level_source", "level_at", "verdicts", "game_info_sha", "accepted", "platform_passed",
                  "toured"):
            st.pop(k, None)
        write_json(BRIDGE_STATE, st)
    log.info("new contest epoch %s (%s): slug=%s game=%s (was %s/%s)", ep["id"], reason, slug, game_id,
             old.get("slug"), old.get("game_id"))
    return ep


def contest_running_epoch(slug: str) -> bool:
    """contest.running (contest arm): a new epoch unless this is the contest we are already in and it
    has not passed a level yet (the page loaded before arm ran). A rerun of the same contest (same
    slug, e.g. a mock reset after a rehearsal round) has passed levels, so it does get a new epoch."""
    ep = epoch()
    if ep and ep.get("slug") == slug and not emitted_levels("level.passed"):
        log.info("contest.running for the current contest %s (no level passed yet): same epoch", slug)
        return False
    new_epoch("contest.running", slug=slug)
    return True


def note_contest(slug: str | None = None, game_id: str | None = None, reason: str = "") -> bool:
    """Identify the current contest; start a new epoch when a known slug or game id changes.
    Returns True when a new epoch was started."""
    ep = epoch()
    if (slug and ep.get("slug") and slug != ep["slug"]) or (game_id and ep.get("game_id") and game_id != ep["game_id"]):
        # only what is known now; the other component is filled in later without another boundary
        new_epoch(reason or "contest changed", slug, game_id)
        return True
    if not ep:
        new_epoch(reason or "first contest", slug, game_id)
        return True
    if (slug and not ep.get("slug")) or (game_id and not ep.get("game_id")):
        def fill(st):
            e = st.setdefault("epoch", {})
            if slug and not e.get("slug"):
                e["slug"] = slug
            if game_id and not e.get("game_id"):
                e["game_id"] = game_id
        update_state(fill)
    return False


def emitted_levels(type_: str) -> set[int]:
    """Levels with a `type_` event in the current contest epoch."""
    return {int(e["level"]) for e in events.read(after=epoch_since_seq(), types=[type_])
            if isinstance(e.get("level"), int)}


def emit_level_detected(n: int, source: str) -> bool:
    """Emit level.detected once per level (persisted via the event log). Returns True if emitted."""
    with locked():
        if n in emitted_levels("level.detected"):
            return False
        level_dir(n).joinpath("raw").mkdir(parents=True, exist_ok=True)
        events.emit("level.detected", level=n, source=source)
    copy_game_info_to_level(n)
    log.info("level.detected %s (%s)", n, source)
    st = update_state(lambda s: s.update(level=max(n, int(s.get("level") or 0)),
                                         level_source=source, level_at=now_iso()))
    del st
    # The previous level is implicitly passed when the next one appears.
    if n > 1 and (n - 1) in emitted_levels("level.detected"):
        emit_level_passed(n - 1, f"level {n} appeared")
    return True


def emit_level_passed(n: int, reason: str) -> bool:
    with locked():
        if n in emitted_levels("level.passed"):
            return False
        events.emit("level.passed", level=n, reason=reason)
    log.info("level.passed %s (%s)", n, reason)
    return True


def daemon_alive() -> bool:
    pid = read_json(BRIDGE_JSON, {}).get("pid") if BRIDGE_JSON.exists() else None
    try:
        pid = pid or int(BRIDGE_PID.read_text().strip())
    except (OSError, ValueError):
        pass
    if not pid_alive(pid):
        return False
    hb = read_json(BRIDGE_JSON, {}) or {}
    return time.time() - float(hb.get("updated_epoch", 0)) < 15


# ---------------------------------------------------------------------------------------------
# Level files


def _magic_ext(data: bytes) -> str | None:
    if data[:4] == b"PK\x03\x04" or data[:4] == b"PK\x05\x06":
        return ".zip"
    if data[:5] == b"%PDF-":
        return ".pdf"
    if data[:6] == b"7z\xbc\xaf\x27\x1c":
        return ".7z"
    if data[:2] == b"\x1f\x8b":
        return ".gz"
    return None


def store_level_file(n: int, name: str, data: bytes | None = None, src: Path | None = None) -> tuple[Path, bool]:
    """Copy a file into levels/lN/raw/ unless identical content is already there.

    Returns (path, is_new)."""
    if data is None:
        data = Path(src).read_bytes()
    raw = level_dir(n) / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    name = sanitize(name, 120)
    if "." not in name:
        name += _magic_ext(data) or ".bin"
    digest = sha256(data)
    with locked(RUN / "bridge-files.lock"):
        for p in raw.iterdir():
            if p.is_file() and p.stat().st_size == len(data) and file_sha256(p) == digest:
                if p.stat().st_mtime < epoch_since_time():  # from an earlier contest: new for this one
                    os.utime(p)
                    return p, True
                return p, False
        dst = raw / name
        k = 1
        while dst.exists():
            dst = raw / f"{Path(name).stem}.{k}{Path(name).suffix}"
            k += 1
        tmp = dst.with_name(dst.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
    log.info("stored level %s file %s (%d bytes)", n, dst, len(data))
    return dst, True


def has_level_archive(n: int) -> bool:
    """A ZIP/7z/PDF for level N stored in the current contest epoch."""
    raw = level_dir(n) / "raw"
    since = epoch_since_time()
    return raw.exists() and any(p.is_file() and p.suffix.lower() in (".zip", ".7z", ".pdf") and p.stat().st_mtime >= since
                                for p in raw.iterdir())


# ---------------------------------------------------------------------------------------------
# Statement-like network bodies (level descriptions, hints, rules fetched by the game) → raw/net-statement/

_STMT_WORDS = re.compile(r"\b(input|output|level|example|task|file|format|score|constraint|hint|rule|note|must|"
                         r"each|line|answer|solution|goal|statement|description|instruction)s?\b", re.I)
_STMT_KEYS = re.compile(r"(description|statement|story|markdown|content|instruction|hint|rule|task|text|body|"
                        r"explanation|help|note)", re.I)
_NOT_STMT_URL = re.compile(r"(game-info|contestant-info|current-user|game-token|submit-|/auth/|leaderboard|"
                           r"ranking|/events|\.js(\?|$)|\.css(\?|$))", re.I)


def statement_text_of(body: bytes, ctype: str) -> str | None:
    """The description-like text in a JSON / HTML / Markdown / text body, or None (heuristic: long prose that
    talks about inputs, outputs, rules, hints…)."""
    if len(body) < 120 or len(body) > 3_000_000:
        return None
    ct = (ctype or "").lower()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return None
    parts: list[str] = []
    keyed = []  # JSON strings under description/hint/rule/… keys: statement-like even when short
    if "json" in ct or text.lstrip()[:1] in ("{", "["):
        try:
            obj = json.loads(text)
        except ValueError:
            return None

        def walk(o, key=""):
            if isinstance(o, dict):
                for k, v in o.items():
                    walk(v, str(k))
            elif isinstance(o, list):
                for v in o[:200]:
                    walk(v, key)
            elif isinstance(o, str) and (len(o) >= 300 or (len(o) >= 60 and _STMT_KEYS.search(key))):
                parts.append(o)
                if len(o) < 300:
                    keyed.append(o)
        walk(obj)
    elif any(t in ct for t in ("html", "markdown", "text/plain", "text/x-markdown")) or not ct:
        if "html" in ct or text.lstrip()[:1] == "<":
            text = re.sub(r"(?is)<(script|style|noscript|svg)\b.*?</\1>", " ", text)
            text = re.sub(r"(?s)<[^>]+>", " ", text)
        parts.append(text)
    else:
        return None
    out = "\n\n".join(re.sub(r"[ \t]+", " ", x).strip() for x in parts if x.strip())
    if keyed and len(out) >= 60:
        return out
    if len(out) < 200 or len(set(m.group(1).lower() for m in _STMT_WORDS.finditer(out))) < 3:
        return None
    return out


def save_net_statement(n: int, url: str, body: bytes, ctype: str) -> Path | None:
    """Keep a statement-like body from the game/portal in levels/lN/raw/net-statement/ (once per content)."""
    if not n or _NOT_STMT_URL.search(url.split("?")[0]):
        return None
    text = statement_text_of(body, ctype)
    if text is None:
        return None
    d = level_dir(n) / "raw" / "net-statement"
    d.mkdir(parents=True, exist_ok=True)
    digest = sha256(body)[:12]
    if any(digest in p.name for p in d.iterdir()):
        return None
    ext = ".json" if "json" in ctype else ".html" if "html" in ctype else ".md" if "markdown" in ctype else ".txt"
    name = sanitize(Path(url.split("?")[0]).name or "body", 50)
    p = d / f"{stamp()}-{name}-{digest}{ext}"
    p.write_bytes(redact_bytes_text(body))
    p.with_suffix(p.suffix + ".txt").write_text(redact_text(text), encoding="utf-8")
    log.info("statement-like body from %s → %s", url.split("?")[0][:100], rel(p))
    return p


def auto_tour() -> bool:
    """Run the UI tour on level.ready (CCC_BRIDGE_AUTO_TOUR=0 / contest.toml [bridge] auto_tour = false off)."""
    v = os.environ.get("CCC_BRIDGE_AUTO_TOUR")
    if v is not None:
        return v not in ("0", "false", "no")
    return bool(bcfg().get("auto_tour", True))


def tour_max_clicks() -> int:
    return int(os.environ.get("CCC_BRIDGE_TOUR_MAX_CLICKS") or bcfg().get("tour_max_clicks", 60))


def level_passed(n: int) -> bool:
    """Level N passed in the current contest epoch."""
    return n in emitted_levels("level.passed")


def level_done(n: int) -> bool:
    """Passed AND intake already emitted level.ready in this contest: nothing left to deliver for level N.
    (A level passed before its first intake still gets that one, so levels/lN is complete for later levels.)"""
    return level_passed(n) and n in emitted_levels("level.ready")


def in_level_archive(n: int, p: Path) -> str | None:
    """Name of a level-N ZIP stored in this contest that already holds p's exact content (size + CRC-32),
    e.g. the input the game UI fetches loose while submitting. None when p is new content."""
    import zipfile
    import zlib
    if p.suffix.lower() in (".zip", ".7z", ".pdf") or not p.is_file():
        return None
    size, since, crc = p.stat().st_size, epoch_since_time(), None
    for z in sorted((level_dir(n) / "raw").glob("*.zip")):
        if z == p or z.stat().st_mtime < since:
            continue
        try:
            with zipfile.ZipFile(z) as zf:
                same_size = [i for i in zf.infolist() if i.file_size == size and not i.is_dir()]
        except (OSError, zipfile.BadZipFile):
            continue
        if same_size:
            crc = zlib.crc32(p.read_bytes()) if crc is None else crc
            if any(i.CRC == crc for i in same_size):
                return z.name
    return None


def announce_filter(n: int, paths: list[Path], force: bool = False) -> list[Path]:
    """The new level files that deserve level.files + intake: none for a level already passed and intaken in
    this contest (unless forced), and never a loose file whose content is already inside a stored level ZIP."""
    if paths and level_done(n) and not force:
        log.info("level %s already passed and delivered in this contest: no level.files / intake for %s", n, [p.name for p in paths])
        return []
    keep = []
    for p in paths:
        z = in_level_archive(n, p)
        if z:
            log.info("%s is already inside %s: no level.files / intake", rel(p), z)
        else:
            keep.append(p)
    return keep


def emit_level_files(n: int, paths: list[Path], source: str) -> None:
    if paths:
        events.emit("level.files", level=n, files=[rel(p) for p in paths], source=source)


def intake_commands(n: int) -> list[list[str]]:
    """`./ccc intake N`, then `python -m harness.intake N` (works even if another subsystem breaks ./ccc)."""
    import sys
    return [[str(ROOT / "ccc"), "intake", str(n)], [sys.executable, "-m", "harness.intake", str(n)]]


def run_intake_blocking(n: int) -> int:
    """Run intake for level N in a subprocess (CLI path). Never raises."""
    rc = 1
    for cmd in intake_commands(n):
        try:
            rc = subprocess.run(cmd, cwd=ROOT, timeout=900).returncode
        except Exception as exc:  # noqa: BLE001
            print(f"intake failed: {exc}")
            rc = 1
        if rc == 0:
            break
        print(f"intake via {' '.join(cmd[-3:])} exited {rc}" + ("; trying python -m harness.intake" if cmd[0].endswith("ccc") else ""))
    return rc


def interesting_level_file(name: str, ctype: str = "", data: bytes | None = None) -> bool:
    n = name.lower()
    if any(n.endswith(e) for e in (".zip", ".pdf", ".7z", ".tar", ".tgz", ".gz", ".txt", ".csv", ".tsv",
                                   ".json", ".in", ".out", ".html", ".xlsx", ".parquet", ".npy", ".png",
                                   ".jpg", ".jpeg")):
        return True
    ct = (ctype or "").lower()
    if any(t in ct for t in ("zip", "pdf", "x-7z", "x-tar", "gzip")):
        return True
    return bool(data and _magic_ext(data[:8]))


# ---------------------------------------------------------------------------------------------
# Verdicts


def required_file_ids(n: int) -> list[str]:
    """Scored file ids of level N: game-info inputFiles minus unscoredFiles, else level.json upload
    map, else in/ file names (examples excluded)."""
    for L in level_infos():
        if L["n"] == n and L["inputFiles"]:
            return [i for i in L["inputFiles"] if i not in L["unscoredFiles"]]
    meta = read_json(level_dir(n) / "level.json", {}) or {}
    ids = [v.get("file_id") for v in (meta.get("upload") or {}).values() if isinstance(v, dict)]
    ids = [i for i in ids if i]
    if not ids:
        for p in sorted((level_dir(n) / "in").glob("*")):
            m = re.match(rf"in_level-{n}_(.+)\.txt$", p.name)
            if m:
                ids.append(m.group(1))
    return [i for i in ids if "example" not in i.lower() and "sample" not in i.lower()]


def file_id_from_name(name: str) -> str | None:
    m = re.match(r"out_level-\d+_(.+?)\.(txt|out)$", Path(name).name)
    if m:
        return m.group(1)
    m = re.match(r"(.+?)\.(out|txt)$", Path(name).name)
    return m.group(1) if m else None


def looks_like_verdict(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    if isinstance(obj.get("evaluation"), dict):
        return True
    return any(k in obj for k in ("isCorrect", "correct", "accepted", "passed")) and \
        any(k in obj for k in ("message", "fileMessage", "cases", "score", "error", "feedback", "isCorrect"))


def _strip_tags(h: str) -> str:
    import html as _html
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", h or ""))).strip()


def parse_html_verdict(text: str) -> dict | None:
    """A verdict rendered as HTML/text instead of JSON (unknown engines): data-correct / Accepted|Rejected
    wording, data-wait|data-cooldown, <li> cases. Returns a body in the JSON verdict shape, or None."""
    if not text or len(text) > 2_000_000:
        return None
    plain = _strip_tags(text)
    wait = re.search(r"data-(?:wait|cooldown)\s*=\s*[\"']?(\d+(?:\.\d+)?)", text, re.I)
    mc = re.search(r"data-(?:correct|ok|accepted)\s*=\s*[\"']?(true|false|1|0|yes|no)\b", text, re.I)
    if mc:
        correct = mc.group(1).lower() in ("true", "1", "yes")
    elif re.search(r"\b(rejected|wrong|incorrect|not correct|failed)\b", plain, re.I):
        correct = False
    elif re.search(r"\b(accepted|correct|passed)\b", plain, re.I):
        correct = True
    else:
        correct = None
    if correct is None and not wait:
        return None
    mm = re.search(r"<(p|div|span)[^>]*class=[\"'][^\"']*(msg|message)[^\"']*[\"'][^>]*>(.*?)</\1>", text, re.I | re.S)
    msg = _strip_tags(mm.group(3)) if mm else plain[:500]
    cases = []
    for li in re.finditer(r"<li([^>]*)>(.*?)</li>", text, re.I | re.S):
        attrs, body = li.group(1), _strip_tags(li.group(2))
        st = re.search(r"data-(?:state|correct)\s*=\s*[\"']?([A-Za-z_0-9]+)", attrs)
        ok = None
        if st:
            ok = st.group(1).upper() in ("CORRECT", "OK", "TRUE", "1", "ACCEPTED", "PASS", "PASSED")
        cases.append({"isCorrect": ok if ok is not None else bool(correct), "caseState": st.group(1) if st else "",
                      "caseMessage": body[:500]})
    out = {"evaluation": {"isCorrect": correct, "fileMessage": msg[:1000], "cases": cases}, "_format": "html"}
    if wait:
        out["cooldownSec"] = float(wait.group(1))
    return out


def parse_verdict(body) -> dict:
    """Normalise a submit response body into {correct, score, message, cooldown_s, cases}."""
    if not isinstance(body, dict):
        return {"correct": None, "score": None, "message": str(body)[:500], "cooldown_s": None, "cases": []}
    ev = body.get("evaluation") if isinstance(body.get("evaluation"), dict) else {}
    correct = ev.get("isCorrect", body.get("isCorrect", body.get("correct")))
    cases = ev.get("cases") or body.get("cases") or []
    msg = ev.get("fileMessage") or body.get("message") or body.get("error") or ""
    cd = body.get("cooldownSec", body.get("cooldown"))
    # `score` in the real response is the whole score state; the event carries the optimisation
    # score (optimization levels) plus the game level; the full body is in the verdict file.
    sc = body.get("score")
    opt = ev.get("optimizationScore", ev.get("score"))
    if opt is None and isinstance(sc, (int, float)) and not isinstance(sc, bool):
        opt = sc
    # optimisation levels carry the score per case (PLATFORM.md, mock): one case → its score, several → their mean
    case_scores = [c.get("optimizationScore") for c in (cases if isinstance(cases, list) else [])
                   if isinstance(c, dict) and isinstance(c.get("optimizationScore"), (int, float))
                   and not isinstance(c.get("optimizationScore"), bool)]
    if opt is None and case_scores:
        opt = case_scores[0] if len(case_scores) == 1 else sum(case_scores) / len(case_scores)
    game_level, passed = scan_score(body)
    return {"correct": correct, "score": opt, "message": msg, "cooldown_s": cd,
            "cases": cases if isinstance(cases, list) else [], "game_level": game_level, "levels_passed": passed,
            "case_scores": case_scores}


RATE_BACKOFF = RUN / "submit-backoff.json"
SUBMIT_TIMES = RUN / "submit-times.json"
RATE_LIMIT_RE = re.compile(r"rate.?limit|too many|temporar\w* block|blocked|slow down|try again later", re.I)


def _policy_num(key: str, default: float) -> float:
    try:
        from ..orch import policy as P  # contest.toml [policy] + run/policy.json overrides
        return float(P.effective().get(key, default))
    except Exception:  # noqa: BLE001 — never let a policy read break a submit
        return float(default)


def min_resubmit_s() -> float:
    """Organizers 2026-10-23: rate limits block the account from submitting. Same file at most once per this."""
    return _policy_num("min_resubmit_s", 30)


def submit_slot_wait() -> float:
    """Seconds until one more file submit fits the global window ([policy] max_submits_per_min per 60 s; 0 = off)."""
    cap = int(_policy_num("max_submits_per_min", 20))
    now = time.time()
    ts = [float(t) for t in (read_json(SUBMIT_TIMES, []) or []) if now - float(t) < 60]
    return 0.0 if cap <= 0 or len(ts) < cap else max(0.0, 60 - (now - min(ts)) + 0.2)


def note_submit() -> None:
    with locked():
        now = time.time()
        write_json(SUBMIT_TIMES, [float(t) for t in (read_json(SUBMIT_TIMES, []) or []) if now - float(t) < 60] + [now])


def is_rate_limit(status: int, body, msg: str | None) -> bool:
    """An account-level submit block, not the normal per-file cooldown (429 + cooldownSec of a few seconds)."""
    if status == 200:
        return False
    if status == 429:
        cd = body.get("cooldownSec") if isinstance(body, dict) else None
        try:
            return cd is None or float(cd) > 60
        except (TypeError, ValueError):
            return True
    return bool(RATE_LIMIT_RE.search(str(msg or "")))


def rate_limited_left() -> float:
    return max(0.0, float((read_json(RATE_BACKOFF, {}) or {}).get("until") or 0) - time.time())


def note_rate_limit(n: int, file_id: str, status: int, message: str) -> None:
    """Back off every submit (60 s, doubling to 10 min) and tell the team: a blocked account cannot submit at all."""
    with locked():
        d = read_json(RATE_BACKOFF, {}) or {}
        strikes = int(d.get("strikes") or 0) + 1
        wait = min(600, 60 * 2 ** (strikes - 1))
        write_json(RATE_BACKOFF, {"until": time.time() + wait, "strikes": strikes, "at": now_iso(), "status": status,
                                  "message": str(message)[:300], "level": n, "file_id": file_id})
    events.emit("submit.rate_limited", level=n, file_id=file_id, status=status, message=str(message)[:300],
                backoff_s=wait, strikes=strikes)
    log.warning("submit.rate_limited L%s %s: HTTP %s %s → all submits wait %s s", n, file_id, status, message, wait)


def set_cooldown(n: int, file_id: str, seconds) -> None:
    try:
        sec = max(float(seconds or 0), min_resubmit_s())
    except (TypeError, ValueError):
        sec = min_resubmit_s()
    if sec <= 0:
        return
    with locked():
        cd = read_json(COOLDOWNS, {}) or {}
        cd[f"{n}-{file_id}"] = time.time() + sec
        cd["_last"] = time.time() + sec
        write_json(COOLDOWNS, cd)


def cooldown_left(n: int, file_id: str) -> float:
    cd = read_json(COOLDOWNS, {}) or {}
    return max(0.0, float(cd.get(f"{n}-{file_id}", 0)) - time.time())


def record_verdict(n: int, file_id: str, body, *, file: str | None = None, status: int = 200,
                   source: str = "cli", sha: str | None = None) -> dict:
    """Save the verdict JSON, emit submit.result, update pass state (and level.passed)."""
    v = parse_verdict(body)
    vdir = level_dir(n) / "raw" / "verdicts"
    vdir.mkdir(parents=True, exist_ok=True)
    vpath = vdir / f"{stamp()}-{sanitize(file_id)}.json"
    write_json(vpath, {"level": n, "file_id": file_id, "file": file, "status": status, "source": source,
                       "at": now_iso(), "response": redact_obj(body)})
    cases = v["cases"]
    failing = [c for c in cases if isinstance(c, dict) and not c.get("isCorrect", False)]
    payload = dict(level=n, file=file or file_id, file_id=file_id, correct=v["correct"], score=v["score"],
                   message=v["message"], cooldown_s=v["cooldown_s"], cases=failing[:30],
                   n_cases=len(cases), n_failed=len(failing), game_level=v["game_level"],
                   **({"case_scores": v["case_scores"][:200]} if v["case_scores"] else {}),
                   level_passed=n in v["levels_passed"], verdict_path=rel(vpath), source=source)
    events.emit("submit.result", **payload)
    set_cooldown(n, file_id, v["cooldown_s"])
    if RATE_BACKOFF.exists() and rate_limited_left() <= 0:  # a verdict after the back-off: strikes start over
        RATE_BACKOFF.unlink(missing_ok=True)

    def upd(st):
        lv = st.setdefault("verdicts", {}).setdefault(str(n), {})
        prev = lv.get(file_id)
        lv[file_id] = bool(v["correct"]) or bool(prev)
        if v["correct"] and sha:  # this exact content is accepted: never upload it again (already_accepted)
            st.setdefault("accepted", {}).setdefault(str(n), {})[file_id] = sha
    st = update_state(upd)
    ok = st.get("verdicts", {}).get(str(n), {})
    req = required_file_ids(n)
    if req and all(ok.get(i) for i in req):
        emit_level_passed(n, "all files correct")
    cur = apply_score(body, f"verdict {n}-{file_id}")
    if cur and cur > n:
        emit_level_detected(cur, "verdict score.gameScore.level")
    return payload


def format_verdict(p: dict) -> str:
    c = p.get("correct")
    tag = "CORRECT" if c else ("WRONG" if c is False else "UNKNOWN")
    sc = f"  score={p['score']}" if p.get("score") is not None else ""
    lp = "  LEVEL PASSED" if p.get("level_passed") else ""
    lines = [f"L{p['level']} {p.get('file_id')}: {tag}{sc}  cooldown={p.get('cooldown_s')}s"
             f"  cases={p.get('n_cases', 0)} failed={p.get('n_failed', 0)}{lp}"]
    if p.get("message"):
        lines.append(f"  message: {str(p['message'])[:400]}")
    for c in (p.get("cases") or [])[:5]:
        rng = f"lines {c.get('startLineNumber')}-{c.get('endLineNumberExcl')}" if "startLineNumber" in c else ""
        lines.append(f"  - {c.get('caseState', '')} {rng}: {str(c.get('caseMessage', ''))[:300]}")
    if p.get("verdict_path"):
        lines.append(f"  saved: {p['verdict_path']}")
    return "\n".join(lines)


def mark_own_submit(n: int, file_id: str, start: bool) -> None:
    with locked():
        lst = read_json(INFLIGHT, []) or []
        t = time.time()
        if start:
            lst.append({"level": n, "file_id": file_id, "start": t, "end": None, "pid": os.getpid()})
        else:
            for e in reversed(lst):
                if e["level"] == n and e["file_id"] == file_id and e["end"] is None:
                    e["end"] = t
                    break
        write_json(INFLIGHT, lst[-50:])


def is_own_submit(n: int, file_id: str, at: float) -> bool:
    for e in read_json(INFLIGHT, []) or []:
        if e.get("level") != n or e.get("file_id") != file_id:
            continue
        if e["start"] - 1 <= at and (e["end"] is None and at - e["start"] < 900 or
                                    e["end"] is not None and at <= e["end"] + 1):
            return True
    return False


def any_own_submit(n: int, at: float) -> bool:
    return any(is_own_submit(n, e.get("file_id"), at) for e in (read_json(INFLIGHT, []) or []) if e.get("level") == n)


def ensure_capture_dirs() -> None:
    for d in ("bodies", "assets", "dom", "snaps", "fetch"):
        (CAPTURE / d).mkdir(parents=True, exist_ok=True)
    DOWNLOADS.mkdir(parents=True, exist_ok=True)


def setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# ---------------------------------------------------------------------------------------------
# game-info (docs/PLATFORM.md): per-level flags for the whole game

GAME_INFO = CAPTURE / "game-info.json"


def load_game_info() -> dict:
    return read_json(GAME_INFO, {}) or {}


def level_infos(gi: dict | None = None) -> list[dict]:
    gi = gi if gi is not None else load_game_info()
    lv = ((gi.get("levelsInfo") or {}).get("levels")) or []
    out = []
    for i, L in enumerate(lv, 1):
        if isinstance(L, dict):
            out.append({"n": i, "optimization": L.get("optimization"), "sandbox": L.get("sandbox"),
                        "scoreDirection": L.get("scoreDirection"), "inputFiles": L.get("inputFiles") or [],
                        "unscoredFiles": L.get("unscoredFiles") or []})
    return out


def leaderboard_s() -> float:
    """[bridge] leaderboard_s: seconds between leaderboard reads on scored levels (0 = off)."""
    return float(os.environ.get("CCC_BRIDGE_LEADERBOARD_S") or bcfg().get("leaderboard_s", 120))


def leaderboard_summary(rows: list, info: dict | None, direction: str | None) -> dict:
    """/api/game-engine/leaderboard rows (+ our contestant-info) → the numbers the team needs on a scored level.
    Team names are left out on purpose: third-party text must never reach the agents' event stream."""
    rows = [r for r in rows if isinstance(r, dict)]

    def num(r: dict | None) -> float | None:
        try:
            return float(str((r or {}).get("displayScore")).replace(",", ""))
        except (TypeError, ValueError):
            return None

    gs = ((info or {}).get("score") or {}).get("gameScore") or {}
    you = next((r for r in rows if r.get("isYou")), None)
    ours = num(gs) if gs.get("displayScore") is not None else num(you)
    our_level = gs.get("level") if gs.get("level") is not None else (you or {}).get("level")
    lower = str(direction or "LOWER_IS_BETTER").upper().startswith("LOWER")

    def gap(best: float | None, best_level) -> float | None:  # % we would have to gain to reach `best`
        if ours is None or best is None or not best or best_level != our_level:
            return None
        return round(((ours - best) if lower else (best - ours)) / abs(best) * 100, 1)

    top = rows[0] if rows else None
    tenth = rows[9] if len(rows) >= 10 else None
    return {"rows": len(rows), "our_level": our_level, "our_score": ours, "our_rank": (you or {}).get("rank"),
            "top": [{"rank": r.get("rank"), "level": r.get("level"), "score": num(r)} for r in rows[:3]],
            "top10": {"level": tenth.get("level"), "score": num(tenth)} if tenth else None,
            "last": {"rank": rows[-1].get("rank"), "level": rows[-1].get("level"), "score": num(rows[-1])} if rows else None,
            "gap_top_pct": gap(num(top), (top or {}).get("level")), "gap_top10_pct": gap(num(tenth), (tenth or {}).get("level")),
            "direction": "lower" if lower else "higher"}


def level_count() -> int | None:
    gi = load_game_info()
    c = (gi.get("levelsInfo") or {}).get("count")
    return int(c) if isinstance(c, int) else (len(level_infos(gi)) or None)


def is_game_info(obj) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("levelsInfo"), dict)


def copy_game_info_to_level(n: int) -> None:
    if GAME_INFO.exists():
        raw = level_dir(n) / "raw"
        raw.mkdir(parents=True, exist_ok=True)
        dst = raw / "game-info.json"
        data = GAME_INFO.read_bytes()
        if not dst.exists() or dst.read_bytes() != data:
            dst.write_bytes(data)


def handle_game_info(obj: dict, source: str = "", slug: str | None = None) -> bool:
    """Save game-info (run/capture + every levels/lN/raw/) and emit game.info when it changed.
    `slug` = the X-CCC-SLUG this game-info was fetched with (else the saved one)."""
    if not is_game_info(obj):
        return False
    note_contest(slug=slug or load_secrets().get("slug"), game_id=str(obj.get("id") or "") or None, reason="game.info")
    obj = redact_obj(obj)
    digest = sha256(json.dumps(obj, sort_keys=True).encode())
    with locked():
        st = load_state()
        changed = st.get("game_info_sha") != digest
        CAPTURE.mkdir(parents=True, exist_ok=True)
        write_json(GAME_INFO, obj)
        if changed:
            st["game_info_sha"] = digest
            write_json(BRIDGE_STATE, st)
    for d in sorted(LEVELS.glob("l*")):
        if d.name[1:].isdigit():
            copy_game_info_to_level(int(d.name[1:]))
    if changed:
        events.emit("game.info", game=obj.get("name") or obj.get("id"), id=obj.get("id"),
                    count=(obj.get("levelsInfo") or {}).get("count"), levels=level_infos(obj),
                    path=rel(GAME_INFO), source=source)
        log.info("game.info emitted (%s)", obj.get("name"))
    return changed


def scan_score(obj) -> tuple[int | None, list[int]]:
    """From a contestant-info or verdict body: (current level, levels with passedAt)."""
    if not isinstance(obj, dict):
        return None, []
    score = obj.get("score") if isinstance(obj.get("score"), dict) else obj
    cur = None
    gs = score.get("gameScore") if isinstance(score, dict) else None
    if isinstance(gs, dict) and isinstance(gs.get("level"), int) and not isinstance(gs.get("level"), bool):
        cur = gs["level"]
    passed = []
    stt = score.get("state") if isinstance(score, dict) else None
    if isinstance(stt, dict):
        for k, v in stt.items():
            m = re.fullmatch(r"level(\d+)", str(k))
            if m and isinstance(v, dict) and v.get("passedAt"):
                passed.append(int(m.group(1)))
    return cur, sorted(passed)


def platform_passed_files(obj) -> dict[int, list[str]]:
    """{level: [file ids]} with a non-null score.state.levelN.passedFiles entry (accepted by the platform)."""
    score = obj.get("score") if isinstance(obj, dict) and isinstance(obj.get("score"), dict) else obj
    stt = score.get("state") if isinstance(score, dict) else None
    out: dict[int, list[str]] = {}
    for k, v in (stt.items() if isinstance(stt, dict) else []):
        m = re.fullmatch(r"level(\d+)", str(k))
        pf = v.get("passedFiles") if m and isinstance(v, dict) else None
        if isinstance(pf, dict):
            ids = sorted(str(f) for f, val in pf.items() if val)
            if ids:
                out[int(m.group(1))] = ids
    return out


def last_sent_sha(n: int, file_id: str) -> str | None:
    """sha256 of the last upload of level N / file_id in this contest (submit.sent)."""
    sha = None
    for e in events.read(after=epoch_since_seq(), types=["submit.sent"]):
        if e.get("level") == n and e.get("file_id") == file_id:
            sha = e.get("sha256") or sha
    return sha


def already_accepted(n: int, file_id: str, path: Path) -> str | None:
    """Why uploading `path` for level N / file_id again is pointless, or None: identical bytes were judged
    correct (submit.result), or the platform lists the file as passed and our last upload was these bytes
    (verdict lost in a network outage). Different content is always submitted (it may score better)."""
    try:
        sha = file_sha256(path)
    except OSError:
        return None
    st = load_state()
    if (st.get("accepted") or {}).get(str(n), {}).get(file_id) == sha:
        return "accepted as correct"
    if file_id in ((st.get("platform_passed") or {}).get(str(n)) or []) and last_sent_sha(n, file_id) == sha:
        return "passed on the platform (verdict missed, e.g. during a network outage)"
    return None


def contest_start_epoch() -> float | None:
    """The platform's contest start (saved by contest arm into the epoch), else contest.toml start_utc when the
    epoch is that contest."""
    ep = epoch()
    if ep.get("contest_start"):
        return float(ep["contest_start"])
    c = cfg().get("contest", {})
    if c.get("start_utc") and ep.get("slug") and ep.get("slug") == c.get("slug"):
        return datetime.fromisoformat(str(c["start_utc"]).replace("Z", "+00:00")).timestamp()
    return None


def measure_penalty(obj) -> dict | None:
    """The wrong-upload penalty from the platform's own numbers: gameScore.timeMs vs (last passedAt - contest start),
    with the wrong uploads (score.state.levelN.submissions, the whole team's) made before that pass. Emits
    contest.penalty once per new (last pass, wrong count); a mock without penalties gives extra_ms ≈ 0."""
    score = obj.get("score") if isinstance(obj, dict) and isinstance(obj.get("score"), dict) else obj
    gs = score.get("gameScore") if isinstance(score, dict) else None
    stt = score.get("state") if isinstance(score, dict) else None
    t = gs.get("timeMs") if isinstance(gs, dict) else None
    if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0 or not isinstance(stt, dict):
        return None
    passes, subs = [], []
    for k, v in stt.items():
        if re.fullmatch(r"level(\d+)", str(k)) and isinstance(v, dict):
            if isinstance(v.get("passedAt"), (int, float)):
                passes.append(v["passedAt"])
            subs += [x for x in (v.get("submissions") or []) if isinstance(x, dict)]
    start = contest_start_epoch()
    if not passes or start is None:
        return None
    last = max(passes)
    elapsed = last - start * 1000
    wrong = sum(1 for x in subs if isinstance(x.get("submittedAt"), (int, float)) and x["submittedAt"] <= last
                and isinstance(x.get("result"), dict) and x["result"].get("correct") is False)
    extra = t - elapsed
    key = f"{last}:{wrong}"
    if epoch().get("penalty_key") == key:
        return None
    update_state(lambda st: st.setdefault("epoch", {}).update(penalty_key=key))
    out = {"time_ms": int(t), "elapsed_ms": int(elapsed), "extra_ms": int(extra), "wrong": wrong,
           "per_wrong_s": round(extra / 1000 / wrong, 1) if wrong else None, "levels_passed": len(passes)}
    events.emit("contest.penalty", **out,
                note="extra_ms = gameScore.timeMs - (last passedAt - contest start); per_wrong_s ≈ the penalty per "
                     "wrong upload (≈0 → wrong uploads are free)" if wrong else "no wrong upload yet: extra_ms is the "
                     "baseline (clock/rounding)")
    log.info("contest.penalty %s", out)
    return out


def apply_score(obj, source: str) -> int | None:
    """Emit level.passed / level.detected from a score object. Returns the current level (capped)."""
    pf = platform_passed_files(obj)
    if pf:
        def upd(st):
            pp = st.setdefault("platform_passed", {})
            for lvl, ids in pf.items():
                pp[str(lvl)] = sorted(set(pp.get(str(lvl)) or []) | set(ids))
        update_state(upd)
    cur, passed = scan_score(obj)
    for n in passed:
        emit_level_passed(n, f"passedAt ({source})")
    try:
        measure_penalty(obj)
    except Exception:  # noqa: BLE001  (information only, never in the way of a verdict)
        log.exception("measure_penalty")
    cnt = level_count()
    if cur is not None and cnt and cur > cnt:
        cur = cnt  # all levels done: gameScore.level may point past the last level
    return cur


# ---------------------------------------------------------------------------------------------
# Browser action lock (docs/ADAPTIVE.md). Recording never takes it; actions (clicks, uploads,
# navigation, submits) do. A pilot holds the browser across several commands with
# `./ccc bridge hold` (run/actions.hold); while held, bridge actions wait (CLI) or skip (daemon).

ACTIONS_LOCK = RUN / "actions.lock"
ACTIONS_HOLD = RUN / "actions.hold"


class ActionsHeld(Exception):
    pass


def hold_info() -> dict | None:
    h = read_json(ACTIONS_HOLD, None)
    if not h:
        return None
    if float(h.get("until", 0)) < time.time():
        return None
    return h


def set_hold(by: str, minutes: float) -> dict:
    h = {"by": by, "since": now_iso(), "until": time.time() + minutes * 60, "pid": os.getpid()}
    write_json(ACTIONS_HOLD, h)
    return h


def release_hold() -> bool:
    try:
        ACTIONS_HOLD.unlink()
        return True
    except OSError:
        return False


import contextvars  # noqa: E402

_HOLDING = contextvars.ContextVar("ccc_actions_lock_held", default=False)


@contextmanager
def action_lock(what: str, wait_s: float = 120, owner: str = "bridge", ignore_hold: bool = False):
    """Serialize browser actions across processes (flock on run/actions.lock), honouring a pilot hold.
    Re-entrant within one task/thread (nested capability calls)."""
    if _HOLDING.get():
        yield
        return
    tok = _HOLDING.set(True)
    try:
        with _action_lock(what, wait_s, owner, ignore_hold):
            yield
    finally:
        _HOLDING.reset(tok)


@contextmanager
def _action_lock(what: str, wait_s: float, owner: str, ignore_hold: bool):
    ACTIONS_LOCK.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + wait_s
    while not ignore_hold and (h := hold_info()) and h.get("by") != owner:
        if time.time() > deadline:
            raise ActionsHeld(f"browser actions held by {h.get('by')} until "
                              f"{time.strftime('%H:%M:%S', time.localtime(h['until']))} ({what} not done)")
        time.sleep(1)
    f = open(ACTIONS_LOCK, "a+")
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise ActionsHeld(f"actions lock busy ({what} not done)")
                time.sleep(0.2)
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"what": what, "owner": owner, "pid": os.getpid(), "since": now_iso()}))
        f.flush()
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()


def emit_capability_fail(capability: str, level: int | None, detail: str, tried: list) -> None:
    events.emit("capability.fail", capability=capability, level=level, detail=detail[:500], tried=tried)
    log.warning("capability.fail %s (level %s): %s", capability, level, detail[:200])


from contextlib import asynccontextmanager  # noqa: E402


@asynccontextmanager
async def aaction_lock(what: str, wait_s: float = 120, owner: str = "bridge", ignore_hold: bool = False):
    """Async twin of action_lock: never blocks the event loop (the daemon keeps recording)."""
    if _HOLDING.get():
        yield
        return
    tok = _HOLDING.set(True)
    try:
        async with _aaction_lock(what, wait_s, owner, ignore_hold):
            yield
    finally:
        _HOLDING.reset(tok)


@asynccontextmanager
async def _aaction_lock(what: str, wait_s: float, owner: str, ignore_hold: bool):
    import asyncio
    ACTIONS_LOCK.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + wait_s
    while not ignore_hold and (h := hold_info()) and h.get("by") != owner:
        if time.time() > deadline:
            raise ActionsHeld(f"browser actions held by {h.get('by')} until "
                              f"{time.strftime('%H:%M:%S', time.localtime(h['until']))} ({what} not done)")
        await asyncio.sleep(1)
    f = open(ACTIONS_LOCK, "a+")
    try:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() > deadline:
                    raise ActionsHeld(f"actions lock busy ({what} not done)")
                await asyncio.sleep(0.2)
        f.seek(0)
        f.truncate()
        f.write(json.dumps({"what": what, "owner": owner, "pid": os.getpid(), "since": now_iso()}))
        f.flush()
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()
