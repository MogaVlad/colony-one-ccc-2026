"""Reference player for the mock's interactive level (variant v3, level 3 "The Lost Logger").

The answer is not in the files: it plays the game through the game API (or a local simulation).

  python hunt.py in_level-3_1-world.txt --portal http://127.0.0.1:8700        log in (test/test) and play live
  python hunt.py in_level-3_1-world.txt --game http://localhost:8701 --token T --slug S   play with a game token
  python hunt.py in_level-3_0-example.txt                                      simulate (the example shows T)

Prints the logger cell "x y" (the content of out_level-3_1-world.txt) on stdout; the moves go to stderr.
A live run ends with a probe on the logger's cell, which passes the level by itself. Mock only: it refuses
hosts other than localhost / 127.0.0.1.

Strategy: keep the open cells that fit every probe reading; walk to the probe spot with the best expected
total cost (one-step lookahead on BFS distances); once one cell is left, walk there and probe.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from urllib.parse import urlsplit

MOVES = {"N": (0, -1), "S": (0, 1), "E": (1, 0), "W": (-1, 0)}


# ---------------------------------------------------------------- world + strategy
def parse_world(text: str) -> dict:
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    kv, rows, i = {}, [], 0
    while i < len(lines):
        ln = lines[i].strip()
        i += 1
        if not ln or ln.startswith("#"):
            continue
        if ln == "map":
            rows = [r.strip() for r in lines[i:i + int(kv["height"][0])]]
            i += len(rows)
            continue
        if ln == "transcript":
            break
        k, *v = ln.split()
        kv[k] = v
    w, h = int(kv["width"][0]), int(kv["height"][0])
    rocks = {(x, y) for y, r in enumerate(rows) for x, c in enumerate(r) if c == "#"}
    treasure = next(((x, y) for y, r in enumerate(rows) for x, c in enumerate(r) if c == "T"), None)
    return {"w": w, "h": h, "rocks": rocks, "start": (int(kv["start"][0]), int(kv["start"][1])),
            "max_actions": int(kv["max_actions"][0]), "treasure": treasure}


class Planner:
    def __init__(self, world: dict):
        self.w = world
        self.cells = [(x, y) for y in range(world["h"]) for x in range(world["w"]) if (x, y) not in world["rocks"]]
        self.sp = {c: self._bfs(c) for c in self.cells}  # walking distance around rocks

    def _bfs(self, a):
        d, todo = {a: 0}, [a]
        for cur in todo:
            for dx, dy in MOVES.values():
                c = (cur[0] + dx, cur[1] + dy)
                if c in d or c in self.w["rocks"] or not (0 <= c[0] < self.w["w"] and 0 <= c[1] < self.w["h"]):
                    continue
                d[c] = d[cur] + 1
                todo.append(c)
        return d

    def path(self, a, b) -> list[str]:
        moves, cur = [], a
        while cur != b:
            for m, (dx, dy) in MOVES.items():
                c = (cur[0] + dx, cur[1] + dy)
                if c in self.sp and self.sp[b].get(c, 1 << 30) == self.sp[b][cur] - 1:
                    moves.append(m)
                    cur = c
                    break
        return moves

    @staticmethod
    def fits(cands, probes):
        return [c for c in cands if all(abs(c[0] - x) + abs(c[1] - y) == d for x, y, d in probes)]

    def _finish(self, q, bucket) -> float:
        """Rough cost to end the episode from q when `bucket` cells are still possible."""
        avg = sum(self.sp[q][c] for c in bucket) / len(bucket)
        return avg + 1 + (0 if len(bucket) == 1 else 3 * math.ceil(math.log2(len(bucket))))

    def next_spot(self, pos, cands, probed) -> tuple:
        """Where to probe next: argmin travel + 1 + E[finish]."""
        best, best_cost = None, None
        for q in self.cells:
            if q in probed:
                continue
            buckets: dict[int, list] = {}
            for c in cands:
                buckets.setdefault(abs(c[0] - q[0]) + abs(c[1] - q[1]), []).append(c)
            exp = sum(len(b) / len(cands) * (0 if b == [q] else self._finish(q, b)) for b in buckets.values())
            cost = self.sp[pos][q] + 1 + exp
            if best_cost is None or cost < best_cost - 1e-9:
                best, best_cost = q, cost
        return best


def play(world: dict, act, log=lambda s: None) -> tuple | None:
    """Play one episode. act(move) -> state dict with x, y, status, last.distance (probe), actionsLeft.
    Returns the logger cell once it is proven (or found), else None."""
    pl = Planner(world)
    st = act(None)  # current state
    pos = (st["x"], st["y"])
    probes = [(p["x"], p["y"], p["distance"]) for p in st.get("probes", [])]
    cands = pl.fits(pl.cells, probes)
    while st["status"] == "PLAYING":
        if len(cands) == 1:
            target = cands[0]
            if pl.sp[pos][target] + 1 > st["actionsLeft"]:
                log(f"proven {target}, but {st['actionsLeft']} actions are not enough to walk there")
                return target
            plan = pl.path(pos, target) + ["probe"]
        else:
            q = pl.next_spot(pos, cands, {(x, y) for x, y, _ in probes})
            plan = pl.path(pos, q) + ["probe"]
        for m in plan:
            st = act(m)
            pos = (st["x"], st["y"])
            if m == "probe":
                d = st["last"]["distance"]
                probes.append((pos[0], pos[1], d))
                cands = pl.fits(cands, [probes[-1]])
                log(f"probe at {pos}: distance {d}, {len(cands)} cell(s) left")
            if st["status"] != "PLAYING":
                break
    if st["status"] == "FOUND":
        return (st["found"]["x"], st["found"]["y"])
    return cands[0] if len(cands) == 1 else None


class Sim:
    """Local stand-in for the game: the example world, whose file shows the logger (T)."""

    def __init__(self, world: dict, treasure=None):
        self.w, self.t = world, treasure or world["treasure"]
        self.pos, self.used, self.status, self.probes = world["start"], 0, "PLAYING", []
        self.last = None

    def __call__(self, move):
        if move is not None:
            self.used += 1
            if move == "probe":
                d = abs(self.pos[0] - self.t[0]) + abs(self.pos[1] - self.t[1])
                self.probes.append({"x": self.pos[0], "y": self.pos[1], "distance": d})
                self.last = {"action": "probe", "distance": d}
                if d == 0:
                    self.status = "FOUND"
            else:
                dx, dy = MOVES[move]
                c = (self.pos[0] + dx, self.pos[1] + dy)
                if c not in self.w["rocks"] and 0 <= c[0] < self.w["w"] and 0 <= c[1] < self.w["h"]:
                    self.pos = c
                self.last = {"action": move}
            if self.status == "PLAYING" and self.used >= self.w["max_actions"]:
                self.status = "OUT_OF_ACTIONS"
        return {"x": self.pos[0], "y": self.pos[1], "status": self.status, "last": self.last,
                "actionsLeft": self.w["max_actions"] - self.used, "probes": self.probes,
                "found": {"x": self.t[0], "y": self.t[1]} if self.status == "FOUND" else None}


# ---------------------------------------------------------------- game API transport (mock only)
def _local(url: str) -> str:
    host = urlsplit(url).hostname or ""
    if host not in ("localhost", "127.0.0.1"):
        raise SystemExit(f"refusing {url}: this reference player is for the local mock only")
    return url.rstrip("/")


class GameApi:
    def __init__(self, game: str, token: str, slug: str, level: int = 3):
        self.game, self.level = _local(game), level
        self.h = {"Authorization": token, "X-CCC-SLUG": slug, "Referer": self.game + "/",
                  "Content-Type": "application/json"}

    def _req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.game + path, data=data, headers=self.h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def __call__(self, move):
        base = f"/api/contestant/level/{self.level}"
        if move is None:
            code, st = self._req("GET", base + "/state")
            if code == 200 and st["status"] != "PLAYING":  # last episode is over: start a new one
                code, st = self._post(base + "/reset", {})
        else:
            code, st = self._post(base + "/action", {"move": move})
        if code != 200:
            raise SystemExit(f"game API {code}: {st}")
        return st

    def _post(self, path, body):
        while True:
            code, st = self._req("POST", path, body)
            if code != 429:
                time.sleep(st.get("cooldownMs", 300) / 1000 if isinstance(st, dict) else 0.3)
                return code, st
            time.sleep(st.get("cooldownMs", 300) / 1000 + 0.02)


def login(portal: str, user: str, password: str, slug: str | None) -> tuple[str, str, str]:
    """Portal login like the browser (XSRF cookie, POST /api/auth/login), then POST /api/game-token."""
    portal = _local(portal)
    jar = CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    op.open(portal + "/login", timeout=10).read()
    xsrf = lambda: next(c.value for c in jar if c.name == "XSRF-TOKEN")
    def post(path, body):
        req = urllib.request.Request(portal + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-XSRF-TOKEN": xsrf()})
        with op.open(req, timeout=10) as r:
            return json.loads(r.read())
    post("/api/auth/login", {"username": user, "password": password})
    if not slug:  # the portal root redirects to /contests/<slug>/game
        with op.open(portal + "/", timeout=10) as r:
            slug = urlsplit(r.geturl()).path.split("/")[2]
    tok = post("/api/game-token", {"contestSlug": slug})
    return tok["gameUrl"], tok["token"], slug


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("world", help="in_level-3_1-world.txt (or the example, to simulate)")
    ap.add_argument("--portal", help="mock portal URL: log in and play live")
    ap.add_argument("--user", default="test")
    ap.add_argument("--password", default="test")
    ap.add_argument("--game", help="game origin (with --token and --slug)")
    ap.add_argument("--token")
    ap.add_argument("--slug")
    ap.add_argument("--level", type=int, default=3)
    a = ap.parse_args(argv)
    world = parse_world(open(a.world, encoding="utf-8").read())
    log = lambda s: print(s, file=sys.stderr)
    if a.portal:
        game, token, slug = login(a.portal, a.user, a.password, a.slug)
        act = GameApi(game, token, slug, a.level)
    elif a.game and a.token and a.slug:
        act = GameApi(a.game, a.token, a.slug, a.level)
    elif world["treasure"]:
        act = Sim(world)
    else:
        raise SystemExit("this world file hides the logger: play it live (--portal URL, or --game/--token/--slug)")
    cell = play(world, act, log)
    if cell is None:
        log("episode over without a proven cell")
        return 1
    print(f"{cell[0]} {cell[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
