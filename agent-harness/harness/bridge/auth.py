"""Portal login session: keepalive, loss detection, (auto) re-login. See docs/PLATFORM.md "Auth and session".

- keepalive: `fetch('/api/auth/current-user', {credentials:'include'})` inside the portal page (also
  refreshes the server-side idle timer)
- lost: current-user != 200, a 401/403 from portal or game API (confirmed with current-user), or the
  portal on /login → `auth.lost` once per incident + herdr notification
- login: through the real UI on /login (fields signinUsername / signinPassword), fallback in-page
  `POST /api/auth/login` with X-XSRF-TOKEN; verify current-user; reload the game page so the portal
  issues a fresh game token; `auth.restored`
Credentials: `./ccc browser save-login` (getpass) → run/secrets.json (0600). Never printed or logged.
"""
from __future__ import annotations

import asyncio
import getpass
import os
import re
import subprocess
from urllib.parse import urlparse

from playwright.async_api import Browser, Page

from . import common as C
from .conn import all_pages, pick
from ..config import cfg

CURRENT_USER = "/api/auth/current-user"
LOGIN_API = "/api/auth/login"


def keepalive_s() -> float:
    return float(os.environ.get("CCC_BRIDGE_KEEPALIVE_S") or C.bcfg().get("keepalive_s", 240))


def relogin_interval_s() -> float:
    """Minimum gap between automatic re-login attempts (spec: 2 min)."""
    return float(os.environ.get("CCC_BRIDGE_RELOGIN_S") or C.bcfg().get("relogin_s", 120))


def portal_base(page: Page | None = None) -> str:
    if page is not None and C.is_portal_url(page.url):
        return C.origin_of(page.url)
    st = C.load_state()
    if st.get("portal_base"):
        return st["portal_base"]
    return cfg()["contest"].get("portal", "https://codingcontest.org").rstrip("/")


def saved_credentials() -> tuple[str, str] | None:
    """run/login.json {username, password} (0600, gitignored, bridge-only)."""
    d = C.read_json(C.LOGIN_JSON, {}) or {}
    if d.get("username") and d.get("password"):
        return str(d["username"]), str(d["password"])
    return None


def save_login_interactive() -> int:
    user = getpass.getpass("codingcontest.org username (hidden): ").strip()
    pw = getpass.getpass("password (hidden): ")
    if not user or not pw:
        print("nothing saved")
        return 1
    C.write_json(C.LOGIN_JSON, {"username": user, "password": pw}, mode=0o600)
    print(f"saved to {C.LOGIN_JSON} (chmod 600); used by `./ccc browser login` and the daemon's auto re-login")
    return 0


def notify(title: str, body: str = "") -> None:
    """herdr notification with sound (CCC_BRIDGE_NOTIFY=0 disables it, e.g. in tests)."""
    C.log.warning("NOTIFY %s %s", title, body)
    if os.environ.get("CCC_BRIDGE_NOTIFY", "1") in ("0", "false", "no"):
        return
    try:
        args = ["herdr", "notification", "show", title, "--sound", "request"]
        if body:
            args += ["--body", body]
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:  # noqa: BLE001
        pass


async def portal_page(browser: Browser) -> Page | None:
    page, _ = await pick(browser)
    if page is not None and C.is_portal_url(page.url):
        return page
    for pg in all_pages(browser):
        if C.is_portal_url(pg.url):
            return pg
    return page


async def current_user(page: Page) -> tuple[int, str]:
    """GET /api/auth/current-user inside the portal page → (code, detail).

    code 200 = logged in; 401 = logged out (401/403, or redirected to /login); 0 = unknown
    (not on the portal, endpoint missing, server error, HTML instead of JSON)."""
    if not C.is_portal_url(page.url):
        return 0, f"not on the portal ({page.url[:80]})"
    try:
        r = await asyncio.wait_for(page.evaluate("""async (u) => {
            try { const r = await fetch(u, {credentials: 'include', headers: {'Accept': 'application/json'}});
                  const t = await r.text();
                  return [r.status, t.slice(0, 200), r.redirected ? r.url : '', r.headers.get('content-type') || '']; }
            catch (e) { return [0, String(e), '', '']; } }""", CURRENT_USER), 20)
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)[:120]
    status, text, final, ctype = int(r[0]), r[1], r[2], r[3]
    if status in (401, 403) or (final and on_login_page(final)):
        return 401, f"{status} {final or text[:100]}".strip()
    if status == 200 and ("json" in ctype or text.lstrip()[:1] in ("{", "[")):
        return 200, "200"
    return 0, f"{status} {ctype} {text[:80]!r}"


def on_login_page(url: str) -> bool:
    try:
        return C.is_portal_url(url) and urlparse(url).path.rstrip("/").endswith(("/login", "/signin"))
    except ValueError:
        return False


def game_page_url(base: str) -> str:
    st = C.load_state()
    if st.get("game_page_url"):
        return st["game_page_url"]
    sec = C.load_secrets()
    slug = sec.get("slug") or sec.get("postmessage_slug") or cfg()["contest"].get("slug")
    return f"{base}/contests/{slug}/game"


_USER_SEL = "#signinUsername, [name=signinUsername], [formcontrolname=signinUsername], input[autocomplete=username]"
_PASS_SEL = "#signinPassword, [name=signinPassword], [formcontrolname=signinPassword], input[type=password]"


async def login(browser: Browser, creds: tuple[str, str] | None = None, *, reload_game: bool = True,
                log=None) -> bool:
    """Log in through the real UI (fallback: in-page POST /api/auth/login), verify, reload the game."""
    say = log or print
    creds = creds or saved_credentials()
    if not creds:
        say("no saved credentials (./ccc browser save-login)")
        return False
    user, pw = creds
    page = await portal_page(browser)
    if page is None:  # reuse a tab stuck on the network error page before opening a new one
        page = next((pg for pg in all_pages(browser) if pg.url.startswith("chrome-error://")), None) \
            or await browser.contexts[0].new_page()
    base = portal_base(page)
    st, detail = await current_user(page)
    from .net import is_network_error
    if st == 0 and is_network_error(detail):  # no network: navigating to /login would only strand the tab
        say(f"portal unreachable ({detail[:80]}); not logging in")
        return False
    if st == 200:
        say("already logged in (current-user 200)")
    else:
        ok = False
        try:
            await page.goto(base + "/login", wait_until="domcontentloaded", timeout=30000)
            from .actions import dismiss_cookie_banner
            await dismiss_cookie_banner(page, say)
            u = page.locator(_USER_SEL).first
            await u.wait_for(state="visible", timeout=15000)
            await u.fill(user)
            p = page.locator(_PASS_SEL).first
            await p.fill(pw)
            btn = page.locator("form button[type=submit], form input[type=submit]")
            if not await btn.count():
                btn = page.get_by_role("button", name=re.compile(r"sign ?in|log ?in|login|anmelden", re.I))
            if await btn.count():
                await btn.first.click(timeout=5000)
            else:
                await p.press("Enter")
            for _ in range(30):
                await asyncio.sleep(0.5)
                if not on_login_page(page.url) and (await current_user(page))[0] == 200:
                    ok = True
                    break
            say("UI login " + ("succeeded" if ok else "did not confirm"))
        except Exception as exc:  # noqa: BLE001
            say(f"UI login failed: {str(exc)[:150]}")
        if not ok:
            ok = await _api_login(page, base, user, pw, say)
        st, detail = await current_user(page)
        if st != 200:
            say(f"login failed: current-user {detail}")
            return False
    if reload_game:
        url = game_page_url(base)
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            say(f"reloaded game page {url}")
        except Exception as exc:  # noqa: BLE001
            say(f"game page reload failed: {str(exc)[:150]}")
    return True


async def _api_login(page: Page, base: str, user: str, pw: str, say) -> bool:
    try:
        if not C.is_portal_url(page.url):
            await page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
        res = await page.evaluate("""async ([u, user, pw, cu]) => {
            const xsrf = () => { const m = document.cookie.match(/(?:^|;\\s*)XSRF-TOKEN=([^;]+)/); return m ? decodeURIComponent(m[1]) : null; };
            if (!xsrf()) { try { await fetch(cu, {credentials: 'include'}); } catch (e) {} }
            const h = {'Content-Type': 'application/json', 'Accept': 'application/json'};
            if (xsrf()) h['X-XSRF-TOKEN'] = xsrf();
            const r = await fetch(u, {method: 'POST', credentials: 'include', headers: h, body: JSON.stringify({username: user, password: pw})});
            return r.status; }""", [LOGIN_API, user, pw, CURRENT_USER])
        say(f"API login → {res}")
        return int(res) == 200
    except Exception as exc:  # noqa: BLE001
        say(f"API login failed: {str(exc)[:150]}")
        return False


def is_auth_failure(url: str, status: int, game_origins: set[str], body: bytes | None = None) -> str | None:
    """'portal' | 'game' when a response looks like a lost session/token, else None."""
    if status not in (401, 403):
        return None
    path = urlparse(url).path
    text = (body or b"")[:500].decode("utf-8", "replace").lower()
    if any(w in text for w in ("not unlocked", "locked", "cooldown", "too large")):
        return None
    if C.is_portal_url(url) and path.startswith("/api/") and not C.is_game_url(url, game_origins):
        return "portal"
    if C.is_game_url(url, game_origins) and (path.startswith("/api/") or path.startswith("/game/")) \
            and "files." not in url and "/game-files/" not in path:
        return "game"
    return None


# ---------------------------------------------------------------------------------------------
# Incident state, shared by daemon and CLI through run/bridge-state.json


def auth_state() -> dict:
    return C.load_state().get("auth") or {"state": "unknown"}


def mark_lost(kind: str, detail: str) -> bool:
    """Emit auth.lost once per incident (+ herdr notification). Returns True if this opened one."""
    opened = []

    def upd(st):
        a = st.get("auth") or {}
        # a portal logout during an open game-token incident is a new, worse incident (needs a re-login)
        if a.get("state") != "lost" or (a.get("kind") == "game" and kind == "portal"):
            st["auth"] = {"state": "lost", "kind": kind, "detail": detail[:300], "since": C.now_iso(),
                          "failures": 0}
            opened.append(True)
    C.update_state(upd)
    if opened:
        C.events.emit("auth.lost", kind=kind, detail=detail[:300])
        msg = "auto re-login will be tried" if (kind == "portal" and saved_credentials()) else \
            ("reloading the game page" if kind == "game" else "log in again: ./ccc browser login")
        notify("CCC: logged out", f"{kind}: {detail[:120]}; {msg}")
        C.log.warning("auth.lost (%s): %s", kind, detail)
    return bool(opened)


def mark_ok(source: str) -> bool:
    """Close an open incident with auth.restored. Returns True if one was closed."""
    closed = []

    def upd(st):
        a = st.get("auth") or {}
        if a.get("state") == "lost":
            closed.append(a)
        if a.get("state") != "ok":
            st["auth"] = {"state": "ok", "since": C.now_iso(), "source": source}
    if auth_state().get("state") == "ok":
        return False
    C.update_state(upd)
    if closed:
        C.events.emit("auth.restored", kind=closed[0].get("kind"), source=source, lost_since=closed[0].get("since"))
        C.log.info("auth.restored (%s)", source)
    return bool(closed)


def note_failure() -> int:
    n = []

    def upd(st):
        a = st.setdefault("auth", {"state": "lost"})
        a["failures"] = int(a.get("failures") or 0) + 1
        n.append(a["failures"])
    C.update_state(upd)
    return n[0]
