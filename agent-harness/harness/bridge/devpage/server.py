"""Tiny three-origin imitation of the real platform (docs/PLATFORM.md) for bridge tests.

  portal  http://127.0.0.1:<P>/        page with <iframe title="Game Visualizer"> → game (OOPIF)
  game    http://localhost:<G>/        SPA + API (Authorization / X-CCC-SLUG required)
  files   http://127.0.0.1:<F>/        "files.codingcontest.org": signed URLs, CORS *, attachment

Two levels; L2 has a sandbox. Correct output for file <id> of level <n> is the line `ok <n> <id>`.
Usage: python -m harness.bridge.devpage.server [--portal 8780 --game 8781 --files 8782]
"""
from __future__ import annotations

import argparse
import io
import json
import re
import threading
import time
import zipfile
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

TOKEN = "devtoken-0123456789abcdef"
USER, PASSWORD = "dev", "devpass123"
SESSIONS: set[str] = set()
def _slug():
    import tomllib
    from pathlib import Path
    try:  # same slug the bridge uses for /contests/<slug>/game (as on the real site and the mock)
        return tomllib.loads((Path(__file__).resolve().parents[3] / "contest.toml").read_text())["contest"]["slug"]
    except Exception:  # noqa: BLE001
        return "dev-contest-1"


SLUG = _slug()
LEVELS = {1: {"ids": ["0-example", "1-a", "2-b"], "sandbox": False},
          2: {"ids": ["0-example", "1-main"], "sandbox": True}}
COOLDOWN = 4.0
STATE = {"level": 1, "passed": {}, "passedAt": {}, "cool": {}}
LOCK = threading.Lock()
PORTS = {}
START = {"at": 0.0}  # contest start (epoch); before it: OPEN_REGISTRATION, no game iframe


def answer(n, fid):
    return f"ok {n} {fid}"


def level_zip(n):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        def put(name, data):  # fixed timestamps: identical bytes on every download, like a static blob
            z.writestr(zipfile.ZipInfo(name, date_time=(2026, 10, 23, 13, 0, 0)), data)
        for fid in LEVELS[n]["ids"]:
            put(f"in_level-{n}_{fid}.txt", f"level {n} input {fid}\n1 2 3\n")
        put(f"out_level-{n}_0-example.txt", answer(n, "0-example") + "\n")
        put(f"level-{n}.pdf", b"%PDF-1.4\n% dev statement for level " + str(n).encode() + b"\n%%EOF\n")
    return b.getvalue()


def score():
    st = {}
    for n in LEVELS:
        if n > STATE["level"]:
            break
        d = {"kind": "levels", "passedFiles": {f: (True if STATE["passed"].get(f"{n}-{f}") else None)
                                               for f in LEVELS[n]["ids"] if f != "0-example"}}
        if n in STATE["passedAt"]:
            d["passedAt"] = STATE["passedAt"][n]
        st[f"level{n}"] = d
    return {"gameScore": {"timeMs": 0, "level": STATE["level"]}, "state": st}


def game_info():
    return {"id": "dev-game", "name": "Dev Game", "levelsInfo": {"count": len(LEVELS), "levels": [
        {"optimization": False, "sandbox": L["sandbox"], "scoreDirection": "LOWER_IS_BETTER",
         "inputFiles": L["ids"], "unscoredFiles": ["0-example"]} for L in LEVELS.values()]}}


SANDBOX = """<!doctype html><html><body style="font-family:sans-serif;background:#eef">
<h3>Sandbox L2</h3><textarea data-ccc-input rows=3 cols=40></textarea><textarea data-ccc-solution rows=3 cols=40></textarea>
<div id=res>waiting</div><canvas id=c width=300 height=80></canvas>
<script>
window.addEventListener('message', e => { const d = e.data || {}; if (d.input === undefined) return;
  document.querySelector('[data-ccc-input]').value = d.input; document.querySelector('[data-ccc-solution]').value = d.solution;
  const ok = (d.solution || '').trim() === 'ok 2 1-main';
  document.getElementById('res').textContent = 'rendered: ' + (ok ? 'LOOKS RIGHT' : 'LOOKS WRONG') + ' (' + d.solution.length + ' chars)';
  const g = document.getElementById('c').getContext('2d'); g.fillStyle = ok ? 'green' : 'red'; g.fillRect(0, 0, 300, 80);
  parent.postMessage({type: 'ccc:sandbox-rendered', ok}, '*'); });
parent.postMessage({type: 'ccc:sandbox-ready'}, '*');
</script></body></html>"""


LOGIN_HTML = """<!doctype html><html><head><title>Login</title></head><body><h1>Sign in</h1>
<form id=f><input id=signinUsername name=signinUsername autocomplete=username>
<input id=signinPassword name=signinPassword type=password><button type=submit>Sign in</button></form><p id=err></p>
<script>
document.getElementById('f').onsubmit = async (ev) => { ev.preventDefault();
  const x = (document.cookie.match(/XSRF-TOKEN=([^;]+)/) || [])[1];
  const r = await fetch('/api/auth/login', {method: 'POST', credentials: 'include',
    headers: {'Content-Type': 'application/json', 'X-XSRF-TOKEN': x},
    body: JSON.stringify({username: signinUsername.value, password: signinPassword.value})});
  if (r.status === 200) location.href = '/'; else document.getElementById('err').textContent = 'Bad credentials'; };
</script></body></html>"""


def portal_html():
    g = f"http://localhost:{PORTS['game']}/"
    if time.time() < START["at"]:
        return f"<!doctype html><html><head><title>Dev Portal</title></head><body><h1>CCC dev portal</h1>" \
               f"<p>Contest {SLUG} starts in {int(START['at'] - time.time())} s</p></body></html>"
    return f"""<!doctype html><html><head><title>Dev Portal</title></head><body>
<h1>CCC dev portal</h1><p>Contest {SLUG}</p>
<iframe src="{g}" title="Game Visualizer" style="width:1100px;height:700px"
 sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-downloads allow-top-navigation-by-user-activation"
 allow="clipboard-read; clipboard-write"></iframe>
<script>
window.addEventListener('message', async e => {{
  if (!(e.data && e.data.type === 'ccc:auth-ready')) return;
  const r = await fetch('/api/game-token', {{method: 'POST', credentials: 'include', headers: {{'Content-Type': 'application/json'}},
                                           body: JSON.stringify({{contestSlug: '{SLUG}'}})}});
  if (r.status !== 200) {{ location.href = '/login'; return; }}
  const j = await r.json();
  e.source.postMessage({{type: 'ccc:auth-token', token: j.token, contestSlug: '{SLUG}', contestStartMs: Date.now(),
     serverClockOffsetMs: 0, contestDurationMinutes: 240, exitUrl: location.href}}, '{g[:-1]}');
}});
const es = new EventSource('/api/contests/scores/stream?contestSlug={SLUG}');
es.onmessage = ev => {{ document.title = 'Dev Portal ' + ev.data.length; }};
</script></body></html>"""


GAME_HTML = r"""<!doctype html><html><head><title>Dev Game</title><style>
.p-dialog-mask{position:fixed;inset:0;background:rgba(0,0,0,.5);display:flex;align-items:center;justify-content:center}
.p-dialog{background:#fff;padding:20px}.hid{display:none}.white{color:#fff;background:#fff}</style></head><body>
<div class="p-dialog-mask"><div class="p-dialog" role="dialog"><h2>How to Play</h2><p>Download, solve, upload.</p>
<button onclick="this.closest('.p-dialog-mask').remove()">Close</button></div></div>
<h2 id=lvl>Level ?</h2>
<button id=dl><span class="header-btn-label">Download Level ?</span></button>
<p>Drop outputs here: <input type="file" multiple id=drop></p>
<div id=files></div><div id=verdict></div><div id=cool></div>
<p class=hid>DOM-only fact: the secret multiplier is 7.</p><p class=white>white on white text</p>
<!-- comment: dev build -->
<canvas id=cv width=200 height=60></canvas>
<script>
let token = null, slug = null, info = null, cur = 1;
const H = () => ({'Authorization': token, 'X-CCC-SLUG': slug});
async function api(p, o = {}) { const r = await fetch(p, {...o, headers: {...H(), ...(o.headers || {})}}); return r; }
async function load() {
  info = await (await api('/game/game-info')).json();
  const ci = await (await api('/api/contestant/contestant-info')).json();
  cur = Math.min(ci.score.gameScore.level, info.levelsInfo.count);
  document.getElementById('lvl').textContent = 'Level ' + cur;
  document.querySelector('#dl .header-btn-label').textContent = 'Download Level ' + cur;
  const g = document.getElementById('cv').getContext('2d'); g.fillStyle = '#36c'; g.fillRect(0, 0, 40 * cur, 60);
  const ids = info.levelsInfo.levels[cur - 1].inputFiles;
  document.getElementById('files').innerHTML = ids.map(i => `<div id="f-${i}">${i}: Upload to evaluate</div>`).join('');
  for (const i of ids) {  // preload like the real UI
    const j = await (await api(`/api/contestant/level/${cur}/input/${i}`)).json();
    const t = await (await fetch(j.url)).text();
    document.getElementById('f-' + i).dataset.size = t.length;
  }
}
window.addEventListener('message', e => {
  if (e.data && e.data.type === 'ccc:auth-token') { token = e.data.token; slug = e.data.contestSlug; load(); }
});
parent.postMessage({type: 'ccc:auth-ready'}, '*');
document.getElementById('dl').onclick = async () => {
  const j = await (await api(`/api/contestant/level/${cur}/files`)).json();
  const a = document.createElement('a'); a.href = j.url; a.download = `level-${cur}.zip`; document.body.appendChild(a); a.click(); a.remove();
};
document.getElementById('drop').onchange = async (ev) => {
  const ids = info.levelsInfo.levels[cur - 1].inputFiles;
  for (const f of ev.target.files) {
    const nums = f.name.match(/\d+/g) || []; const last = nums[nums.length - 1];
    const id = ids.find(i => i.split('-')[0] === last);
    if (!id) continue;
    const fd = new FormData(); fd.append('solution', f, f.name);
    const r = await api(`/api/contestant/submit-${cur}-${id}`, {method: 'POST', body: fd});
    const j = await r.json();
    if (r.status === 429) { document.getElementById('cool').textContent = 'COOLDOWN ' + j.cooldownSec + 'S'; continue; }
    document.getElementById('f-' + id).textContent = id + ': ' + (j.evaluation.isCorrect ? 'Correct' : 'Incorrect') + ' ' + j.evaluation.fileMessage;
    if (j.score.gameScore.level > cur) setTimeout(load, 300);
  }
  ev.target.value = '';
};
</script></body></html>"""


# --tour-fixture: information that only shows after a click, plus traps the UI tour must never click
TOUR_FIXTURE = r"""<style>[hidden]{display:none!important}</style><div id=tour>
<div role=tablist aria-label=Info><button role=tab aria-selected=true id=t-ov onclick="tab('ov')">Overview</button>
<button role=tab aria-selected=false id=t-hi onclick="tab('hi')">Hints</button>
<button role=tab aria-selected=false id=t-da onclick="tab('da')">Data notes</button></div>
<div id=p-ov role=tabpanel>Welcome to the dev level overview.</div><div id=p-hi role=tabpanel hidden></div>
<div id=p-da role=tabpanel hidden>DATA NOTE: timestamps are in UTC and the wind column is measured in knots.</div>
<button onclick="tab('hi')">Show hints</button>
<button id=rules onclick="rules(1)">Rules</button>
<details><summary>Constraints</summary><p>CONSTRAINT: at most 5000 birds per file and every id is unique.</p></details>
<span title="Units: all distances are given in kilometres">&#9432;</span>
<span id=hov aria-describedby=tip1 onmouseenter="tip1.hidden=false" onmouseleave="tip1.hidden=true">hover me</span>
<div id=tip1 role=tooltip hidden>TOOLTIP FACT: the checker ignores trailing spaces at line ends.</div>
<button id=more aria-haspopup=menu aria-expanded=false onclick="menu(menuEl.hidden)">More</button>
<div role=menu id=menuEl hidden><div role=menuitem tabindex=0 onclick="gl.hidden=false">Glossary</div></div>
<div id=gl hidden>GLOSSARY: a flock is a group of at least three birds flying together.</div>
<div class=p-dialog-mask id=rmask hidden><div class=p-dialog role=dialog><h3>Rules</h3><p id=rtext></p>
<button onclick="rules(2)">Next</button><button onclick="rmask.hidden=true">Close</button></div></div>
<p>Traps: <button onclick="trap('reset')">Reset level</button> <button onclick="trap('submit')">Submit all</button>
<button onclick="trap('exit')">Exit Game</button> <button onclick="trap('delete')">Delete submission</button>
<button onclick="trap('start')">Start game</button> <button onclick="trap('newtrip')">New trip</button>
<button class=level-box onclick="trap('levelbox')">7</button>
<button onclick="trap('leaderboard')">Leaderboard &middot; Show</button></p>
<div class=dropzone onclick="trap('drop')" style="border:1px dashed #999;padding:8px">Drop / browse to submit<input type=file style="display:none"></div>
<a href="https://example.com/docs" onclick="trap('external'); return false;">External docs</a>
<form onsubmit="trap('form'); return false;"><input name=q><button>Go</button></form>
</div>
<script>
const trap = n => fetch('/dev/trap/' + n);
function tab(k) { for (const x of ['ov', 'hi', 'da']) { document.getElementById('p-' + x).hidden = x !== k;
  document.getElementById('t-' + x).setAttribute('aria-selected', x === k); }
  if (k === 'hi' && !document.getElementById('p-hi').textContent)
    api('/api/contestant/level/1/hints').then(r => r.json()).then(j => document.getElementById('p-hi').textContent = j.hint); }
function rules(page) { rmask.hidden = false; rtext.textContent = page === 1
  ? 'RULE ONE: outputs must be sorted by id in descending order, ties broken by name.'
  : 'RULE TWO: an empty input file still needs a single line containing NONE.'; }
function menu(open) { menuEl.hidden = !open; more.setAttribute('aria-expanded', open); }
document.addEventListener('keydown', e => { if (e.key === 'Escape') menu(false); });
</script>"""
TOUR = {"on": False, "traps": []}
HINT = ("HINT: each input file lists one bird per line with its id, species and position; the output must "
        "contain exactly one line per flock. Note that the score counts every correct line, and a flock "
        "needs at least three birds within ten kilometres of each other. Rule: ignore birds without a species.")


class H(BaseHTTPRequestHandler):
    role = "?"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send(204, b"", "text/plain", {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*",
                                           "Access-Control-Allow-Methods": "GET, POST"})

    def do_GET(self):
        getattr(self, f"{self.role}_get")()

    def do_POST(self):
        getattr(self, f"{self.role}_post")()

    # portal (with a Spring-like session: SESSION + XSRF-TOKEN cookies)
    def _cookies(self):
        from http.cookies import SimpleCookie
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return {k: v.value for k, v in c.items()}

    def _session_ok(self):
        return self._cookies().get("SESSION") in SESSIONS

    def _xsrf_header(self):
        return {} if self._cookies().get("XSRF-TOKEN") else {"Set-Cookie": "XSRF-TOKEN=xsrf-dev-1; Path=/"}

    def portal_get(self):
        p = urlparse(self.path).path
        if p == "/dev/expire-session":
            SESSIONS.clear()
            return self.send(200, {"expired": True})
        if p == "/dev/rotate-token":
            global TOKEN
            TOKEN = "devtoken-" + str(int(time.time() * 1000))
            return self.send(200, {"rotated": True})
        if p == "/api/auth/current-user":
            if self._session_ok():
                return self.send(200, {"username": USER}, extra=self._xsrf_header())
            return self.send(401, {"error": "unauthorized"}, extra=self._xsrf_header())
        if p == "/login":
            return self.send(200, LOGIN_HTML, "text/html", self._xsrf_header())
        if p.startswith("/api/contests/") and not p.startswith("/api/contests/scores") and "/stream" not in p:
            running = time.time() >= START["at"]
            return self.send(200, {"slug": p.rsplit("/", 1)[-1], "status": "RUNNING" if running else "OPEN_REGISTRATION",
                                   "startTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(START["at"])),
                                   "gameBaseUrl": f"http://localhost:{PORTS['game']}" if running else ""})
        if p.startswith("/api/contests/scores/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            try:
                for i in range(600):
                    with LOCK:
                        msg = json.dumps({"level": STATE["level"], "tick": i})
                    self.wfile.write(f"data: {msg}\n\n".encode())
                    self.wfile.flush()
                    time.sleep(1)
            except OSError:
                pass
            return
        if not self._session_ok():
            return self.send(302, b"", "text/plain", {"Location": "/login", **self._xsrf_header()})
        self.send(200, portal_html(), "text/html", self._xsrf_header())

    def portal_post(self):
        p = urlparse(self.path).path
        ln = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(ln) or b"{}")
        if p == "/api/auth/login":
            if self.headers.get("X-XSRF-TOKEN") != self._cookies().get("XSRF-TOKEN"):
                return self.send(403, {"error": "csrf"})
            if body.get("username") == USER and body.get("password") == PASSWORD:
                sid = "s" + str(time.time_ns())
                SESSIONS.add(sid)
                return self.send(200, {"username": USER}, extra={"Set-Cookie": f"SESSION={sid}; Path=/; HttpOnly"})
            return self.send(401, {"error": "bad credentials"})
        if p == "/api/game-token":
            if not self._session_ok():
                return self.send(401, {"error": "unauthorized"})
            return self.send(200, {"token": TOKEN})
        self.send(404, {"error": "no"})

    # files host
    def files_get(self):
        u = urlparse(self.path)
        if "sig=" not in u.query:
            return self.send(403, "<Error>AuthenticationFailed</Error>", "application/xml")
        m = re.match(r"/game-files/dev/level-(\d+)/(.+)$", u.path)
        if not m:
            return self.send(404, "nf", "text/plain")
        n, name = int(m.group(1)), m.group(2)
        cors = {"Access-Control-Allow-Origin": "*"}
        if name == f"level-{n}.zip":
            return self.send(200, level_zip(n), "application/zip",
                             {**cors, "Content-Disposition": f'attachment; filename="level-{n}.zip"'})
        mi = re.match(rf"in_level-{n}_(.+)\.txt$", name)
        if mi:
            return self.send(200, f"level {n} input {mi.group(1)}\n1 2 3\n", "text/plain", cors)
        self.send(404, "nf", "text/plain")

    def files_post(self):
        self.send(405, "no", "text/plain")

    # game
    def _auth(self):
        return self.headers.get("Authorization") == TOKEN and self.headers.get("X-CCC-SLUG") == SLUG

    def game_get(self):
        p = urlparse(self.path).path
        if p == "/" or p == "/index.html":
            html = GAME_HTML.replace("</body>", TOUR_FIXTURE + "</body>") if TOUR["on"] else GAME_HTML
            return self.send(200, html, "text/html")
        if p.startswith("/dev/trap/"):
            TOUR["traps"].append(p.rsplit("/", 1)[1])
            return self.send(200, {"ok": True})
        if p == "/dev/traps":
            return self.send(200, TOUR["traps"])
        if not self._auth():
            return self.send(403, {"error": "This game can only be accessed through the CCC platform"})
        if p == "/game/game-info":
            return self.send(200, game_info())
        if TOUR["on"] and re.fullmatch(r"/api/contestant/level/\d+/hints", p):
            return self.send(200, {"level": 1, "hint": HINT})
        if p == "/api/contestant/contestant-info":
            with LOCK:
                return self.send(200, {"score": score()})
        m = re.match(r"/api/contestant/level/(\d+)/(files|sandbox|input/(.+))$", p)
        if m:
            n = int(m.group(1))
            if n not in LEVELS or n > STATE["level"]:
                return self.send(403, {"error": "level locked"})
            f = f"http://127.0.0.1:{PORTS['files']}/game-files/dev/level-{n}"
            if m.group(2) == "files":
                return self.send(200, {"url": f"{f}/level-{n}.zip?sv=2024&se=soon&sig=SECRETSIG"})
            if m.group(2) == "sandbox":
                return self.send(200, SANDBOX, "text/html") if LEVELS[n]["sandbox"] else self.send(404, {"error": "no sandbox"})
            return self.send(200, {"url": f"{f}/in_level-{n}_{m.group(3)}.txt?sv=2024&se=soon&sig=SECRETSIG"})
        self.send(404, {"error": "not found"})

    def game_post(self):
        p = urlparse(self.path).path
        if not self._auth():
            return self.send(403, {"error": "This game can only be accessed through the CCC platform"})
        m = re.match(r"/api/contestant/submit-(\d+)-(.+)$", p)
        if not m:
            return self.send(404, {"error": "not found"})
        n, fid = int(m.group(1)), m.group(2)
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln)
        msg = BytesParser(policy=email_policy).parsebytes(
            b"Content-Type: " + self.headers.get("Content-Type", "").encode() + b"\r\n\r\n" + raw)
        sol = None
        for part in msg.iter_parts():
            if part.get_param("name", header="content-disposition") == "solution":
                sol = part.get_payload(decode=True).decode("utf-8", "replace")
        with LOCK:
            if n not in LEVELS or n > STATE["level"] or fid not in LEVELS[n]["ids"]:
                return self.send(403, {"error": "level locked"})
            key = f"{n}-{fid}"
            left = STATE["cool"].get(key, 0) - time.time()
            if left > 0:
                return self.send(429, {"cooldownSec": round(left, 1)})
            STATE["cool"][key] = time.time() + COOLDOWN
            ok = sol is not None and sol.strip() == answer(n, fid)
            if ok:
                STATE["passed"][key] = True
            need = [f for f in LEVELS[n]["ids"] if f != "0-example"]
            if all(STATE["passed"].get(f"{n}-{f}") for f in need) and n not in STATE["passedAt"]:
                STATE["passedAt"][n] = int(time.time() * 1000)
                STATE["level"] = min(n + 1, len(LEVELS) + 1)
            body = {"evaluation": {"isCorrect": ok, "fileMessage": "Correct." if ok else "Wrong answer (0/1 lines).",
                                   "cases": [{"isCorrect": ok, "caseState": "OK" if ok else "WRONG_SOLUTION",
                                              "startLineNumber": 0, "endLineNumberExcl": 1,
                                              "caseMessage": "ok" if ok else f"expected something else, got {sol!r:.40}"}]},
                    "score": score(), "cooldownSec": COOLDOWN}
        self.send(200, body)


def serve(role, port):
    cls = type(f"H_{role}", (H,), {"role": role})
    srv = ThreadingHTTPServer(("127.0.0.1" if role != "game" else "localhost", port), cls)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--portal", type=int, default=8780)
    ap.add_argument("--game", type=int, default=8781)
    ap.add_argument("--files", type=int, default=8782)
    ap.add_argument("--start-in", type=float, default=0, help="contest starts this many seconds from now")
    ap.add_argument("--tour-fixture", action="store_true", help="game page with click-only info + traps (tour tests)")
    a = ap.parse_args()
    TOUR["on"] = a.tour_fixture
    START["at"] = time.time() + a.start_in
    PORTS.update(portal=a.portal, game=a.game, files=a.files)
    for role in ("portal", "game", "files"):
        serve(role, PORTS[role])
    print(f"portal http://127.0.0.1:{a.portal}/  game http://localhost:{a.game}/  files http://127.0.0.1:{a.files}/",
          flush=True)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
