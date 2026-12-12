"""Network outages (home internet blip during the contest), shared by daemon and CLI via run/bridge-state.json.

A network failure is not an auth failure: while the portal is unreachable the bridge emits `net.down` once,
probes with backoff (15 s → 30 s → 60 s, then every 60 s, forever) and never counts the outage against the
3-strike auto re-login rule (that stays for real 401s / wrong passwords). Once a probe gets any answer from the
portal it emits `net.up` and the daemon catches up (reload, auth, level state, missed downloads).
"""
from __future__ import annotations

import asyncio
import os
import re
import time

from . import common as C

# Chrome net errors, fetch() TypeErrors, Playwright navigation timeouts, gateway errors from a proxy/CDN
NET_ERR_RE = re.compile(
    r"net::ERR_(INTERNET_DISCONNECTED|NAME_NOT_RESOLVED|NAME_RESOLUTION_FAILED|CONNECTION_REFUSED|"
    r"CONNECTION_RESET|CONNECTION_CLOSED|CONNECTION_ABORTED|CONNECTION_FAILED|CONNECTION_TIMED_OUT|TIMED_OUT|"
    r"ADDRESS_UNREACHABLE|NETWORK_CHANGED|NETWORK_IO_SUSPENDED|EMPTY_RESPONSE|PROXY_CONNECTION_FAILED|"
    r"TUNNEL_CONNECTION_FAILED|SOCKET_NOT_CONNECTED|DNS_[A-Z_]+)"
    r"|Failed to fetch|NetworkError when attempting|Load failed|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH|"
    r"EHOSTUNREACH|getaddrinfo|Name or service not known|Temporary failure in name resolution|"
    r"Network is unreachable|Connection refused|chrome-error://|"
    r"Timeout \d+ms exceeded|^\s*(502|503|504)\b", re.I)


def is_network_error(text) -> bool:
    return bool(text) and bool(NET_ERR_RE.search(str(text)))


def backoff_s(attempt: int) -> float:
    """Seconds before probe number `attempt` (0-based) while the network is down: 15, 30, 60, 60, …
    (CCC_BRIDGE_NET_BACKOFF="2,4,8" overrides the steps, e.g. in tests; the last one repeats)."""
    raw = os.environ.get("CCC_BRIDGE_NET_BACKOFF") or ""
    steps = [float(x) for x in raw.split(",") if x.strip()] or [15.0, 30.0, 60.0]
    return steps[min(attempt, len(steps) - 1)]


def wait_limit_s() -> float:
    """How long a CLI action (submit, download) waits for the network to come back before trying anyway."""
    return float(os.environ.get("CCC_BRIDGE_NET_WAIT_S") or C.bcfg().get("net_wait_s", 240))


def net_state() -> dict:
    return C.load_state().get("net") or {"state": "up"}


def is_down() -> bool:
    return net_state().get("state") == "down"


def mark_down(detail: str) -> bool:
    """Open a network incident: `net.down` once. Returns True if this call opened it."""
    opened = []

    def upd(st):
        n = st.get("net") or {}
        if n.get("state") != "down":
            st["net"] = {"state": "down", "since": C.now_iso(), "since_epoch": time.time(), "detail": detail[:300]}
            opened.append(True)
    C.update_state(upd)
    if opened:
        C.events.emit("net.down", detail=detail[:300])
        C.log.warning("net.down: %s", detail[:200])
    return bool(opened)


def mark_up(source: str) -> float | None:
    """Close the incident with `net.up`. Returns the outage length in seconds if one was closed."""
    closed = []

    def upd(st):
        n = st.get("net") or {}
        if n.get("state") == "down":
            closed.append(n)
            st["net"] = {"state": "up", "since": C.now_iso(), "source": source}
    if not is_down():
        return None
    C.update_state(upd)
    if not closed:
        return None
    down_s = round(time.time() - float(closed[0].get("since_epoch") or time.time()), 1)
    C.events.emit("net.up", source=source, down_s=down_s, down_since=closed[0].get("since"))
    C.log.info("net.up after %.0fs (%s)", down_s, source)
    return down_s


async def wait_up(log, what: str, timeout: float | None = None) -> bool:
    """While a network incident is open (the daemon probes and recovers), wait instead of failing at once.
    Returns True when the network is up (again)."""
    if not is_down():
        return True
    timeout = wait_limit_s() if timeout is None else timeout
    st = net_state()
    log(f"[{what}] network down since {st.get('since')} ({st.get('detail', '')[:80]}); waiting up to {timeout:.0f}s")
    t0 = time.time()
    while time.time() - t0 < timeout:
        await asyncio.sleep(1)
        if not is_down():
            log(f"[{what}] network back after {time.time() - t0:.0f}s")
            return True
    log(f"[{what}] network still down after {timeout:.0f}s")
    return False


async def portal_reachable(browser) -> tuple[bool | None, str]:
    """Does the portal answer at all (any HTTP status)? (True, …) yes; (False, …) unreachable; (None, …) no
    portal tab to ask from. Read-only: one same-origin fetch in the portal page, no navigation."""
    from . import auth as A
    from .conn import all_pages
    page = await A.portal_page(browser)
    if page is None or not C.is_portal_url(page.url):
        err = [pg.url for pg in all_pages(browser) if pg.url.startswith("chrome-error://")]
        return (False, "a tab shows the browser's network error page") if err else (None, "no portal tab")
    st, d = await A.current_user(page)
    if st in (200, 401):
        return True, f"current-user {d}"
    m = re.match(r"\s*(\d{3})\b", d)
    if m:  # the server (or a proxy in front of it) answered
        return int(m.group(1)) not in (502, 503, 504), f"current-user {d[:80]}"
    return False, f"current-user {d[:120]}"  # fetch failed / timed out
