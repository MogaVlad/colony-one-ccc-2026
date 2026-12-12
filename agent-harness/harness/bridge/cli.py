"""CLI for the bridge: `./ccc browser ...`, `./ccc bridge ...`, `./ccc web ...`.

Port: --port > env CCC_CDP_PORT > contest.toml [browser].cdp_port. Tests use 9300-9399 with
CCC_RUN_DIR/CCC_LEVELS_DIR temp dirs; 9222 is the human's contest browser.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import common as C
from . import net
from ..config import CAPTURE, ROOT, RUN


def _port_parent() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--port", type=int, default=None, help="CDP port (default: $CCC_CDP_PORT or contest.toml)")
    return p


# ---------------------------------------------------------------------------------------------
# browser


def _browser_start(a):
    from . import browser
    headless = False if a.headed else (True if a.headless else None)  # None: contest.toml [browser] headless
    return browser.start(C.cdp_port(a.port), a.profile, a.url, headless, a.binary)


def _browser_stop(a):
    from . import browser
    return browser.stop(C.cdp_port(a.port))


def _browser_status(a):
    from . import browser
    return browser.status(C.cdp_port(a.port))


def _browser_view(a):
    from . import svc
    from . import view as V
    port, unit = a.port, V.unit_name(a.port)
    if a.stop:
        ok = svc.stop(unit) if svc.available() else False
        print(f"view unit {unit} " + ("stopped" if ok else "did not stop (not running?)"))
        return 0 if ok else 1
    try:
        bind_ip = V.resolve_bind(a.bind)
    except C.BridgeError as exc:
        print(f"ERROR: {exc}")
        return 1
    cdp = C.cdp_port(a.cdp_port)
    if a.foreground:
        C.setup_logging()
        try:
            asyncio.run(V.serve(port, bind_ip, cdp, a.fps, a.quality))
        except KeyboardInterrupt:
            pass
        return 0
    h = V.health(bind_ip, port)
    if a.status or h:
        if h:
            print(f"view UP: {V.url_for(bind_ip, port)}\n  tab {h.get('page') or '-'}, {h.get('frames')} frames, "
                  f"last {h.get('frame_age_s')}s ago, {h.get('viewers')} viewer(s), ≤{h.get('fps_cap')} fps")
            return 0
        print(f"view DOWN on {bind_ip}:{port}")
        return 1
    argv = [sys.executable, "-m", "harness.cli", "browser", "view", "--foreground", "--port", str(port),
            "--bind", bind_ip, "--cdp-port", str(cdp), "--fps", str(a.fps), "--quality", str(a.quality)]
    RUN.mkdir(parents=True, exist_ok=True)
    if svc.available():
        ok, msg = svc.start(unit, argv, mem="400M", log=V.log_path(port), cwd=str(ROOT), env=svc.caller_env(),
                            props={"TimeoutStopSec": "5"})
        if not ok:
            print(f"systemd-run failed: {msg[:200]}")
            return 1
    else:
        subprocess.Popen(argv, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=open(V.log_path(port), "ab"),
                         stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
    for _ in range(40):
        time.sleep(0.25)
        h = V.health(bind_ip, port)
        if h:
            break
    if not h:
        print(f"view did not come up; see {V.log_path(port)}")
        return 1
    print(f"live view (read-only): {V.url_for(bind_ip, port)}\n  unit {unit if svc.available() else '-'}, "
          f"CDP {cdp}, ≤{a.fps} fps; stop: ./ccc browser view --port {port} --stop")
    return 0


def _browser_save_login(a):
    from .auth import save_login_interactive
    return save_login_interactive()


def _browser_login(a):
    from . import auth as A
    creds = A.saved_credentials()
    if not creds:
        if a.auto:
            print("no saved credentials; run ./ccc browser save-login first")
            return 1
        import getpass
        creds = (getpass.getpass("username (hidden): ").strip(), getpass.getpass("password (hidden): "))

    async def go(browser):
        async with C.aaction_lock("browser login"):
            return await A.login(browser, creds, reload_game=not a.no_reload)
    ok = _run(_with_browser(a, go))
    if ok is True:
        A.mark_ok("browser login")
        print("logged in (current-user 200)")
        return 0
    print("login FAILED")
    return 1


def _browser_check_login(a):
    from . import auth as A

    async def go(browser):
        page = await A.portal_page(browser)
        if page is None:
            print("no page")
            return 1
        st, detail = await A.current_user(page)
        print(f"current-user: {detail}  ({'logged in' if st == 200 else 'LOGGED OUT' if st == 401 else 'unknown'})")
        print(f"incident state: {A.auth_state()}")
        print(f"saved credentials: {'yes' if A.saved_credentials() else 'no'}")
        return 0 if st == 200 else 1
    return _run(_with_browser(a, go))


# ---------------------------------------------------------------------------------------------
# bridge daemon


def _bridge_pid() -> int | None:
    try:
        pid = int(C.BRIDGE_PID.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if C.pid_alive(pid) else None


def _bridge_run(a):
    port = C.cdp_port(a.port)
    pid = _bridge_pid()
    if pid and pid != os.getpid():
        print(f"bridge already running (pid {pid}); ./ccc bridge stop first")
        return 1
    if a.foreground:
        from .recorder import main
        RUN.mkdir(parents=True, exist_ok=True)
        C.BRIDGE_PID.write_text(str(os.getpid()))  # however it was launched (unit, pane, test)
        main(port)
        return 0
    from . import svc
    RUN.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "harness.cli", "bridge", "run", "--foreground", "--port", str(port)]
    unit, proc = None, None
    if svc.available():
        # own systemd --user service: outside herdr's cgroup (a herdr OOM kill no longer takes it down);
        # OOMPolicy=continue: an intake child killed for memory does not stop the daemon
        unit = svc.unit_name("bridge", port)
        if svc.is_active(unit):
            print(f"unit {unit} is already active (a bridge for port {port} from another run dir?); "
                  f"systemctl --user stop {unit}")
            return 1
        ok, msg = svc.start(unit, argv, mem=svc.limit("bridge_mem", "2G"), log=C.BRIDGE_LOG, cwd=str(ROOT),
                            env=svc.caller_env(), props={"OOMPolicy": "continue", "TimeoutStopSec": "10"})
        if not ok:
            print(f"systemd-run failed ({msg[:200]}); starting it directly instead")
            unit = None
    if unit is None:
        logf = open(C.BRIDGE_LOG, "ab")
        proc = subprocess.Popen(argv, cwd=str(ROOT), env=dict(os.environ), stdin=subprocess.DEVNULL, stdout=logf,
                                stderr=logf, start_new_session=True, close_fds=True)
        C.BRIDGE_PID.write_text(str(proc.pid))
    pid = proc.pid if proc else None
    for _ in range(60):
        time.sleep(0.25)
        pid = pid or (svc.main_pid(unit) if unit else None)
        hb = C.read_json(C.BRIDGE_JSON, {}) or {}
        if pid and hb.get("pid") == pid and hb.get("attached"):
            break
        if (proc is not None and proc.poll() is not None) or (unit and not svc.is_active(unit)):
            print(f"bridge exited; see {C.BRIDGE_LOG}")
            return 1
    hb = C.read_json(C.BRIDGE_JSON, {}) or {}
    att = "attached" if pid and hb.get("pid") == pid and hb.get("attached") else "not attached yet (browser up?)"
    how = f"unit {unit} (MemoryMax {svc.limit('bridge_mem', '2G')}), pid {pid}" if unit else f"pid {pid}"
    print(f"bridge daemon {how}, port {port}, {att}; log {C.BRIDGE_LOG}")
    return 0


def _bridge_stop(a):
    from . import svc
    pid = _bridge_pid()
    if not pid:
        print("bridge not running")
        return 0
    unit = svc.unit_of_pid(pid)
    if unit:  # SIGTERM, then SIGKILL after TimeoutStopSec; also ends its intake children
        ok = svc.stop(unit)
        print(f"bridge unit {unit} (pid {pid}) " + ("stopped" if ok else "did not stop"))
        return 0 if ok else 1
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not C.pid_alive(pid):
            break
        time.sleep(0.2)
    else:
        os.kill(pid, signal.SIGKILL)
    print(f"bridge pid {pid} stopped")
    return 0


def _bridge_status(a):
    hb = C.read_json(C.BRIDGE_JSON, {}) or {}
    pid = _bridge_pid()
    if not hb:
        print("bridge: no heartbeat (never ran)")
        return 1
    age = time.time() - float(hb.get("updated_epoch", 0))
    state = "RUNNING" if pid and age < 10 else ("STALE" if pid else "STOPPED")
    print(f"bridge {state}: pid {hb.get('pid')} port {hb.get('port')} attached={hb.get('attached')} "
          f"heartbeat {age:.0f}s ago")
    from . import svc
    unit = svc.unit_of_pid(pid)
    if pid:
        print(f"  unit {unit} ({svc.memory(unit)})" if unit else "  no systemd unit (started directly)")
    from .auth import auth_state
    print(f"  level {hb.get('level')}  game token captured: {'yes' if hb.get('auth_captured') else 'no'}  "
          f"login: {auth_state().get('state')}")
    h = C.hold_info()
    if h:
        print(f"  browser actions HELD by {h.get('by')} until {time.strftime('%H:%M:%S', time.localtime(h['until']))}")
    print(f"  main {hb.get('main_url')}\n  game {hb.get('game_frame_url')}\n  last capture {hb.get('last_event_ts')}")
    return 0 if state == "RUNNING" else 1


def _bridge_reload(a):
    from . import adapters
    adapters.load_all(force=True)
    _print_adapters(adapters.status())
    pid = _bridge_pid()
    if pid:
        os.kill(pid, signal.SIGHUP)
        print(f"daemon pid {pid}: reload requested (SIGHUP)")
    bad = [x for x in adapters.status() if not x["ok"]]
    return 1 if bad else 0


def _print_adapters(st):
    for x in st:
        if x["ok"] and x.get("excluded"):
            print(f"  {x['file']:28s} OFF  {x['adapter']:16s} {x['excluded']}")
        elif x["ok"]:
            print(f"  {x['file']:28s} OK   {x['adapter']:16s} mtime {x['mtime']}  caps: {', '.join(x['caps'])}")
        else:
            print(f"  {x['file']:28s} FAIL {(x['error'] or '').splitlines()[0]}")


def _bridge_adapters(a):
    from . import adapters
    print("adapter chain (first match wins per capability; live_* newest first):")
    _print_adapters(adapters.status())
    for f, err in adapters.LOAD_ERRORS.items():
        print(f"\n{f}:\n{err}")
    return 0


def _bridge_hold(a):
    h = C.set_hold(a.by, a.minutes)
    print(f"browser actions held by {a.by} until {time.strftime('%H:%M:%S', time.localtime(h['until']))}; "
          f"the bridge keeps recording. Release: ./ccc bridge release")
    C.events.emit("note", text=f"browser actions held by {a.by} for {a.minutes:g} min")
    return 0


def _bridge_release(a):
    had = C.release_hold()
    print("released" if had else "no hold was active")
    if had:
        C.events.emit("note", text="browser actions released")
    return 0


def _bridge_doctor(a):
    if not a.web and not a.engine_diff:
        a.web = True
    from . import doctor

    async def go(browser):
        rc = 0
        if a.web:
            rows = await doctor.web_probe(browser, a.cap, a.level, emit=not a.no_emit)
            print(doctor.format_probe(rows))
            rc |= 0 if all(r["ok"] for r in rows) else 1
        if a.engine_diff:
            rep = await doctor.engine_diff(browser)
            print(doctor.format_diff(rep))
            rc |= 0 if rep["verdict"] == "SAME" else 2
        return rc
    return _run(_with_browser(a, go))


# ---------------------------------------------------------------------------------------------
# web


def _run(coro):
    from .adapters.base import CapabilityFailed, NetworkDown
    try:
        return asyncio.run(coro)
    except KeyboardInterrupt:
        return 130
    except (C.BridgeError, C.ActionsHeld) as exc:
        print(f"ERROR: {exc}")
        return 1
    except NetworkDown as exc:
        print(f"NETWORK DOWN (net.down; no capability.fail): {exc.capability} could not reach the portal. "
              "The bridge daemon recovers by itself; retry after net.up.")
        return 3
    except CapabilityFailed as exc:
        print(f"FAILED (capability.fail emitted): {exc}")
        return 1


async def _with_browser(a, fn, track_downloads: bool = False, on_stored=None):
    """Connect, optionally own a download tracker (only when the daemon is not running; the daemon
    otherwise stores + announces downloads itself), run fn."""
    from .conn import connect
    from .downloads import DownloadTracker
    async with connect(a.port) as browser:
        tracker = None
        if track_downloads and not C.daemon_alive():
            tracker = DownloadTracker(browser, on_stored=on_stored)
            await tracker.start()
        try:
            return await fn(browser)
        finally:
            if tracker:
                await asyncio.sleep(0.5)
                await tracker.stop(reset=True)


def _web_state(a):
    async def go(browser):
        from .conn import all_pages, find_game_frame, frame_title
        for i, pg in enumerate(all_pages(browser)):
            game = await find_game_frame(pg)
            try:
                title = await pg.title()
            except Exception:  # noqa: BLE001
                title = "?"
            print(f"tab {i}: {title[:60]!r}  {pg.url}")
            for fr in pg.frames:
                if fr == pg.main_frame:
                    continue
                tag = "  ← GAME" if game is not None and fr == game else ""
                print(f"    frame {(await frame_title(fr))[:30]!r:32s} {fr.url[:110]}{tag}")
        sec = C.load_secrets()
        print(f"detected level: {C.detected_level()}")
        print(f"auth headers captured: {'yes' if sec.get('authorization') else 'no'}"
              f"{' (postMessage token: yes)' if sec.get('postmessage_token') else ''}"
              f"{' slug: ' + str(sec.get('slug') or sec.get('postmessage_slug')) if (sec.get('slug') or sec.get('postmessage_slug')) else ''}")
        print(f"bridge daemon: {'running' if C.daemon_alive() else 'not running'}")
        from .auth import auth_state
        st = auth_state()
        print(f"auth: {st.get('state')}" + (f" ({st.get('kind')}: {st.get('detail', '')[:80]}, since {st.get('since')})"
                                            if st.get("state") == "lost" else ""))
        h = C.hold_info()
        if h:
            print(f"browser actions HELD by {h.get('by')} until {time.strftime('%H:%M:%S', time.localtime(h['until']))}")
        gi = C.load_game_info()
        if gi:
            from .actions import format_game_info
            print(format_game_info(gi))
        vs = C.events.read(types=["submit.result"])[-5:]
        print(f"last {len(vs)} verdicts:")
        for v in vs:
            tag = "CORRECT" if v.get("correct") else ("WRONG" if v.get("correct") is False else "?")
            print(f"  {v['ts'][11:19]} L{v.get('level')} {v.get('file_id')}: {tag} {str(v.get('message', ''))[:100]}")
    return _run(_with_browser(a, go))


def _web_snap(a):
    async def go(browser):
        from .conn import pick
        from .snap import snap, snap_dir, summarize
        page, game = await pick(browser)
        if page is None:
            raise C.BridgeError("no page")
        level = a.level if a.level is not None else C.detected_level()
        out = snap_dir(level, a.out)
        idx = await snap(page, out, game)
        print(summarize(idx, out))
    return _run(_with_browser(a, go))


def _web_text(a):
    async def go(browser):
        from .conn import resolve_frame
        _, fr = await resolve_frame(browser, a.frame)
        print(await fr.evaluate("() => document.body ? document.body.innerText : ''"))
    return _run(_with_browser(a, go))


def _web_eval(a):
    async def go(browser):
        from .conn import resolve_frame
        _, fr = await resolve_frame(browser, a.frame)
        async with C.aaction_lock("eval", wait_s=a.lock_wait):
            res = await fr.evaluate(a.js)
        print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return _run(_with_browser(a, go))


def _web_click(a):
    async def go(browser):
        from .actions import click_target, prepare_ui
        from .conn import resolve_frame
        async with C.aaction_lock("click", wait_s=a.lock_wait):
            page, fr = await resolve_frame(browser, a.frame)
            if a.close_modals:
                page, fr = await prepare_ui(page, fr)
            print(await click_target(fr, a.target))
    return _run(_with_browser(a, go))


def _web_goto(a):
    async def go(browser):
        from .conn import pick
        page, _ = await pick(browser)
        if page is None:
            page = await browser.contexts[0].new_page()
        async with C.aaction_lock("goto", wait_s=a.lock_wait):
            r = await page.goto(a.url, wait_until="domcontentloaded")
        print(f"{r.status if r else '-'} {page.url}")
    return _run(_with_browser(a, go))


def _web_fetch(a):
    async def go(browser):
        from .conn import frame_fetch, resolve_frame
        _, fr = await resolve_frame(browser, a.frame or "game")
        headers = dict(h.split(":", 1) for h in (a.header or []))
        headers = {k.strip(): v.strip() for k, v in headers.items()}
        body = a.body
        if body is not None and not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/json"
        if a.method.upper() in ("GET", "HEAD"):
            r = await frame_fetch(fr, a.path, method=a.method, headers=headers, body=body, with_auth=not a.no_auth)
        else:
            async with C.aaction_lock(f"fetch {a.method}", wait_s=a.lock_wait):
                r = await frame_fetch(fr, a.path, method=a.method, headers=headers, body=body, with_auth=not a.no_auth)
        if r.get("error"):
            print(f"fetch error: {r['error']}")
            return 1
        out = Path(a.out) if a.out else CAPTURE / "fetch" / f"{C.stamp()}-{C.sanitize(a.path.split('?')[0], 60)}"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(r.body)
        print(f"{r.status} {r.ctype} {len(r.body)} bytes → {out}")
        j = r.json()
        if j is not None:
            if C.is_game_info(j):
                C.handle_game_info(j, source="web fetch")
            elif isinstance(j, dict) and isinstance(j.get("score"), dict):
                C.apply_score(j, "web fetch")
            if not a.quiet:
                txt = json.dumps(C.redact_obj(j), ensure_ascii=False, indent=1)
                print(txt[:4000] + ("\n…" if len(txt) > 4000 else ""))
        elif not a.quiet and r.ctype.startswith("text") and len(r.body) < 4000:
            print(r.body.decode("utf-8", "replace"))
        return 0 if 200 <= r.status < 400 else 1
    return _run(_with_browser(a, go))


def _web_download(a):
    n = a.level or C.detected_level()
    if not n:
        print("level unknown; pass N")
        return 1
    if C.level_done(n) and not a.force:
        print(f"level {n} is already passed and delivered (level.ready) in this contest: not downloading "
              "(--force to download + intake anyway)")
        return 0
    announced: list = []

    def announce(level, paths):
        paths = C.announce_filter(level, paths, force=a.force)
        if paths:
            C.emit_level_files(level, paths, source="web download")
            announced.append(level)

    async def go(browser):
        from .actions import download_level
        return await download_level(browser, n, announce=announce, fallback=not a.no_ui, inputs=a.inputs,
                                    ui_only=a.ui_only)
    def stored(level, p, new):
        if new:
            announce(level, [p])
    paths = _run(_with_browser(a, go, track_downloads=True, on_stored=stored))
    if not isinstance(paths, list):
        return paths if isinstance(paths, int) and paths else 1  # 3 = network down
    print(f"level {n}: {len(paths)} file(s) in {C.rel(C.level_dir(n) / 'raw')}")
    for p in paths:
        print(f"  {C.rel(p)}")
    if a.force and paths and not announced:  # forced: re-announce what is there (the daemon skips passed levels)
        C.emit_level_files(n, paths, source="web download --force")
        announced.append(n)
    if announced and C.auto_intake() and not a.no_intake:
        print(f"running ./ccc intake {n}")
        C.run_intake_blocking(n)
    return 0 if paths else 1


def _web_submit(a):
    from .actions import plan_files
    n = a.level
    plan = plan_files(n, a.files, a.manifest, a.file_id, a.force)
    done = []  # identical bytes already accepted: never uploaded again (e.g. a retry after a network outage)
    for p, fid in list(plan):
        why = None if a.again else C.already_accepted(n, fid, p)
        if why:
            print(f"L{n} {fid}: {C.rel(p)} already {why}; not resubmitting (--again to force)")
            done.append(fid)
            plan.remove((p, fid))
        else:
            print(f"L{n} {fid} ← {C.rel(p)} ({p.stat().st_size} bytes)")
    if not plan:
        print(f"{len(done)}/{len(done)} correct (all already accepted)")
        return 0

    async def go(browser):
        from . import adapters
        from .adapters.base import Ctx
        ctx = Ctx(browser, options={"api": a.api, "timeout": a.timeout, "lock_wait": a.lock_wait})
        res, name = await adapters.run("submit", ctx, n, plan, level=n)
        print(f"(submitted via {name})")
        blind = [r for r in res if r.get("correct") is None]
        if blind and (net.is_down() or (await net.portal_reachable(browser))[0] is False):
            net.mark_down(f"no verdict for {[r.get('file_id') for r in blind]}: the portal does not answer")
            print("verdict unknown: network down; after net.up the bridge reads passedFiles from contestant-info "
                  "and a retry skips files the platform already passed")
        elif blind:
            C.emit_capability_fail("verdict", n, f"no verdict for {[r.get('file_id') for r in blind]} after upload",
                                   [{"adapter": name, "error": str(blind[0].get("message"))[:200]}])
        return res
    res = _run(_with_browser(a, go))
    if not isinstance(res, list):
        return res if isinstance(res, int) and res else 1  # 3 = network down
    ok = sum(1 for r in res if r.get("correct")) + len(done)
    print(f"{ok}/{len(res) + len(done)} correct" + (f" ({len(done)} already accepted, not resubmitted)" if done else ""))
    return 0 if ok == len(res) + len(done) else 2


def _web_tour(a):
    n = a.level or C.detected_level()
    if not n:
        print("level unknown; pass --level N")
        return 1

    async def go(browser):
        from .tour import run_tour
        return await run_tour(browser, n, max_clicks=a.max_clicks, log=print, owner="cli-tour")
    res = _run(_with_browser(a, go))
    if not isinstance(res, dict):
        return res if isinstance(res, int) and res else 1
    from .tour import publish
    publish(res, "cli")
    print(f"level {n}: {res['clicked']} element(s) clicked/hovered, {res['revealed']} revealed text, "
          f"{res['new_info_count']} NEW-INFO, {res['skipped']} skipped → {res['map']} ({res['dir']}/)")
    if res.get("ui_txt"):
        print(f"  NEW-INFO text → {res['ui_txt']}")
    return 0


def _web_game_info(a):
    async def go(browser):
        from . import adapters
        from .actions import format_game_info
        from .adapters.base import Ctx
        gi, name = await adapters.run("game_info", Ctx(browser), level=None)
        print(format_game_info(gi))
        print(f"saved {C.rel(C.GAME_INFO)} (via {name})")
        return 0
    return _run(_with_browser(a, go))


def _web_sandbox(a):
    async def go(browser):
        from . import adapters
        from .adapters.base import Ctx
        p, name = await adapters.run("sandbox", Ctx(browser), a.level, level=a.level)
        print(f"sandbox → {C.rel(p)} (via {name})")
        return 0
    return _run(_with_browser(a, go))


def _web_sandbox_render(a):
    from .actions import sandbox_render
    fb = json.loads(a.feedback) if a.feedback else None
    return _run(_sandbox_render_main(a, sandbox_render, fb))


async def _sandbox_render_main(a, fn, fb):
    await fn(a.level, Path(a.input), Path(a.solution), Path(a.out) if a.out else None,
             html_path=Path(a.html) if a.html else None, feedback=fb, wait_s=a.wait, width=a.width)
    return 0


def _contest_arm(a):
    from datetime import datetime
    from .arm import arm
    from ..config import cfg
    slug = a.slug or cfg()["contest"]["slug"]
    at = datetime.fromisoformat(a.at.replace("Z", "+00:00")).timestamp() if a.at else None

    def stored(level, p, new):
        if new:
            C.emit_level_files(level, [p], source="contest arm")

    async def go(browser):
        return await arm(browser, slug, at=at, now=a.now, timeout_min=a.timeout_min,
                         log=lambda m: print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True))
    return _run(_with_browser(a, go, track_downloads=True, on_stored=stored))


def _contest_status(a):
    from .arm import contest_info, parse_contest
    from .auth import portal_page
    from ..config import cfg
    slug = a.slug or cfg()["contest"]["slug"]

    async def go(browser):
        page = await portal_page(browser)
        if page is None or not C.is_portal_url(page.url):
            print("no portal page open")
            return 1
        code, d = await contest_info(page, slug)
        print(f"/api/contests/{slug} → {code}  {parse_contest(d)}")
        if d is not None and a.raw:
            print(json.dumps(C.redact_obj(d), ensure_ascii=False, indent=1)[:4000])
        return 0 if code == 200 else 1
    return _run(_with_browser(a, go))


# ---------------------------------------------------------------------------------------------


def register(sub) -> None:
    pp = _port_parent()

    b = sub.add_parser("browser", help="dedicated contest Chromium: start | stop | status")
    bs = b.add_subparsers(dest="browser_cmd", required=True)
    s = bs.add_parser("start", parents=[pp], help="launch Chromium detached with remote debugging")
    s.add_argument("--headless", action="store_true", help="(contest default: contest.toml [browser] headless = true)")
    s.add_argument("--headed", action="store_true", help="a visible window (renders nothing while minimised)")
    s.add_argument("--url", default=None)
    s.add_argument("--profile", default=None, help="user-data-dir (default contest.toml profile_dir; tests: a temp dir)")
    s.add_argument("--binary", default=None)
    s.set_defaults(func=_browser_start)
    bs.add_parser("save-login", help="store portal username+password (getpass) in run/secrets.json (0600)"
                  ).set_defaults(func=_browser_save_login)
    s = bs.add_parser("login", parents=[pp], help="log in through the portal UI, verify, reload the game page")
    s.add_argument("--auto", action="store_true", help="saved credentials only, never prompt")
    s.add_argument("--no-reload", action="store_true", help="do not reload the game page afterwards")
    s.set_defaults(func=_browser_login)
    bs.add_parser("check-login", parents=[pp], help="GET /api/auth/current-user in the portal page"
                  ).set_defaults(func=_browser_check_login)
    bs.add_parser("stop", parents=[pp]).set_defaults(func=_browser_stop)
    bs.add_parser("status", parents=[pp]).set_defaults(func=_browser_status)
    s = bs.add_parser("view", help="read-only live view (MJPEG + last events) on 127.0.0.1, unit ccc-view-<port>")
    s.add_argument("--port", type=int, default=8765, help="HTTP port (default 8765)")
    s.add_argument("--bind", default="127.0.0.1", help="127.0.0.1 (default) | an IP; never 0.0.0.0")
    s.add_argument("--cdp-port", type=int, default=None, help="contest browser CDP port (default contest.toml)")
    s.add_argument("--fps", type=float, default=4.0, help="frame cap (default 4)")
    s.add_argument("--quality", type=int, default=60, help="JPEG quality (default 60)")
    s.add_argument("--stop", action="store_true")
    s.add_argument("--status", action="store_true")
    s.add_argument("--foreground", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(func=_browser_view)

    d = sub.add_parser("bridge", help="recorder daemon: run | stop | status")
    ds = d.add_subparsers(dest="bridge_cmd", required=True)
    r = ds.add_parser("run", parents=[pp], help="start the recorder (daemonizes unless --foreground)")
    r.add_argument("--foreground", action="store_true")
    r.set_defaults(func=_bridge_run)
    ds.add_parser("stop").set_defaults(func=_bridge_stop)
    ds.add_parser("status").set_defaults(func=_bridge_status)
    ds.add_parser("reload", help="re-import adapters (harness/bridge/adapters/*.py) here and in the daemon"
                  ).set_defaults(func=_bridge_reload)
    ds.add_parser("adapters", help="adapter chain, load errors, capabilities").set_defaults(func=_bridge_adapters)
    x = ds.add_parser("hold", help="pilot: hold browser actions (bridge keeps recording, makes no actions)")
    x.add_argument("--by", default="pilot")
    x.add_argument("--minutes", type=float, default=15)
    x.set_defaults(func=_bridge_hold)
    ds.add_parser("release", help="release a hold").set_defaults(func=_bridge_release)
    x = ds.add_parser("doctor", parents=[pp], help="read-only capability probes (--web) / engine bundle diff (--engine-diff)")
    x.add_argument("--web", action="store_true", help="probe every capability against the live page")
    x.add_argument("--cap", action="append", help="only these capabilities (repeatable)")
    x.add_argument("--level", type=int, default=None)
    x.add_argument("--engine-diff", action="store_true", help="compare the game engine bundle with docs/PLATFORM.md")
    x.add_argument("--no-emit", action="store_true", help="do not emit capability.fail for failed probes")
    x.set_defaults(func=_bridge_doctor)

    c = sub.add_parser("contest", help="contest lifecycle: arm (T0 entry) | status")
    cs = c.add_subparsers(dest="contest_cmd", required=True)
    x = cs.add_parser("arm", parents=[pp], help="wait for start, open the game, game-info, level 1 + intake")
    x.add_argument("--slug", default=None, help="contest slug (default contest.toml contest.slug)")
    x.add_argument("--at", default=None, help="override start time (ISO, e.g. 2026-10-23T13:00:00Z)")
    x.add_argument("--now", action="store_true", help="do not wait for the start time; poll status right away")
    x.add_argument("--timeout-min", type=float, default=60, help="give up this long after the start")
    x.set_defaults(func=_contest_arm)
    x = cs.add_parser("status", parents=[pp], help="GET /api/contests/<slug> from the portal page")
    x.add_argument("--slug", default=None)
    x.add_argument("--raw", action="store_true")
    x.set_defaults(func=_contest_status)

    w = sub.add_parser("web", help="act in / read from the contest browser")
    ws = w.add_subparsers(dest="web_cmd", required=True)
    lp = argparse.ArgumentParser(add_help=False)
    lp.add_argument("--lock-wait", type=float, default=120, help="seconds to wait for run/actions.lock / a pilot hold")
    frame_help = "game | main | substring of a frame URL (default: game if present, else main)"

    ws.add_parser("state", parents=[pp], help="tabs, frames, level, auth yes/no, last verdicts").set_defaults(func=_web_state)

    x = ws.add_parser("snap", parents=[pp], help="full capture now (screens, tiles, text, hidden text, ARIA, canvas, HTML)")
    x.add_argument("--level", type=int, default=None)
    x.add_argument("--out", default=None)
    x.set_defaults(func=_web_snap)

    x = ws.add_parser("text", parents=[pp], help="print visible text of a frame")
    x.add_argument("--frame", default=None, help=frame_help)
    x.set_defaults(func=_web_text)

    x = ws.add_parser("eval", parents=[pp, lp], help="evaluate JS in a frame, print JSON")
    x.add_argument("js")
    x.add_argument("--frame", default=None, help=frame_help)
    x.set_defaults(func=_web_eval)

    x = ws.add_parser("click", parents=[pp, lp], help="click visible text or css=SELECTOR")
    x.add_argument("target")
    x.add_argument("--frame", default=None, help=frame_help)
    x.add_argument("--no-close-modals", dest="close_modals", action="store_false",
                   help="do not dismiss the cookie banner / How-to-Play modal first")
    x.set_defaults(func=_web_click)

    x = ws.add_parser("goto", parents=[pp, lp], help="navigate the contest tab")
    x.add_argument("url")
    x.set_defaults(func=_web_goto)

    x = ws.add_parser("fetch", parents=[pp, lp], help="fetch() inside the game frame with the captured auth headers")
    x.add_argument("path")
    x.add_argument("--method", default="GET")
    x.add_argument("--body", default=None, help="request body (JSON text)")
    x.add_argument("--header", action="append", help="extra header 'K: V' (repeatable)")
    x.add_argument("--out", default=None)
    x.add_argument("--frame", default=None, help=frame_help)
    x.add_argument("--no-auth", action="store_true")
    x.add_argument("-q", "--quiet", action="store_true")
    x.set_defaults(func=_web_fetch)

    x = ws.add_parser("download", parents=[pp], help="get level N files into levels/lN/raw/ (+ level.files, intake)")
    x.add_argument("level", type=int, nargs="?", default=None)
    x.add_argument("--inputs", action="store_true", help="also fetch each input via /level/N/input/<id>")
    x.add_argument("--no-ui", action="store_true", help="no click fallback")
    x.add_argument("--ui-only", action="store_true", help="skip the API; click 'Download Level N' and catch the browser download")
    x.add_argument("--no-intake", action="store_true")
    x.add_argument("--force", action="store_true", help="also for a level already passed in this contest")
    x.set_defaults(func=_web_download)

    x = ws.add_parser("tour", parents=[pp], help="safe-click tabs/modals/menus/tooltips; levels/lN/UI-MAP.md + raw/tour/")
    x.add_argument("--level", type=int, default=None)
    x.add_argument("--max-clicks", type=int, default=60)
    x.set_defaults(func=_web_tour)

    x = ws.add_parser("submit", parents=[pp, lp], help="submit outputs (default: game's file input; --api: in-frame POST)")
    x.add_argument("level", type=int)
    x.add_argument("files", nargs="*")
    x.add_argument("--manifest", action="store_true", help="use levels/lN/submit/MANIFEST.json")
    x.add_argument("--file-id", default=None)
    x.add_argument("--api", action="store_true", help="POST /api/contestant/submit-N-ID via in-frame fetch")
    x.add_argument("--ui", action="store_true", help="(default) set_input_files on the game's file input")
    x.add_argument("--force", action="store_true", help="submit even if MANIFEST gate_pass is false")
    x.add_argument("--again", action="store_true", help="also upload files whose identical bytes were already accepted")
    x.add_argument("--timeout", type=float, default=90)
    x.set_defaults(func=_web_submit)

    ws.add_parser("game-info", parents=[pp], help="fetch /game/game-info, save it, emit game.info").set_defaults(func=_web_game_info)

    x = ws.add_parser("sandbox", parents=[pp], help="save level N sandbox HTML to levels/lN/raw/sandbox.html")
    x.add_argument("level", type=int)
    x.set_defaults(func=_web_sandbox)

    x = ws.add_parser("sandbox-render", help="render INPUT+SOLUTION in the level sandbox (own headless browser) → PNG")
    x.add_argument("level", type=int)
    x.add_argument("input")
    x.add_argument("solution")
    x.add_argument("--out", default=None, help="PNG path (default levels/lN/raw/sandbox-renders/<solution>-<ts>.png)")
    x.add_argument("--html", default=None, help="sandbox HTML (default levels/lN/raw/sandbox.html)")
    x.add_argument("--feedback", default=None, help='JSON, e.g. \'{"caseState":"WRONG_SOLUTION","message":"..."}\'')
    x.add_argument("--wait", type=float, default=2.0, help="seconds to let it render")
    x.add_argument("--width", type=int, default=900)
    x.set_defaults(func=_web_sandbox_render)
