"""Adapter registry + per-capability dispatcher (docs/ADAPTIVE.md).

Order: live_*.py (newest first; written by the pilot during the contest) → engine2026 → generic.
Each adapter's `matches(game_info, url)` filters the chain. `run(cap, ctx, ...)` tries the chain in
order and returns (result, adapter name); when every layer fails it emits `capability.fail
{capability, level, detail, tried}` and raises CapabilityFailed. Files are re-imported whenever their
mtime changes (hot reload) or on `./ccc bridge reload`. A live adapter with a syntax error is
skipped and reported, never fatal. Env CCC_BRIDGE_ADAPTERS=a,b restricts the chain and '!a' excludes
one (tests, or to force a layer); contest.toml [bridge] disable_adapters = ["generic"] drops built-in
layers persistently (never live_* ones).
"""
from __future__ import annotations

import importlib.util
import os
import sys
import time
import traceback
from pathlib import Path

from .. import common as C
from .. import net
from .base import ACTION_CAPS, CAPS, Adapter, CapabilityFailed, Ctx, NetworkDown, NotSupported  # noqa: F401

DIR = Path(__file__).resolve().parent
BUILTIN = ("engine2026", "generic")
_cache: dict[Path, tuple[float, Adapter | None, str | None]] = {}
LOAD_ERRORS: dict[str, str] = {}


def live_dir() -> Path:
    """Where live_*.py adapters are read from (CCC_BRIDGE_LIVE_DIR for tests; default this folder)."""
    return Path(os.environ.get("CCC_BRIDGE_LIVE_DIR") or DIR)


def _files() -> list[Path]:
    live = sorted(live_dir().glob("live_*.py"), key=lambda p: p.stat().st_mtime, reverse=True)
    return live + [DIR / f"{b}.py" for b in BUILTIN]


def _load(path: Path, force: bool = False) -> Adapter | None:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == mtime and not force:
        return hit[1]
    name = f"{__name__}.{path.stem}"
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        ad = getattr(mod, "ADAPTER", None)
        if ad is None:
            cls = next((v for v in vars(mod).values() if isinstance(v, type) and issubclass(v, Adapter)
                        and v is not Adapter and v.__module__ == name), None)
            ad = cls() if cls else None
        if ad is None:
            raise RuntimeError("no ADAPTER and no Adapter subclass")
        if not getattr(ad, "name", None) or ad.name == "base":
            ad.name = path.stem
        ad._ccc_live = path.name.startswith("live_")  # pilot-written: never disabled by contest.toml
        _cache[path] = (mtime, ad, None)
        LOAD_ERRORS.pop(path.name, None)
        if hit:
            C.log.info("adapter reloaded: %s", path.name)
        return ad
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        _cache[path] = (mtime, None, err)
        LOAD_ERRORS[path.name] = err + "\n" + traceback.format_exc(limit=3)
        C.log.warning("adapter %s failed to load: %s", path.name, err)
        return None


def load_all(force: bool = False) -> list[Adapter]:
    for p in list(_cache):
        if not p.exists():
            _cache.pop(p, None)
    return [a for p in _files() if (a := _load(p, force)) is not None]


def status() -> list[dict]:
    load_all()
    out = []
    for p in _files():
        mtime, ad, err = _cache.get(p, (0, None, "not loaded"))
        out.append({"file": p.name, "adapter": getattr(ad, "name", None), "ok": ad is not None, "error": err,
                    "excluded": excluded_reason(ad) if ad is not None else None,
                    "mtime": time.strftime("%H:%M:%S", time.localtime(mtime)) if mtime else None,
                    "caps": [c for c in CAPS if ad is not None and _implements(ad, c)]})
    return out


def _implements(ad: Adapter, cap: str) -> bool:
    if cap == "verdict":
        return type(ad).verdict is not Adapter.verdict
    return getattr(type(ad), cap, None) is not getattr(Adapter, cap, None)


_toml_cache: dict = {"key": None, "disabled": []}


def disabled_adapters() -> list[str]:
    """contest.toml [bridge] disable_adapters, re-read whenever the file changes (no restart needed;
    a supervised restart keeps it). CCC_CONTEST_TOML points elsewhere (tests)."""
    import tomllib
    p = Path(os.environ.get("CCC_CONTEST_TOML") or (C.ROOT / "contest.toml"))
    try:
        key = (str(p), p.stat().st_mtime)
    except OSError:
        return []
    if _toml_cache["key"] != key:
        try:
            v = tomllib.loads(p.read_text(encoding="utf-8")).get("bridge", {}).get("disable_adapters", [])
            _toml_cache["disabled"] = [str(x) for x in v] if isinstance(v, list) else []
        except Exception as exc:  # noqa: BLE001
            C.log.warning("contest.toml unreadable for disable_adapters: %s", exc)
            _toml_cache["disabled"] = []
        _toml_cache["key"] = key
    return _toml_cache["disabled"]


def env_filter() -> tuple[list[str], list[str]]:
    """CCC_BRIDGE_ADAPTERS: 'a,b' = only these; '!a' = exclude a (may be combined)."""
    items = [x.strip() for x in os.environ.get("CCC_BRIDGE_ADAPTERS", "").split(",") if x.strip()]
    return [x for x in items if not x.startswith("!")], [x[1:] for x in items if x.startswith("!")]


def excluded_reason(a: Adapter) -> str | None:
    only, minus = env_filter()
    if only and a.name not in only:
        return "not in CCC_BRIDGE_ADAPTERS"
    if a.name in minus:
        return "excluded by CCC_BRIDGE_ADAPTERS"
    if a.name in disabled_adapters() and not getattr(a, "_ccc_live", False):
        return "disabled in contest.toml [bridge] disable_adapters"
    return None


def chain(game_info: dict | None = None, url: str | None = None) -> list[Adapter]:
    gi = game_info if game_info is not None else C.load_game_info()
    url = url if url is not None else (C.read_json(C.BRIDGE_JSON, {}) or {}).get("game_frame_url") or ""
    out = []
    for a in load_all():
        if excluded_reason(a):
            continue
        try:
            if a.matches(gi, url):
                out.append(a)
        except Exception as exc:  # noqa: BLE001
            C.log.warning("adapter %s.matches failed: %s", a.name, exc)
    return out


async def run(cap: str, ctx: Ctx, *args, level: int | None = None, emit_fail: bool = True, **kw):
    """Try `cap` down the adapter chain. Returns (result, adapter name)."""
    assert cap in CAPS, cap
    tried: list[dict] = []
    owner = ctx.options.get("owner", "bridge")

    async def attempt():
        for ad in chain():
            if not _implements(ad, cap):
                continue
            t0 = time.time()
            try:
                res = await getattr(ad, cap)(ctx, *args, **kw)
            except NotSupported:
                continue
            except C.ActionsHeld:
                raise
            except Exception as exc:  # noqa: BLE001
                tried.append({"adapter": ad.name, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
                ctx.log(f"[{cap}] {ad.name} failed: {str(exc)[:200]}")
                continue
            if res:
                if tried:
                    ctx.log(f"[{cap}] done by {ad.name} after {len(tried)} failed layer(s)")
                C.log.info("capability %s by %s in %.1fs", cap, ad.name, time.time() - t0)
                return res, ad.name
            tried.append({"adapter": ad.name, "error": "no result"})
            ctx.log(f"[{cap}] {ad.name}: no result")
        return None, None

    if cap in ACTION_CAPS | {"download", "submit", "inputs"} and cap != "auth":
        # an outage: the daemon probes and recovers; act once it is back. Still down → fail fast, try nothing
        if not await net.wait_up(ctx.log, cap):
            reach = await _reachable(ctx)
            if reach[0] is False:
                raise NetworkDown(cap, [{"adapter": "-", "error": f"network down: {reach[1][:200]}"}])
    if cap in ACTION_CAPS | {"download", "submit"} and cap not in ("auth", "enter"):
        await _wait_auth(ctx, cap)
    if cap in ACTION_CAPS:
        async with C.aaction_lock(cap, owner=owner, wait_s=ctx.options.get("lock_wait", 120)):
            res, name = await attempt()
    else:
        res, name = await attempt()
    if name is not None:
        return res, name
    detail = "; ".join(f"{t['adapter']}: {t['error']}" for t in tried) or "no adapter implements it"
    if tried and cap != "auth":
        # an unreachable portal is an outage, not a site change: no capability.fail (no pilot wake-up)
        reach = (False, "net.down open") if net.is_down() else await _reachable(ctx)
        if reach[0] is False:
            net.mark_down(f"{cap} failed and the portal does not answer ({reach[1][:120]})")
            ctx.log(f"[{cap}] network down ({reach[1][:100]}): not a capability failure")
            raise NetworkDown(cap, tried)
    if emit_fail:
        C.emit_capability_fail(cap, level, detail, tried)
    raise CapabilityFailed(cap, tried)


async def _reachable(ctx: Ctx) -> tuple[bool | None, str]:
    try:
        return await net.portal_reachable(ctx.browser)
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)[:100]


async def _wait_auth(ctx: Ctx, cap: str, timeout: float = 90) -> None:
    """During an open auth incident (the daemon is re-logging in), wait instead of acting on a dead session."""
    import asyncio
    from .. import auth as A
    st = A.auth_state()
    if st.get("state") != "lost":
        return
    ctx.log(f"[{cap}] auth lost ({st.get('kind')}: {st.get('detail', '')[:80]}); waiting up to {timeout:.0f}s for re-login")
    t0 = time.time()
    while time.time() - t0 < timeout:
        await asyncio.sleep(1)
        if A.auth_state().get("state") != "lost":
            ctx.log(f"[{cap}] auth restored after {time.time() - t0:.0f}s")
            await asyncio.sleep(2)  # let the reloaded game page settle
            return
    ctx.log(f"[{cap}] still logged out; trying anyway")


def passive_verdict(url: str, status: int, obj) -> tuple[dict, str] | tuple[None, None]:
    """First adapter that recognises this response as a verdict: ({level, file_id, body}, adapter)."""
    for ad in chain():
        if not _implements(ad, "verdict"):
            continue
        try:
            v = ad.verdict(url, status, obj)
        except Exception as exc:  # noqa: BLE001
            C.log.warning("adapter %s.verdict failed: %s", ad.name, exc)
            continue
        if v:
            return v, ad.name
    return None, None
