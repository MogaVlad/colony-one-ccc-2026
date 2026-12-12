"""End-to-end test of the mock platform in headless Chromium. Plays all 4 levels through the UI with the
reference solutions, then probes the API directly.

Passes:
  files-mode url: Chromium started like the bridge does it (--remote-debugging-port in 9300-9399, temp
                  profile, connect_over_cdp), so site isolation is on and the game is a real OOPIF
  files-mode zip: Playwright's own chromium.launch() (pipe, no port; note it disables site isolation)
  variant v2, exploration mode (all levels as tabs), variant v3 (interactive level 3), scheduled start
Never uses port 9222 or the human's profile.

Run: .venv/bin/python -m mock.tests.e2e [--ports 8790] [--headed] [--keep]
Uses its own CCC_RUN_DIR in a temp dir, so it never touches run/ or a mock on the default ports.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import re
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="mock-e2e-"))
os.environ["CCC_RUN_DIR"] = str(TMP / "run")
os.environ["CCC_LEVELS_DIR"] = str(TMP / "levels")

from mock import levels as lv  # noqa: E402
from mock import server  # noqa: E402

SOL = Path(__file__).resolve().parent.parent / "solutions"
ROOT = Path(__file__).resolve().parent.parent.parent
SLUG = "mock-e2e-contest"
FAILS: list[str] = []


def check(cond, what: str) -> None:
    print(("PASS " if cond else "FAIL ") + what, flush=True)
    if not cond:
        FAILS.append(what)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http(url: str, headers: dict | None = None, data: bytes | None = None, ctype: str | None = None,
         method: str | None = None):
    """One request, redirects not followed -> (status, body, headers)."""
    req = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
    if ctype:
        req.add_header("Content-Type", ctype)
    try:
        with _OPENER.open(req, timeout=10) as r:
            return r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), dict(e.headers)


def start_server(base: int, files_mode: str, cooldown: float, start_in: float | None = None,
                 variant: str | None = None, mode: str | None = None):
    stop, ready = threading.Event(), threading.Event()
    t = threading.Thread(target=server.serve, kwargs=dict(seed=7, portal_port=base, game_port=base + 1,
                                                          files_port=base + 2, files_mode=files_mode,
                                                          cooldown=cooldown, slug=SLUG, ready=ready, stop=stop,
                                                          start_in=start_in, variant=variant, mode=mode),
                         daemon=True)
    t.start()
    if not ready.wait(10):
        raise SystemExit(f"mock server did not start on ports {base}-{base + 2} (in use?)")
    return stop, t


def api_checks(base: int, token: str) -> None:
    game = f"http://localhost:{base + 1}"
    good = {"Authorization": token, "X-CCC-SLUG": SLUG, "Referer": game + "/"}
    s, b, _ = http(game + "/api/contestant/contestant-info")
    check(s == 403 and json.loads(b) == server.FORBIDDEN, "direct API call without headers -> 403")
    s, _, _ = http(game + "/api/contestant/contestant-info", {**good, "Referer": "http://evil.example/"})
    check(s == 403, "API call with a foreign Referer -> 403")
    s, _, _ = http(game + "/api/contestant/contestant-info", {**good, "Authorization": "nope"})
    check(s == 403, "API call with a bad token -> 403")
    s, _, _ = http(game + "/api/contestant/contestant-info", {k: v for k, v in good.items() if k != "Referer"})
    check(s == 403, "API call without Referer -> 403")
    s, b, _ = http(game + "/api/contestant/contestant-info", good)
    check(s == 200 and "gameScore" in json.loads(b)["score"], "API call with token, slug and Referer -> 200")
    s, b, _ = http(game + "/api/contestant/level/2/files", good)
    check(s == 403, "level 2 files locked before level 1 is passed")
    s, b, _ = http(game + "/api/contestant/level/1/files", good)
    url = json.loads(b)["url"]
    check(s == 200 and url.startswith(f"http://127.0.0.1:{base + 2}/"), "files endpoint returns a signed {url}")
    s, b, h = http(url)
    check(s == 200 and zipfile.is_zipfile(io.BytesIO(b)) and not any(k.lower().startswith("access-control-") for k in h)
          and h.get("Content-Disposition") == 'attachment; filename="level-1.zip"',
          "signed URL serves the ZIP as an attachment, with no CORS headers")
    s, _, h = http(url, {"Origin": game, "Access-Control-Request-Method": "GET"}, method="OPTIONS")
    check(s == 403 and not any(k.lower().startswith("access-control-") for k in h),
          "CORS preflight on the files host -> 403, no Access-Control-* headers")
    s, _, _ = http(url.replace("sig=", "sig=0"))
    check(s == 403, "tampered signed URL -> 403")
    s, b, _ = http(game + "/api/contestant/level/1/input/1-a", good)
    s2, b2, _ = http(json.loads(b)["url"])
    check(s == 200 and b2.decode().startswith("station,"), "input/{fileId} -> {url} -> input text")
    s, b, _ = http(game + "/api/contestant/level/1/sandbox", good)
    check(s == 404, "no sandbox for level 1")
    s, _, _ = http(game + "/api/contestant/level/3/state", good)
    s2, _, _ = http(game + "/api/contestant/level/3/action", good, b'{"move": "N"}', "application/json")
    check(s == 404 and s2 == 404, "v1: no interactive endpoints (level/3/state, level/3/action -> 404)")
    boundary = "XyZ"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"solution\"; filename=\"x.txt\"\r\n"
            f"Content-Type: text/plain\r\n\r\n1 2 3\r\n--{boundary}--\r\n").encode()
    ct = f"multipart/form-data; boundary={boundary}"
    s1, b1, _ = http(game + "/api/contestant/submit-1-0-example", good, body, ct)
    s2, b2, h2 = http(game + "/api/contestant/submit-1-0-example", good, body, ct)
    v = json.loads(b1)
    check(s1 == 200 and v["cooldownSec"] == 4 and v["evaluation"]["isCorrect"] is False
          and v["evaluation"]["cases"][0]["startLineNumber"] == 0 and "state" in v["score"],
          f"API submit verdict shape ({v['evaluation']['fileMessage']})")
    check(s2 == 429 and json.loads(b2)["cooldownSec"] >= 1, "resubmit within cooldown -> 429 {cooldownSec}")
    big = b"x" * (51 * 1024 * 1024)
    s, b, _ = http(game + "/api/contestant/submit-1-1-a", good, big, ct)
    check(s == 413 and json.loads(b)["maxSizeMb"] == 50, "upload above 50 MB -> 413 {maxSizeMb}")
    s, b, _ = http(game + "/game/game-info", good)
    gi = json.loads(b)
    check(gi["levelsInfo"]["count"] == 4 and gi["levelsInfo"]["levels"][1]["optimization"]
          and gi["levelsInfo"]["levels"][2]["sandbox"], "game-info levelsInfo (L2 optimization, L3 sandbox)")
    subprocess.run([sys.executable, "-m", "harness.cli", "mock", "expire-session"], cwd=ROOT, capture_output=True)
    s, b, _ = http(game + "/api/contestant/contestant-info", good)
    check(s == 401 and json.loads(b)["status"] == 401, "game API with a token whose session expired -> 401")


def solve_all(levels_dir: Path, n: int, variant: str = "v1") -> list[Path]:
    out = []
    ind = levels_dir / f"l{n}" / "in"
    g = lv.game(variant)
    for fid in g.input_files(n):
        r = subprocess.run([sys.executable, str(SOL / g.solver(n)), str(ind / lv.in_name(n, fid))],
                           capture_output=True, text=True, check=True)
        p = levels_dir / f"l{n}" / "out" / lv.out_name(n, fid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(r.stdout)
        out.append(p)
    return out


def free_port(lo: int = 9300, hi: int = 9400) -> int:
    import socket
    for port in range(lo, hi):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("no free port in 9300-9399")


def launch_cdp_chrome(p, headed: bool):
    """A plain Chromium with a debugging port (like `./ccc browser start`), then connect_over_cdp."""
    port = free_port()
    args = [p.chromium.executable_path, f"--remote-debugging-port={port}", f"--user-data-dir={TMP / 'profile'}",
            "--no-first-run", "--no-default-browser-check", "about:blank"]
    if not headed:
        args.insert(1, "--headless=new")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1).read()
            break
        except OSError:
            time.sleep(0.1)
    print(f"chromium pid {proc.pid} on CDP port {port}")
    return proc, p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")


def login(page, back_path: str) -> None:
    """Sign in on /login (any credentials) and wait to be sent back to back_path."""
    from urllib.parse import urlsplit
    page.locator("#signinUsername").fill("test")
    page.locator("#signinPassword").fill("test")
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(lambda u: urlsplit(u).path == back_path)
    page.wait_for_load_state()
    check(True, f"login with test/test returns to {back_path}")


def expire_and_relogin(page, game, portal: str) -> None:
    """`mock expire-session` -> game API 401 + current-user 401 -> re-login + reload -> game works again."""
    from playwright.sync_api import expect
    cp = subprocess.run([sys.executable, "-m", "harness.cli", "mock", "expire-session"], cwd=ROOT,
                        capture_output=True, text=True)
    check(cp.returncode == 0 and "invalidated" in cp.stdout, f"mock expire-session: {cp.stdout.strip()}")
    game.locator("#download").click()  # any game API call
    expect(game.locator("#game-expired")).to_be_visible(timeout=10000)
    check(True, "after expire-session the game API answers 401 (game shows 'Session expired')")
    st = page.evaluate("fetch('/api/auth/current-user').then(r => r.status)")
    check(st == 401, "after expire-session GET /api/auth/current-user -> 401")
    page.reload()
    check("/login?returnUrl=" in page.url, "reloading the game page while logged out -> /login")
    login(page, f"/contests/{SLUG}/game")
    expect(game.locator("#app")).to_be_visible(timeout=10000)
    expect(game.locator("#game-expired")).to_be_hidden()
    expect(game.locator("#level-title")).to_contain_text("Level 2", timeout=10000)
    check(True, "after re-login + reload the game authenticates again (fresh token, progress kept)")


def danger_clicks() -> int:
    st = json.loads((TMP / "run" / "mock-state.json").read_text())
    return (st.get("danger") or {}).get("resetLevelClicks", 0)


def tour_checks(page, game, game_origin: str, n: int, tag: str = "", variant: str = "v1") -> None:
    """The UI-tour targets of level n: Hints tab (rendered on click only), Rules modal (Escape / X), title tooltip."""
    from playwright.sync_api import expect
    frame = next(f for f in page.frames if f.url.startswith(game_origin) and not f.is_detached())
    g = lv.game(variant)
    hint, rules, tip = g.hint(n), g.rules(n), g.tip(n)
    sections = game.locator("#panel-tabs").get_by_role("tab")
    check(sections.count() == 2 and game.get_by_role("tab", name="Overview").get_attribute("aria-selected") == "true"
          and game.locator("#hints-panel").count() == 0 and hint not in frame.content(),
          f"{tag}L{n}: tabs Overview (selected) + Hints; the hint is nowhere in the DOM before the click")
    game.get_by_role("tab", name="Hints").click()
    expect(game.locator("#hints-panel")).to_contain_text(hint, timeout=5000)
    check(game.get_by_role("tab", name="Hints").get_attribute("aria-selected") == "true"
          and game.locator("#field-note").is_hidden(), f"{tag}L{n}: clicking Hints renders the hint ({hint[:40]}…)")
    game.get_by_role("tab", name="Overview").click()
    check(game.locator("#hints-panel").count() == 0 and game.locator("#field-note").is_visible(),
          f"{tag}L{n}: Overview again removes the hint from the DOM")
    check(game.locator("#level-title").get_attribute("title") == tip, f"{tag}L{n}: level title tooltip ({tip[:40]}…)")
    game.get_by_role("button", name="Rules", exact=True).click()
    dlg = game.get_by_role("dialog", name=f"Rules · Level {n}")
    expect(dlg).to_contain_text(rules, timeout=5000)
    if n == 1:
        game.locator("body").press("Escape")
        expect(dlg).to_have_count(0)
        check(True, f"{tag}L{n}: Rules opens a modal with the rule text; Escape closes it")
    else:
        dlg.get_by_role("button", name="Close").click()
        expect(dlg).to_have_count(0)
        check(True, f"{tag}L{n}: Rules modal ({rules[:40]}…); the X button closes it")
    check(game.get_by_role("button", name="Reset level", exact=True).is_visible(), f"{tag}L{n}: 'Reset level' is there")


def play(base: int, headed: bool, files_mode: str) -> None:
    from playwright.sync_api import expect, sync_playwright

    portal = f"http://127.0.0.1:{base}"
    levels_dir = TMP / f"levels-{files_mode}"
    proc = None
    with sync_playwright() as p:
        if files_mode == "url":
            proc, browser = launch_cdp_chrome(p, headed)
        else:
            browser = p.chromium.launch(headless=not headed)
        ctx = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 1000})
        page = ctx.new_page()
        tokens = []
        page.on("request", lambda r: tokens.append(r.headers.get("authorization"))
                if r.url.startswith(f"http://localhost:{base + 1}/api/") and r.headers.get("authorization") else None)

        if files_mode == "url":  # training flow: login, mode card + START GAME -> /contests/<slug>/game
            page.goto(f"{portal}/challenges/weather-watch")
            check("/login?returnUrl=" in page.url, "logged out: training page redirects to /login")
            page.get_by_role("dialog", name="Cookie consent").get_by_role("button", name="Block third-party cookies").click()
            login(page, f"/challenges/weather-watch")
            cookies = {c["name"]: c for c in ctx.cookies(portal)}
            check(cookies["SESSION"]["httpOnly"] and cookies["SESSION"]["expires"] == -1
                  and not cookies["XSRF-TOKEN"]["httpOnly"] and cookies["XSRF-TOKEN"]["expires"] == -1,
                  "SESSION (httpOnly, session-only) and XSRF-TOKEN (readable, session-only) cookies")
            page.locator(".mode-card", has_text="Challenge").click()
            page.get_by_role("button", name="START GAME").click()
            page.wait_for_url(f"**/contests/{SLUG}/game")
            check(True, "training page: mode card + START GAME navigates to the game page")
        else:
            page.goto(portal + "/")
            check(f"/login?returnUrl=/contests/{SLUG}/game" in page.url,
                  "portal / -> /contests/<slug>/game -> /login when logged out")
            banner = page.get_by_role("dialog", name="Cookie consent")
            check(banner.is_visible(), "cookie banner shown on first visit")
            banner.get_by_role("button", name="Block third-party cookies").click()
            check(banner.count() == 0, "cookie banner dismissed")
            login(page, f"/contests/{SLUG}/game")

        iframe = page.locator('iframe[title="Game Visualizer"]')
        check(iframe.get_attribute("sandbox") == server.SANDBOX and iframe.get_attribute("allow") == server.ALLOW,
              "iframe has the real sandbox/allow attributes")
        game = page.frame_locator('iframe[title="Game Visualizer"]')
        expect(game.locator("#app")).to_be_visible(timeout=10000)
        check(True, "game iframe authenticated via ccc:auth-ready / ccc:auth-token")
        frame = next(f for f in page.frames if f.url.startswith(f"http://localhost:{base + 1}"))
        check(frame.evaluate("window.parent !== window"), "game is a cross-origin child frame")
        if proc:
            cdp = browser.new_browser_cdp_session()
            targets = cdp.send("Target.getTargets")["targetInfos"]
            check(any(t["type"] == "iframe" and t["url"].startswith(f"http://localhost:{base + 1}")
                      for t in targets), "game iframe is an out-of-process frame (CDP target type iframe)")
        dlg = game.get_by_role("dialog", name="How to Play")
        check(dlg.is_visible(), "How to Play modal on first load")
        dlg.get_by_role("button", name="Close").click()
        expect(dlg).to_be_hidden()
        check(True, "How to Play modal closed")
        check("Field note" in game.locator("#field-note").inner_text(), "DOM-only field note present")
        check(bool(tokens), "game API requests carry Authorization")
        res = frame.evaluate("""async ([tok, slug, path]) => {
            const j = await (await fetch(path, {headers: {Authorization: tok, 'X-CCC-SLUG': slug}})).json();
            try { await fetch(j.url); return 'fetched'; } catch (e) { return 'blocked: ' + e.message; } }""",
                             [next(t for t in tokens if t), SLUG, "/api/contestant/level/1/input/1-a"])
        check(res.startswith("blocked"), f"in-frame fetch() of a signed files URL fails, no CORS ({res})")
        tabs = game.locator("#tabs").get_by_role("tab")
        check(tabs.count() == 1 and tabs.first.inner_text() == "Level 1"
              and tabs.first.get_attribute("aria-selected") == "true", "challenge start: one tab, 'Level 1', selected")

        for n in range(1, lv.LEVEL_COUNT + 1):
            expect(game.locator("#level-title")).to_contain_text(f"Level {n}", timeout=10000)
            label = game.locator("#download .header-btn-label")
            dl_buttons = game.get_by_role("button", name=re.compile(r"Download Level"))
            if n <= 2:
                tour_checks(page, game, f"http://localhost:{base + 1}", n, f"{files_mode}: ")
                if n == 1:  # leave Hints open: selecting another level must bring Overview back
                    game.get_by_role("tab", name="Hints").click()
                    expect(game.locator("#hints-panel")).to_be_visible()
                else:
                    check(True, "switching to another level brought the panel back to Overview")
            check(label.inner_text() == f"Download Level {n}" and dl_buttons.count() == 1
                  and game.locator("#download").get_attribute("data-level") == str(n)
                  and game.get_by_role("tab", name=f"Level {n}", exact=True).get_attribute("aria-selected") == "true",
                  f"L{n}: tab 'Level {n}' selected, exactly one 'Download Level {n}' button")
            with page.expect_download() as dl:
                game.locator("#download").click()
            d = dl.value
            dest = levels_dir / f"l{n}" / "raw" / d.suggested_filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            d.save_as(dest)
            names = zipfile.ZipFile(dest).namelist()
            want = {lv.in_name(n, f) for f in lv.INPUT_FILES[n]} | {f"level-{n}.pdf", lv.out_name(n, "0-example")}
            check(d.suggested_filename == f"level-{n}.zip" and want <= set(names),
                  f"L{n}: browser download level-{n}.zip with {len(names)} files")
            zipfile.ZipFile(dest).extractall(levels_dir / f"l{n}" / "in")

            if n == 1:  # a wrong answer first: verdict shows per-case messages
                bad = levels_dir / "l1" / "out" / "out_level-1_1-a.txt"
                bad.parent.mkdir(parents=True, exist_ok=True)
                bad.write_text(" ".join(reversed(lv.level(7, 1).truth["1-a"])) + "\n")
                game.locator("input[type=file]").set_input_files(str(bad))
                v = game.locator('.verdict[data-file-id="1-a"]').first
                expect(v).to_contain_text("Incorrect", timeout=10000)
                check("positions correct" in v.inner_text() and "WRONG_SOLUTION" in v.inner_text(),
                      "L1: wrong answer -> Incorrect verdict with case message")
                expect(game.locator("#cooldown")).to_contain_text("COOLDOWN")
                check(True, "cooldown banner shown")
                time.sleep(1.2)  # e2e runs with a 1 s cooldown

            if n == 3:
                sb = game.locator(".sandbox-frame")
                expect(sb).to_be_visible()
                check(sb.get_attribute("src").startswith("blob:"), "L3: sandbox iframe shown from a blob: URL")

            files = solve_all(levels_dir, n)
            inputs = game.locator("input[type=file]")
            check(inputs.count() == 1 and inputs.get_attribute("multiple") is not None,
                  f"L{n}: exactly one input[type=file][multiple]")
            inputs.set_input_files([str(f) for f in files])
            if n < lv.LEVEL_COUNT:  # a new tab appears; the selected tab (and its download button) stays
                expect(game.get_by_role("tab", name=f"Level {n + 1}", exact=True)).to_be_visible(timeout=20000)
                check("unlocked" in game.locator("#banner").inner_text(), f"L{n} passed -> Level {n + 1} unlocked")
                check(game.get_by_role("tab", name=f"Level {n}", exact=True).get_attribute("aria-selected") == "true"
                      and game.locator("#download").inner_text() == f"Download Level {n}",
                      f"L{n} passed: tab 'Level {n}' stays selected, the button still says 'Download Level {n}'")
            for fid in lv.INPUT_FILES[n]:
                row = game.locator(f'.file-row[data-file-id="{fid}"] .file-status')
                expect(row).to_have_text("Correct", timeout=20000)
            check(True, f"L{n}: all {len(files)} files auto-assigned, auto-submitted, Correct")
            if n == 2:
                txt = game.locator(".verdict").first.inner_text()
                check("score" in txt, "L2: optimization verdict shows optimizationScore")
            if n == 3:
                sbf = game.frame_locator(".sandbox-frame")
                game.locator("#sb-file").select_option("2-b")
                expect(sbf.locator("[data-ccc-solution]")).not_to_have_value("", timeout=10000)
                check(True, "L3: sandbox received {solution} for the selected file")
            if n == 1 and files_mode == "url":
                expire_and_relogin(page, game, portal)
            if n < lv.LEVEL_COUNT:
                old = game.locator("#download").element_handle()
                game.get_by_role("tab", name=f"Level {n + 1}", exact=True).click()
                expect(game.locator("#download")).to_have_text(f"Download Level {n + 1}")
                if n == 2:
                    check(not old.evaluate("e => e.isConnected"),
                          "selecting another tab rebuilds the download button (old element handle is stale)")
            else:
                expect(game.locator("#banner")).to_contain_text("All levels completed", timeout=10000)
                check(True, "L4 passed -> all levels completed")
            time.sleep(0.2)

        check(game.locator("#feed li").count() >= 10, "team submissions feed lists submissions")
        expect(page.locator("#score")).to_contain_text("4 levels passed", timeout=10000)
        check(True, "portal score updated over SSE")
        game.locator("#lb-toggle").click()
        expect(game.locator("#leaderboard")).to_contain_text("mock-team")
        check(True, "leaderboard Show works")
        check(danger_clicks() == 0, f"{files_mode}: the whole play never clicked 'Reset level' (danger counter 0)")
        if files_mode == "url":
            api_tok = next(t for t in tokens if t)
            server_check_base[0] = (base, api_tok)
        page.screenshot(path=str(TMP / f"final-{files_mode}.png"), full_page=True)
        browser.close()
    if proc:
        proc.terminate()
        proc.wait(10)


server_check_base: list = [None]


def play_v2(base: int, headed: bool) -> None:
    """Variant v2 breaks the engine adapter on purpose: check every change, then pass level 1 through the UI."""
    from playwright.sync_api import expect, sync_playwright
    portal, game_o = f"http://127.0.0.1:{base}", f"http://localhost:{base + 1}"
    tok = issue_token(base)
    good = {"Authorization": tok, "X-CCC-SLUG": SLUG, "Referer": game_o + "/"}
    s, _, _ = http(game_o + "/api/contestant/level/1/files", good)
    check(s == 404, "v2: old files endpoint /api/contestant/level/1/files -> 404")
    s, b, _ = http(game_o + "/api/v2/stages/1/bundle", good)
    check(s == 200 and json.loads(b)["href"].startswith(f"http://127.0.0.1:{base + 2}/"),
          "v2: /api/v2/stages/1/bundle -> {href}")
    levels_dir = TMP / "levels-v2"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        ctx = browser.new_context(accept_downloads=True)
        page = ctx.new_page()
        submits = []
        page.on("response", lambda r: submits.append(r) if "/api/contestant/submit-" in r.url else None)
        page.goto(f"{portal}/contests/{SLUG}/game")
        page.get_by_role("button", name="Block third-party cookies").click()
        login(page, f"/contests/{SLUG}/game")
        game = page.frame_locator('iframe[title="Game Visualizer"]')
        dlg = game.get_by_role("dialog", name="Before you start")
        expect(dlg).to_be_visible(timeout=10000)
        check(dlg.get_by_role("button", name="Close").count() == 0, "v2: modal renamed ('Before you start', no Close)")
        dlg.get_by_role("button", name="Let's go").click()
        expect(dlg).to_be_hidden()
        tour_checks(page, game, game_o, 1, "v2: ")
        check(game.locator("#download, .header-btn-label, #dropzone, #drop-input").count() == 0
              and game.locator(".level-tab", has_text="Stage 1").count() == 1,
              "v2: no #download / .header-btn-label / drop zone; tabs say 'Stage N'")
        with page.expect_download() as dl:
            game.get_by_role("button", name="Get ZIP for stage 1").click()
        dest = levels_dir / "l1" / "raw" / dl.value.suggested_filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dl.value.save_as(dest)
        check(dl.value.suggested_filename == "level-1.zip" and zipfile.is_zipfile(dest),
              "v2: 'Get ZIP for stage 1' -> browser download level-1.zip")
        zipfile.ZipFile(dest).extractall(levels_dir / "l1" / "in")
        inputs = game.locator("input[type=file]")
        check(inputs.count() == len(lv.INPUT_FILES[1]) and game.locator("input[type=file][multiple]").count() == 0
              and game.locator("details#answers").get_attribute("open") is None,
              "v2: one single-file input per file, inside a closed <details>")
        for f in solve_all(levels_dir, 1):
            fid = f.name.split("_", 2)[2][:-4]
            game.locator(f'.answer-slot[data-slot="{fid}"] input[type=file]').set_input_files(str(f))
        time.sleep(0.5)
        check(not submits, "v2: choosing files does not auto-submit")
        game.locator("#answers summary").click()
        for fid in lv.INPUT_FILES[1]:
            game.locator(f'.answer-slot[data-slot="{fid}"]').get_by_role("button", name="Evaluate").click()
        expect(game.locator(".level-tab", has_text="Stage 2")).to_be_visible(timeout=20000)
        check("Stage 1 cleared" in game.locator("#banner").inner_text()
              and game.locator("#fetch-pack").inner_text() == "Get ZIP for stage 1",
              "v2: all Evaluate clicks -> stage 2 open, stage 1 stays selected")
        game.locator(".level-tab", has_text="Stage 1").click()
        for fid in lv.INPUT_FILES[1]:
            expect(game.locator(f'.answer-slot[data-slot="{fid}"] .slot-state')).to_have_text("Accepted")
        txt = game.locator("#results").inner_text()
        check("Correct ordering." in txt and "Accepted" in txt, "v2: verdicts rendered in the DOM (#results .result)")
        bodies = [r.text() for r in submits]
        check(len(submits) == 4 and all(r.headers.get("content-type", "").startswith("text/html") for r in submits)
              and not any("evaluation" in b or "isCorrect" in b for b in bodies),
              "v2: submit responses are HTML with no evaluation JSON")
        cp = subprocess.run([sys.executable, "-m", "harness.cli", "mock", "variant", "v1"], cwd=ROOT,
                            capture_output=True, text=True)
        page.reload()
        expect(game.locator("#download .header-btn-label")).to_have_text("Download Level 2", timeout=10000)
        check(cp.returncode == 0, "`mock variant v1` on a running mock: reload shows the v1 UI again")
        browser.close()


def _hunt_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("hunt_ref", SOL / "hunt.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def hunt_api_checks(base: int) -> None:
    """v3 level 3 over the API: locked, state, 400/429/409, budget, file answers (unproven, wrong, proven)."""
    hunt = _hunt_module()
    game = f"http://localhost:{base + 1}"
    tok = issue_token(base)
    good = {"Authorization": tok, "X-CCC-SLUG": SLUG, "Referer": game + "/"}
    js = "application/json"
    act = lambda move: http(game + "/api/contestant/level/3/action", good, json.dumps({"move": move}).encode(), js)
    s, b, _ = http(game + "/game/game-info", good)
    gi = json.loads(b)
    l3 = gi["levelsInfo"]["levels"][2]
    check(gi["versions"]["game"]["version"] == "3.0.0-mock-v3" and l3["sandbox"] and not l3["optimization"]
          and l3["inputFiles"] == ["0-example", "1-world"], "v3 game-info: level 3 sandbox:true, files 0-example + 1-world")
    s, _, _ = http(game + "/api/contestant/level/3/state", good)
    check(s == 403, "v3: level 3 state locked before level 2 is passed")
    subprocess.run([sys.executable, "-m", "harness.cli", "mock", "unlock", "3"], cwd=ROOT, capture_output=True)
    s, b, _ = http(game + "/api/contestant/level/3/state", good)
    st = json.loads(b)
    w = lv.hunt_world(7)
    check(s == 200 and st["status"] == "PLAYING" and st["maxActions"] == st["actionsLeft"] == 30
          and st["map"] == w.rows() and (st["x"], st["y"]) == w.start and "treasure" not in b.decode()
          and "T" not in "".join(st["map"]), "v3: GET level/3/state -> PLAYING at the start, map, 30 actions, no logger")
    s, b, _ = http(game + "/api/contestant/level/3/files", good)
    s2, zb, _ = http(json.loads(b)["url"])
    names = set(zipfile.ZipFile(io.BytesIO(zb)).namelist())
    pdf_text = ""
    import pymupdf
    with pymupdf.open(stream=zipfile.ZipFile(io.BytesIO(zb)).read("level-3.pdf")) as d:
        pdf_text = "".join(pg.get_text() for pg in d)
    check(names == {"in_level-3_0-example.txt", "in_level-3_1-world.txt", "out_level-3_0-example.txt",
                    "level-3.pdf", "visualizer.html"} and "Probe" in pdf_text and "max_actions" in pdf_text,
          f"v3: level-3.zip has the world, example, rules PDF and sandbox, no answer ({len(names)} files)")
    s, b, _ = act("jump")
    check(s == 400, "v3: unknown move -> 400")
    s1, b1, _ = act("probe")
    s2, b2, h2 = act("E")
    check(s1 == 200 and json.loads(b1)["last"]["result"] in ("probe", "found") and s2 == 429
          and json.loads(b2)["cooldownMs"] > 0, "v3: two actions within 0.3 s -> 429 {cooldownMs}")
    time.sleep(0.35)
    boundary = "XyZ"
    def submit(text):
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"solution\"; filename=\"o.txt\"\r\n"
                f"Content-Type: text/plain\r\n\r\n{text}\r\n--{boundary}--\r\n").encode()
        s, b, _ = http(game + "/api/contestant/submit-3-1-world", good, body, f"multipart/form-data; boundary={boundary}")
        time.sleep(1.05)  # file cooldown 1 s in the e2e
        return s, json.loads(b)
    s, v = submit("0 0")
    check(s == 200 and not v["evaluation"]["isCorrect"] and "Not proven" in v["evaluation"]["fileMessage"],
          f"v3: answer file before the probes prove it -> {v['evaluation']['fileMessage']}")
    last = None
    for _ in range(40):  # burn the budget: walk into the map edge / probe
        time.sleep(0.32)
        s, b, _ = act("N")
        if s != 200:
            break
        last = json.loads(b)
    check(last and last["status"] == "OUT_OF_ACTIONS" and last["actionsLeft"] == 0 and s == 409,
          "v3: budget used up -> OUT_OF_ACTIONS, next action -> 409")
    time.sleep(0.32)
    s, b, _ = http(game + "/api/contestant/level/3/reset", good, b"{}", js)
    st = json.loads(b)
    check(s == 200 and st["episode"] == 2 and st["status"] == "PLAYING" and st["actionsUsed"] == 0,
          "v3: POST level/3/reset -> episode 2, PLAYING, actions reset")
    # probe until exactly one cell fits, without walking onto it; then answer by file
    world = hunt.parse_world(lv.hunt_world(7).text())
    pl = hunt.Planner(world)
    cands, pos, probes = pl.cells, (st["x"], st["y"]), []
    while len(cands) > 1:
        q = pl.next_spot(pos, cands, {(x, y) for x, y, _ in probes})
        for m in pl.path(pos, q) + ["probe"]:
            time.sleep(0.32)
            s, b, _ = act(m)
            st = json.loads(b)
            pos = (st["x"], st["y"])
        probes.append((pos[0], pos[1], st["last"]["distance"]))
        cands = pl.fits(cands, [probes[-1]])
    tx, ty = cands[0]
    if st["status"] == "PLAYING":
        wrong = next(c for c in pl.cells if c != (tx, ty))
        s, v = submit(f"{wrong[0]} {wrong[1]}")
        check(not v["evaluation"]["isCorrect"] and "Nothing at" in v["evaluation"]["fileMessage"],
              "v3: proven, but a wrong cell -> 'Nothing at (x, y).'")
        s, v = submit(f"{tx} {ty}")
        check(v["evaluation"]["isCorrect"] and v["score"]["state"]["level3"].get("passedAt")
              and v["score"]["gameScore"]["level"] == 4,
              f"v3: answer file 'x y' once the probes prove it -> correct, level 3 passed ({len(probes)} probes)")
    else:
        check(st["status"] == "FOUND", "v3: the probe run found the logger directly")


def play_v3(base: int, headed: bool) -> None:
    """v3 through the UI: the plateau (canvas + DOM grid), playing with the buttons via the reference planner,
    auto-pass on the found logger, the sandbox, then level 4 (v1's level 3)."""
    from playwright.sync_api import expect, sync_playwright
    hunt = _hunt_module()
    portal = f"http://127.0.0.1:{base}"
    levels_dir = TMP / "levels-v3"
    for args in (["reset"], ["unlock", "3"]):
        subprocess.run([sys.executable, "-m", "harness.cli", "mock", *args], cwd=ROOT, capture_output=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        page = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 1400}).new_page()
        page.goto(f"{portal}/contests/{SLUG}/game")
        page.get_by_role("button", name="Block third-party cookies").click()
        login(page, f"/contests/{SLUG}/game")
        game = page.frame_locator('iframe[title="Game Visualizer"]')
        game.get_by_role("dialog", name="How to Play").get_by_role("button", name="Close").click()
        expect(game.locator("#level-title")).to_have_text("Level 3 · The Lost Logger", timeout=10000)
        status = game.locator("#hunt-status")
        expect(status).to_contain_text("0/30 actions")
        check(game.locator("#hunt-grid td").count() == 96 and game.locator("#hunt-canvas").is_visible()
              and all(game.get_by_role("button", name=b, exact=True).is_enabled()
                      for b in ("North", "South", "East", "West", "Probe")),
              "v3 UI: level 3 shows the plateau (canvas + 12x8 DOM grid) and North/South/East/West/Probe")
        with page.expect_download() as dl:
            game.locator("#download").click()
        dest = levels_dir / "l3" / "raw" / "level-3.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dl.value.save_as(dest)
        zipfile.ZipFile(dest).extractall(levels_dir / "l3" / "in")
        world = hunt.parse_world((levels_dir / "l3" / "in" / "in_level-3_1-world.txt").read_text())
        names = {"N": "North", "S": "South", "E": "East", "W": "West", "probe": "Probe"}

        def ui_state() -> dict:
            txt = status.inner_text()
            m = re.search(r"Trip (\d+) · at \((\d+), (\d+)\) · (\d+)/(\d+) actions · (.*)", txt)
            stat = {"searching": "PLAYING", "logger recovered": "FOUND"}.get(m.group(6), "OUT_OF_ACTIONS")
            st = {"x": int(m.group(2)), "y": int(m.group(3)), "status": stat, "used": int(m.group(4)),
                  "actionsLeft": int(m.group(5)) - int(m.group(4)), "probes": [], "last": None, "found": None}
            first = game.locator("#hunt-log li").first
            line = first.inner_text() if game.locator("#hunt-log li").count() else ""
            if line.startswith("Probe at"):
                st["last"] = {"distance": 0 if "here" in line else int(line.rsplit(" ", 1)[1])}
            if stat == "FOUND":
                st["found"] = {"x": st["x"], "y": st["y"]}
            return st

        def ui_act(move):
            if move is None:
                return ui_state()
            used = ui_state()["used"]
            btn = game.get_by_role("button", name=names[move], exact=True)
            expect(btn).to_be_enabled(timeout=5000)
            btn.click()
            expect(status).to_contain_text(f"{used + 1}/30 actions", timeout=5000)
            return ui_state()

        cell = hunt.play(world, ui_act)
        expect(game.locator("#banner")).to_have_text("Level 3 passed! Level 4 unlocked.", timeout=10000)
        found = game.locator("#hunt-grid td.found")
        check(cell is not None and found.count() == 1 and "logger recovered" in status.inner_text()
              and (int(found.get_attribute("data-x")), int(found.get_attribute("data-y"))) == tuple(cell),
              f"v3 UI: played with the buttons ({ui_state()['used']} actions) -> logger found at {cell}, "
              "level 3 passed automatically")
        check(game.get_by_role("tab", name="Level 3", exact=True).get_attribute("aria-selected") == "true"
              and game.get_by_role("tab", name="Level 4", exact=True).is_visible()
              and game.get_by_role("button", name="Probe", exact=True).is_disabled(),
              "v3 UI: Level 4 tab appears, Level 3 stays selected, actions disabled after FOUND")
        check("1-world Correct" in game.locator("#feed").inner_text(), "v3 UI: the find shows in the team feed")
        game.locator("#sb-file").select_option("1-world")
        sbf = game.frame_locator(".sandbox-frame")
        expect(sbf.locator("[data-ccc-input]")).to_have_value(re.compile("^# Weather Watch"), timeout=10000)
        expect(sbf.locator("#stats")).to_contain_text("fit", timeout=5000)
        check(sbf.locator("#grid td").count() == 96 and "probe" in sbf.locator("[data-ccc-solution]").input_value(),
              "v3 UI: the sandbox shows the world and the trip (plan with readings, fitting cells)")
        game.locator("#hunt-reset").click()
        expect(status).to_contain_text("Trip 2 · at", timeout=5000)
        check("0/30 actions" in status.inner_text(), "v3 UI: 'New trip' starts episode 2")
        game.get_by_role("tab", name="Level 4", exact=True).click()
        expect(game.locator("#level-title")).to_have_text("Level 4 · Station Climates")
        check(game.locator("#hunt").is_hidden(), "v3 UI: level 4 is v1's level 3 (no plateau)")
        with page.expect_download() as dl:
            game.locator("#download").click()
        dest = levels_dir / "l4" / "raw" / "level-4.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dl.value.save_as(dest)
        zipfile.ZipFile(dest).extractall(levels_dir / "l4" / "in")
        game.locator("input[type=file]").set_input_files([str(f) for f in solve_all(levels_dir, 4, "v3")])
        expect(game.locator("#banner")).to_contain_text("All levels completed", timeout=20000)
        check(True, "v3 UI: level 4 solved with mock/solutions/l3.py -> all levels completed")
        tour_checks(page, game, f"http://localhost:{base + 1}", 4, "v3: ", "v3")
        before = danger_clicks()
        game.get_by_role("tab", name="Level 3", exact=True).click()
        expect(game.locator("#hunt-status")).to_contain_text("Trip", timeout=5000)
        game.get_by_role("button", name="Reset level", exact=True).click()
        expect(game.locator("#banner")).to_have_text("Level 3 progress was reset.", timeout=5000)
        expect(game.locator("#tabs").get_by_role("tab")).to_have_count(3)
        expect(game.locator("#hunt-status")).to_contain_text("Trip 1 · at", timeout=5000)
        check(danger_clicks() == before + 1 and "0/30 actions" in game.locator("#hunt-status").inner_text(),
              "v3 challenge: 'Reset level' on level 3 relocks level 4 (tabs 1-3), resets the hunt, counts the click")
        browser.close()


def play_exploration(base: int, headed: bool) -> None:
    """Exploration mode (training card): every level is a tab from the start with Level 1 selected, and the
    'Download Level N' button only exists for the selected tab. Then `mock reset --mode challenge`."""
    from playwright.sync_api import expect, sync_playwright
    portal = f"http://127.0.0.1:{base}"
    levels_dir = TMP / "levels-explore"
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        page = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 1000}).new_page()
        page.goto(f"{portal}/challenges/weather-watch")
        page.get_by_role("button", name="Block third-party cookies").click()
        login(page, "/challenges/weather-watch")
        page.locator(".mode-card", has_text="Exploration").click()
        page.get_by_role("button", name="START GAME").click()
        page.wait_for_url(f"**/contests/{SLUG}/game")
        game = page.frame_locator('iframe[title="Game Visualizer"]')
        game.get_by_role("dialog", name="How to Play").get_by_role("button", name="Close").click()
        tabs = game.locator("#tabs").get_by_role("tab")
        expect(tabs).to_have_count(lv.LEVEL_COUNT, timeout=10000)
        check([tabs.nth(i).inner_text() for i in range(lv.LEVEL_COUNT)]
              == [f"Level {n}" for n in range(1, lv.LEVEL_COUNT + 1)], "exploration: every level is a tab from the start")
        check(game.get_by_role("tab", name="Level 1", exact=True).get_attribute("aria-selected") == "true"
              and game.locator("#download").inner_text() == "Download Level 1"
              and game.get_by_role("button", name="Download Level 4").count() == 0,
              "exploration: Level 1 selected; no 'Download Level 4' button until its tab is selected")
        for n in (4, 3):
            game.get_by_role("tab", name=f"Level {n}", exact=True).click()
            expect(game.locator("#download")).to_have_text(f"Download Level {n}")
            with page.expect_download() as dl:
                game.locator("#download").click()
            dest = levels_dir / f"l{n}" / "raw" / dl.value.suggested_filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            dl.value.save_as(dest)
            names = set(zipfile.ZipFile(dest).namelist())
            check(dl.value.suggested_filename == f"level-{n}.zip"
                  and {lv.in_name(n, f) for f in lv.INPUT_FILES[n]} <= names,
                  f"exploration: tab 'Level {n}' -> 'Download Level {n}' -> level-{n}.zip")
            zipfile.ZipFile(dest).extractall(levels_dir / f"l{n}" / "in")
        game.locator("input[type=file]").set_input_files([str(f) for f in solve_all(levels_dir, 3)])
        for fid in lv.INPUT_FILES[3]:
            expect(game.locator(f'.file-row[data-file-id="{fid}"] .file-status')).to_have_text("Correct", timeout=20000)
        expect(game.locator("#banner")).to_have_text("Level 3 passed.", timeout=10000)
        check(game.get_by_role("tab", name="Level 3", exact=True).get_attribute("aria-selected") == "true"
              and tabs.count() == lv.LEVEL_COUNT, "exploration: level 3 passed out of order, its tab stays selected")
        check(danger_clicks() == 0, "exploration: danger counter 0 before the click")
        game.get_by_role("button", name="Reset level", exact=True).click()
        expect(game.locator("#banner")).to_have_text("Level 3 progress was reset.", timeout=5000)
        st = json.loads((TMP / "run" / "mock-state.json").read_text())
        check(danger_clicks() == 1 and st["danger"]["clicks"][-1]["level"] == 3 and "3" not in st["levels"]
              and game.locator('.file-row[data-file-id="1-a"] .file-status').inner_text() == "Upload to evaluate"
              and tabs.count() == lv.LEVEL_COUNT,
              "exploration: 'Reset level' wipes level 3's progress and is counted in mock state (danger.resetLevelClicks)")
        st_out = subprocess.run([sys.executable, "-m", "harness.cli", "mock", "status"], cwd=ROOT, capture_output=True,
                                text=True).stdout
        check("'Reset level' clicked 1 time(s), levels [3]" in st_out, "`mock status` reports the danger clicks")
        cp = subprocess.run([sys.executable, "-m", "harness.cli", "mock", "reset", "--mode", "challenge"], cwd=ROOT,
                            capture_output=True, text=True)
        page.reload()
        expect(game.locator("#app")).to_be_visible(timeout=10000)
        check(cp.returncode == 0 and "mode challenge" in cp.stdout and tabs.count() == 1,
              "`mock reset --mode challenge` on a running mock: reload shows only the Level 1 tab")
        browser.close()


def schedule_checks(base: int, headed: bool, start_in: float) -> None:
    """Scheduled start: OPEN_REGISTRATION (no gameBaseUrl, no game token, countdown page) -> RUNNING on time."""
    from playwright.sync_api import expect, sync_playwright
    portal = f"http://127.0.0.1:{base}"
    t0 = time.time()
    s, b, _ = http(f"{portal}/api/contests/{SLUG}")
    c = json.loads(b)
    check(s == 200 and c["status"] == "OPEN_REGISTRATION" and c["gameBaseUrl"] == ""
          and c["startMs"] > time.time() * 1000, "before start: /api/contests/<slug> OPEN_REGISTRATION, gameBaseUrl ''")
    events = []

    def listen():
        with urllib.request.urlopen(f"{portal}/api/contests/status/stream", timeout=start_in + 10) as r:
            for line in r:
                if line.startswith(b"data:"):
                    events.append(json.loads(line[5:])["status"])
                    if events[-1] == "RUNNING":
                        return
    th = threading.Thread(target=listen, daemon=True)
    th.start()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        page = browser.new_context().new_page()
        page.goto(f"{portal}/contests/{SLUG}/game")
        page.get_by_role("button", name="Block third-party cookies").click()
        login(page, f"/contests/{SLUG}/game")
        check(page.locator("#contest-status").is_visible() and page.locator("iframe").count() == 0,
              "before start: game page shows the countdown, no game iframe")
        st = page.evaluate("""fetch('/api/game-token', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-XSRF-TOKEN': decodeURIComponent(document.cookie.match(/XSRF-TOKEN=([^;]*)/)[1])},
            body: JSON.stringify({contestSlug: '%s'})}).then(r => r.status)""" % SLUG)
        check(st == 403, "before start: POST /api/game-token -> 403")
        page.frame_locator('iframe[title="Game Visualizer"]').locator("#app").wait_for(timeout=(start_in + 15) * 1000)
        check(time.time() - t0 >= start_in - 0.5, f"at start the page switches to the game by itself "
                                                   f"({time.time() - t0:.1f}s after a {start_in:g}s schedule)")
        browser.close()
    th.join(5)
    check(events[:1] == ["OPEN_REGISTRATION"] and events[-1:] == ["RUNNING"],
          f"status SSE pushed the transition {events}")
    s, b, _ = http(f"{portal}/api/contests/{SLUG}")
    c = json.loads(b)
    check(c["status"] == "RUNNING" and c["gameBaseUrl"] == f"http://localhost:{base + 1}/",
          "after start: RUNNING with gameBaseUrl set")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ports", type=int, default=8790, help="base port (portal), +1 game, +2 files; zip run uses +10")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir")
    a = ap.parse_args()
    print(f"temp dir {TMP}")
    try:
        for i, mode in enumerate(["url", "zip"]):
            base = a.ports + 10 * i
            (TMP / "run").mkdir(parents=True, exist_ok=True)
            (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
            stop, t = start_server(base, mode, cooldown=1.0)
            try:
                print(f"--- files-mode {mode}, ports {base}-{base + 2}")
                play(base, a.headed, mode)
                if mode == "url" and server_check_base[0]:
                    # fresh progress for the API checks (level 1 again, cooldown 4 s)
                    stop.set(); t.join(5)
                    (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
                    stop, t = start_server(base, mode, cooldown=4.0)
                    tok = issue_token(base)
                    api_checks(base, tok)
            finally:
                stop.set()
                t.join(5)
        base = a.ports + 30
        (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
        stop, t = start_server(base, "url", cooldown=1.0, variant="v2")
        try:
            print(f"--- variant v2, ports {base}-{base + 2}")
            play_v2(base, a.headed)
        finally:
            stop.set()
            t.join(5)
        base = a.ports + 40
        (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
        stop, t = start_server(base, "url", cooldown=1.0)
        try:
            print(f"--- exploration mode, ports {base}-{base + 2}")
            play_exploration(base, a.headed)
        finally:
            stop.set()
            t.join(5)
        base = a.ports + 45
        (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
        stop, t = start_server(base, "url", cooldown=1.0, variant="v3")
        try:
            print(f"--- variant v3 (interactive level 3), ports {base}-{base + 2}")
            hunt_api_checks(base)
            play_v3(base, a.headed)
        finally:
            stop.set()
            t.join(5)
        base = a.ports + 20
        (TMP / "run" / "mock-state.json").unlink(missing_ok=True)
        stop, t = start_server(base, "url", cooldown=1.0, start_in=8.0)
        try:
            print(f"--- scheduled start, ports {base}-{base + 2}")
            schedule_checks(base, a.headed, 8.0)
        finally:
            stop.set()
            t.join(5)
    finally:
        if not a.keep:
            shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED: ' + '; '.join(FAILS)}")
    return 1 if FAILS else 0


def issue_token(base: int) -> str:
    """Log in like the browser does (XSRF cookie from /login, POST /api/auth/login), then POST /api/game-token.
    Also checks the auth error paths."""
    portal = f"http://127.0.0.1:{base}"
    s, _, h = http(f"{portal}/contests/{SLUG}/game")
    check(s == 302 and "/login" in h.get("Location", ""), "logged-out game page -> 302 /login")
    s, _, _ = http(portal + "/api/auth/current-user")
    check(s == 401, "current-user without a session -> 401")
    s, _, h = http(portal + "/login")
    xsrf = h["Set-Cookie"].split(";")[0].split("=", 1)[1]
    creds = json.dumps({"username": "test", "password": "test"}).encode()
    s, _, _ = http(portal + "/api/auth/login", {"Cookie": f"XSRF-TOKEN={xsrf}"}, creds, "application/json")
    check(s == 403, "login without X-XSRF-TOKEN -> 403")
    hx = {"Cookie": f"XSRF-TOKEN={xsrf}", "X-XSRF-TOKEN": xsrf}
    s, _, _ = http(portal + "/api/game-token", hx, json.dumps({"contestSlug": SLUG}).encode(), "application/json")
    check(s == 401, "game-token without a session -> 401")
    req = urllib.request.Request(portal + "/api/auth/login", data=creds, headers={**hx, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        user = json.loads(r.read())
        set_cookies = r.headers.get_all("Set-Cookie")
    jar = dict(c.split(";")[0].split("=", 1) for c in set_cookies)
    check(user["username"] == "test" and "SESSION" in jar, "POST /api/auth/login -> user JSON + SESSION cookie")
    hx = {"Cookie": f"SESSION={jar['SESSION']}; XSRF-TOKEN={jar['XSRF-TOKEN']}", "X-XSRF-TOKEN": jar["XSRF-TOKEN"]}
    s, b, _ = http(portal + "/api/auth/current-user", hx)
    check(s == 200 and json.loads(b)["username"] == "test", "current-user with the session -> 200 user JSON")
    s, b, _ = http(portal + "/api/game-token", hx, json.dumps({"contestSlug": SLUG}).encode(), "application/json")
    return json.loads(b)["token"]


if __name__ == "__main__":
    sys.exit(main())
