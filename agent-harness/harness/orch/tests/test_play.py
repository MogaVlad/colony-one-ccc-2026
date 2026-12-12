"""`./ccc play` loop against a fake in-frame transport (no browser, no mock; temp run/levels dirs).

    .venv/bin/python -m harness.orch.tests.test_play      (also a step of ./ccc selftest --offline)

The fake game: GET state {status, n, target, episode}; POST action {"move": "inc"} → n+1, WON at n == target; a 429
with cooldownMs on one POST; success responses name cooldownMs; POST reset starts a new episode. Covers the policy
contract, dry run, --max-actions, 429 retry + cooldown pacing, `_path` steering, done → answer files, errors in a row,
a pilot hold blocking actions, events + log, and INTERACTIVE gate/final (example n/a, smoke skipped).
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import asynccontextmanager

if __name__ == "__main__" and not os.environ.get("CCC_TEST_PLAY_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-play-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_PLAY_TMP=tmp, CCC_NO_HERDR="1", CCC_CDP_PORT="9396")
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_play"])

from harness import events  # noqa: E402
from harness.bridge import common as BC  # noqa: E402
from harness.bridge import conn  # noqa: E402
from harness.orch import pack, play  # noqa: E402
from harness.orch import verify as V  # noqa: E402
from harness.orch.common import OrchError, level_dir, now_iso, read_json, update_level, write_json  # noqa: E402

FAILS: list[str] = []
N = 3
POLICY = '''import json, sys
st = json.load(sys.stdin)
if st.get("status") == "WON":
    print(json.dumps({"done": True, "answer": str(st["n"])}))
elif st.get("status") == "OVER":
    print(json.dumps({"_path": "/api/game/{N}/reset"}))
else:
    print("thinking...")                      # chatter before the action line is fine
    print(json.dumps({"move": "inc"}))
'''


def check(cond: bool, what: str) -> None:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


class Game:
    def __init__(self, target: int = 5):
        self.n, self.target, self.episode, self.status = 0, target, 1, "PLAYING"
        self.posts: list[tuple] = []  # (time, path, body)
        self.busy_on: set[int] = set()  # POST numbers (1-based) answered with 429 once
        self.fail_actions = False

    def state(self):
        return {"status": self.status, "n": self.n, "target": self.target, "episode": self.episode, "cooldownMs": 30}

    def handle(self, path: str, method: str, body: str | None) -> tuple[int, dict]:
        if method == "GET":
            return 200, self.state()
        self.posts.append((time.monotonic(), path, body))
        k = len(self.posts)
        if k in self.busy_on:
            self.busy_on.discard(k)
            return 429, {"error": "Too many actions", "cooldownMs": 80}
        if path.endswith("/reset"):
            self.n, self.status, self.episode = 0, "PLAYING", self.episode + 1
            return 200, self.state()
        if self.fail_actions or json.loads(body or "{}").get("move") != "inc":
            return 400, {"error": "bad move"}
        if self.status != "PLAYING":
            return 409, {"error": "episode over", **self.state()}
        self.n += 1
        if self.n == self.target:
            self.status = "WON"
        return 200, self.state()


def install(game: Game) -> None:
    class Frame:
        def is_detached(self):
            return False

    @asynccontextmanager
    async def connect(port=None):
        yield object()

    async def resolve_frame(browser, which):
        return None, Frame()

    async def frame_fetch(fr, url, *, method="GET", headers=None, body=None, **kw):
        code, j = game.handle(url, method, body)
        return conn.FetchResult({"status": code, "body": json.dumps(j).encode(),
                                 "headers": {"content-type": "application/json"}})

    conn.connect, conn.resolve_frame, conn.frame_fetch = connect, resolve_frame, frame_fetch


def setup_level(mode: str = "INTERACTIVE") -> None:
    L = level_dir(N)
    for d in ("in", "expected"):
        (L / d).mkdir(parents=True, exist_ok=True)
    (L / "in" / "in_level-3_0-example.txt").write_text("example world\n")
    (L / "expected" / "out_level-3_0-example.txt").write_text("1 1\n")
    (L / "in" / "in_level-3_1-world.txt").write_text("world\n")
    write_json(L / "level.json", {
        "level": N, "mode": mode, "detected_at": now_iso(),
        "examples": [["in/in_level-3_0-example.txt", "expected/out_level-3_0-example.txt"]],
        "inputs": ["in/in_level-3_1-world.txt"],
        "upload": {"in/in_level-3_1-world.txt": {"name": "out_level-3_1-world.txt", "file_id": "1-world"}}})


def play_quiet(cand: str, **kw) -> tuple[dict, list[str]]:
    lines: list[str] = []
    s = play.play(N, cand, say=lines.append, **kw)
    return s, lines


def evs(type_: str, after: int) -> list[dict]:
    return [e for e in events.read(after=after, types=[type_]) if e.get("level") == N]


def main() -> int:
    setup_level()
    cdir = V.cand_dir(N, "w2-fast")
    cdir.mkdir(parents=True)
    try:
        play_quiet("w2-fast")
        check(False, "contract: no policy.py → error")
    except OrchError as exc:
        check("policy.py" in str(exc) and "stdin" in str(exc), "contract: no policy.py → error naming the contract")
    (cdir / "policy.py").write_text(POLICY)
    try:
        play_quiet("w2-fast")
        check(False, "settings: no interactive paths → error")
    except OrchError as exc:
        check("--set 'interactive=" in str(exc), "settings: no interactive paths → error with the ./ccc level --set line")
    update_level(N, interactive={"state_path": "/api/game/{N}/state", "action_path": "/api/game/{N}/action",
                                 "method": "POST", "min_interval": 0})
    g = Game(target=5)
    install(g)

    seq = events.last_seq()
    s, out = play_quiet("w2-fast", dry_run=True)
    check(s["reason"] == "dry-run" and not g.posts and s["action"] == {"move": "inc"} and not evs("play.step", seq)
          and not evs("play.done", seq) and any('would send POST /api/game/3/action {"move": "inc"}' in x for x in out),
          "dry run: one GET + one policy call, prints the action, sends nothing, no events")

    seq = events.last_seq()
    s, _ = play_quiet("w2-fast", max_actions=2)
    check(s["reason"] == "max-actions" and len(g.posts) == 2 and g.n == 2 and len(evs("play.step", seq)) == 2
          and evs("play.done", seq)[-1]["reason"] == "max-actions", "--max-actions 2: exactly 2 actions, play.done")
    check(all(p[1] == "/api/game/3/action" for p in g.posts), "paths: {N} in level.json paths → level number")

    g.busy_on = {len(g.posts) + 2}
    seq, n0 = events.last_seq(), len(g.posts)
    s, out = play_quiet("w2-fast")
    posts = g.posts[n0:]
    gaps = [b[0] - a[0] for a, b in zip(posts, posts[1:])]
    check(s["reason"] == "done" and s["answer"] == "5" and g.status == "WON" and s["busy"] == 1,
          f"run to the end: policy done with answer 5; one 429 waited out ({s['busy']})")
    check(min(gaps) >= 0.025 and any(gap >= 0.075 for gap in gaps),
          f"pacing: success cooldownMs 30 honoured between actions, the 429's 80 ms before the retry "
          f"({[round(x, 3) for x in gaps]})")
    lines = [json.loads(x) for x in s["log"].read_text().splitlines()]
    steps = [x for x in lines if "action" in x and not x.get("done")]
    check(len(steps) == s["steps"] == 3 and lines[-1].get("done") and any(x.get("tries") == 2 for x in steps)
          and all("state" in x and "response" in x for x in steps),
          f"log: one line per action (state, action, response, tries) + the done line ({play.rel(s['log'])})")
    up = level_dir(N) / "cand" / "w2-fast.play" / "out" / "out_level-3_1-world.txt"
    check(up.read_text() == "5\n" and (level_dir(N) / "play" / "answer.txt").read_text() == "5\n"
          and s["files"] == [play.rel(up)], "done: answer → play/answer.txt + cand/w2-fast.play/out/<upload name>")
    d = evs("play.done", seq)
    check(d and d[-1]["reason"] == "done" and d[-1]["answer"] == "5" and d[-1]["steps"] == 3 and d[-1]["busy"] == 1,
          "events: play.done {reason, steps, answer, busy, log}")

    g.status = "OVER"
    n0 = len(g.posts)
    s, _ = play_quiet("w2-fast", max_actions=1)
    check(g.posts[n0][1] == "/api/game/3/reset" and g.posts[n0][2] == "{}" and g.episode == 2,
          "steering: {\"_path\": …/reset} posts there with the '_' keys stripped")

    (V.cand_dir(N, "w3-model")).mkdir(parents=True)
    (V.cand_dir(N, "w3-model") / "policy.py").write_text("raise SystemExit('boom')\n")
    n0 = len(g.posts)
    s, out = play_quiet("w3-model")
    check(s["reason"] == "errors" and len(g.posts) == n0 and sum("policy error" in x for x in out) == 3,
          "errors: a crashing policy stops after 3 in a row, nothing posted")
    g.fail_actions = True
    s, _ = play_quiet("w2-fast")
    check(s["reason"] == "errors" and s["steps"] == 3, "errors: 3 rejected actions (HTTP 400) in a row → stop")
    g.fail_actions = False

    BC.set_hold("pilot", 1)
    try:
        play_quiet("w2-fast", max_actions=1, lock_wait=1)
        check(False, "lock: a pilot hold blocks play")
    except OrchError as exc:
        check("held by pilot" in str(exc), f"lock: a pilot hold blocks the action ({str(exc)[:60]})")
    finally:
        BC.release_hold()

    files = play.save_answer(N, {**read_json(level_dir(N) / "level.json"),
                                 "inputs": ["in/in_level-3_1-world.txt", "in/in_level-3_2-b.txt"]},
                             "w4-detective", {"1-world": "1 2", "2-b": "3 4"})
    check(len(files) == 2 and files[1].endswith("w4-detective.play/out/out_level-3_2-b.txt"),
          "answer dict {file_id: text} → one upload file each")

    # INTERACTIVE: the static .play candidate passes the gate (example n/a) and final skips the smoke run
    m = pack.pack(N, "w2-fast.play")
    check(m["gate_pass"] and not m["forced"] and m["files"][0]["name"] == "out_level-3_1-world.txt",
          "pack N CAND.play on INTERACTIVE: gate passes without --force (example gate n/a)")
    r = pack.final(N, "w2-fast", commit=False)
    sm = (read_json(level_dir(N) / "level.json") or {}).get("final_smoke") or {}
    check(r["smoke"].get("skipped", "").startswith("INTERACTIVE") and sm.get("ok") is True
          and (level_dir(N) / "final" / "policy.py").exists(), "final on INTERACTIVE: smoke skipped, policy.py kept")
    update_level(N, mode="EXACT")
    check(V.example_report(N, read_json(level_dir(N) / "level.json"), "w2-fast.play") != [],
          "EXACT levels still run the example gate")

    print(f"\nplay: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_PLAY_TMP"], ignore_errors=True)
    sys.exit(rc)
