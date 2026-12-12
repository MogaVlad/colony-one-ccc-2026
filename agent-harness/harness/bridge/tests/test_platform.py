"""Real-platform rules from the 2026-10-22 review, no browser: contest arm keeps polling /api/contests through
transient failures once it has answered (T0 load), per-case optimizationScore reaches submit.result, file ids the
game's file input cannot assign go through the submit API (and a UI upload that never reached the platform is retried
through it), contest.penalty from gameScore.timeMs, the live view's "team needs you" banner.

  .venv/bin/python -m harness.bridge.tests.test_platform
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROBE = r'''
import asyncio, json, os, time
from pathlib import Path
from harness.bridge import arm as ARM, common as C, actions as Act, adapters
from harness.bridge.adapters import engine2026
from harness.bridge.adapters.base import Ctx, CapabilityFailed
from harness import events
r = {}

# ---- contest arm: scripted /api/contests answers, fast sleeps, enter always fails (we only test the decision)
_sleep = asyncio.sleep
async def fast(s, *a, **k):
    await _sleep(0)
ARM.asyncio.sleep = fast
ARM.capture_auth = lambda b: None
async def portal(browser, base, log): return "page"
async def login(browser, page, log): return True
ARM._ensure_portal, ARM._ensure_login = portal, login
ARM.A.portal_base = lambda page: "http://portal.test"
SEEN = {}
async def run(cap, ctx, *a, **kw):
    SEEN.update(cap=cap, patience=kw.get("patience_s"))
    raise CapabilityFailed(cap, [{"adapter": "test", "error": "no frame"}])
adapters.run = run
RUNNING = {"status": "RUNNING", "gameBaseUrl": "http://game.test/", "startTime": "2026-10-23T13:00:00Z"}
OPEN = {"status": "OPEN_REGISTRATION", "gameBaseUrl": "", "startTime": "2026-10-23T13:00:00Z"}

def scenario(answers, flake=None):
    if flake is None:
        os.environ.pop("CCC_ARM_API_FLAKE_S", None)
    else:
        os.environ["CCC_ARM_API_FLAKE_S"] = str(flake)
    q = list(answers)
    calls = []
    async def info(page, slug):
        a = q.pop(0) if len(q) > 1 else q[0]
        calls.append(a[0])
        return a
    ARM.contest_info = info
    SEEN.clear()
    before = events.last_seq()
    rc = asyncio.run(ARM.arm(None, "s-test", at=time.time() - 5, now=True, timeout_min=1, log=lambda m: None))
    ev = [e for e in events.read(after=before, types=["contest.running"])]
    return {"rc": rc, "calls": calls, "via": ev[-1].get("via") if ev else None, "patience": SEEN.get("patience")}

# answered 200 before T0, then 502 / timeout / 502 at T0, then RUNNING: stays on the API
r["flaky"] = scenario([(200, OPEN), (502, None), (0, None), (502, None), (200, RUNNING)])
r["start_saved"] = C.epoch().get("contest_start")
# never answered 200: unknown API → the game page on time alone, with the long patience
r["no_api"] = scenario([(0, None)])
# answered once, but failing longer than the flake window (0 s here): falls back to time
r["flake_over"] = scenario([(200, OPEN), (503, None)], flake=0)

# ---- per-case optimizationScore
one = {"evaluation": {"isCorrect": True, "fileMessage": "Score computed.", "cases": [
    {"isCorrect": True, "caseState": "CORRECT", "startLineNumber": 0, "endLineNumberExcl": 100, "caseMessage": "ok",
     "optimizationScore": 12.5}]}, "score": {"gameScore": {"timeMs": 0, "level": 2}, "state": {}}, "cooldownSec": 4}
two = json.loads(json.dumps(one)); two["evaluation"]["cases"].append(dict(two["evaluation"]["cases"][0], optimizationScore=7.5))
top = json.loads(json.dumps(one)); top["evaluation"]["optimizationScore"] = 99
r["one"] = C.parse_verdict(one)["score"]; r["two"] = C.parse_verdict(two)["score"]
r["top"] = C.parse_verdict(top)["score"]; r["two_cases"] = C.parse_verdict(two)["case_scores"]
r["plain"] = C.parse_verdict({"evaluation": {"isCorrect": False, "cases": [{"isCorrect": False}]}})["score"]
before = events.last_seq()
C.record_verdict(2, "1-a", two, file="x")
ev = events.read(after=before, types=["submit.result"])[-1]
r["event_score"], r["event_case_scores"], r["event_cases"] = ev.get("score"), ev.get("case_scores"), ev.get("cases")

# ---- which ids the game's file input can assign
r["slot"] = {f: Act.ui_slot_ok(n, f) for n, f in ((1, "0-example"), (1, "1-a"), (5, "1-main"), (10, "3-c"),
                                                   (2, "a"), (3, "b"), (1, "2-b10"), (4, "x1"))}

# ---- engine2026.submit: blind UI result with retry_api → API; a sent-but-blind one is not re-uploaded
E = engine2026.ADAPTER
async def game(ctx): return "frame"
async def file_input(g): return "loc", 1
CALLS = {"ui": [], "api": []}
async def ui(browser, n, plan, log, timeout=90, game_origins=None):
    CALLS["ui"].append([f for _, f in plan])
    return [{"file_id": "1-a", "correct": None, "retry_api": True}, {"file_id": "2-b", "correct": None, "retry_api": False},
            {"file_id": "3-c", "correct": True}]
async def api(browser, n, plan, log):
    CALLS["api"].append([f for _, f in plan])
    return [{"file_id": f, "correct": True, "source": "cli-api"} for _, f in plan]
E._game, Act._file_input, Act.submit_ui, Act.submit_api = game, file_input, ui, api
res = asyncio.run(E.submit(Ctx(None, log=lambda m: None), 1, [(Path("a"), "1-a"), (Path("b"), "2-b"), (Path("c"), "3-c")]))
r["retry_calls"], r["retry_res"] = dict(CALLS), sorted((x["file_id"], x["correct"]) for x in res)
CALLS.update(ui=[], api=[])
asyncio.run(E.submit(Ctx(None, log=lambda m: None), 2, [(Path("a"), "a"), (Path("b"), "b")]))
r["letters_calls"] = dict(CALLS)

# ---- contest.penalty
C.note_contest(slug="pen", reason="t")
C.update_state(lambda s: s.setdefault("epoch", {}).update(contest_start=1000.0))   # start = 1 000 000 ms
st = {"gameScore": {"timeMs": 360000, "level": 2}, "state": {"level1": {"kind": "levels", "passedAt": 1300000,
      "submissions": [{"fileId": "1-a", "submittedAt": 1100000, "result": {"correct": False}},
                      {"fileId": "1-a", "submittedAt": 1200000, "result": {"correct": False}},
                      {"fileId": "1-a", "submittedAt": 1290000, "result": {"correct": True}}]}}}
before = events.last_seq()
C.apply_score({"score": st}, "t"); C.apply_score({"score": st}, "t")
pe = events.read(after=before, types=["contest.penalty"])
r["pen_n"], r["pen"] = len(pe), ({k: pe[0].get(k) for k in ("extra_ms", "wrong", "per_wrong_s")} if pe else None)
free = json.loads(json.dumps(st)); free["gameScore"]["timeMs"] = 300000; free["state"]["level1"]["passedAt"] = 1300001
before = events.last_seq()
C.apply_score({"score": free}, "t")
pf = events.read(after=before, types=["contest.penalty"])
r["pen_free"] = pf[0].get("per_wrong_s") if pf else "none"
before = events.last_seq()
C.apply_score({"score": {"gameScore": {"timeMs": 0, "level": 1}, "state": {"level1": {"passedFiles": {}}}}}, "t")
r["pen_none"] = len(events.read(after=before, types=["contest.penalty"]))

# ---- live view banner: the latest human.ask / health.failed until the human answers
from harness.bridge import view as V
r["alert_none"] = V.last_alert()
events.emit("human.ask", text="CAPTCHA on the login page")
events.emit("level.detected", level=3)
r["alert_ask"] = V.last_alert()
events.emit("health.failed", component="orchestrator", reason="process-died")
r["alert_health"] = V.last_alert()
events.emit("human", text="done", by="tty")
r["alert_answered"] = V.last_alert()
print(json.dumps(r))
'''


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-platform-"))
    env = dict(os.environ, CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"))
    env.pop("CCC_ARM_API_FLAKE_S", None)
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    if out.returncode:
        print(out.stdout[-2000:], out.stderr[-4000:])
        return 1
    r = json.loads(out.stdout.strip().splitlines()[-1])
    f, n, o = r["flaky"], r["no_api"], r["flake_over"]
    checks = [
        ("arm: 502 / timeout / 502 at T0 after an earlier 200 → keeps polling, RUNNING via the API",
         f["via"] == "api" and f["calls"] == [200, 502, 0, 502, 200] and f["patience"] == 60),
        ("arm: saves the platform's start for contest.penalty", isinstance(r["start_saved"], (int, float))),
        ("arm: API never answered → game page on time, patience 300 s", n["via"] == "time" and n["patience"] == 300),
        ("arm: failing past CCC_ARM_API_FLAKE_S → falls back to time", o["via"] == "time" and o["patience"] == 300),
        ("verdict: one case's optimizationScore is the score", r["one"] == 12.5),
        ("verdict: several cases → their mean, all kept in case_scores", r["two"] == 10.0 and r["two_cases"] == [12.5, 7.5]),
        ("verdict: a file-level optimizationScore still wins", r["top"] == 99),
        ("verdict: no scores anywhere → None", r["plain"] is None),
        ("submit.result carries score + case_scores of passing cases", r["event_score"] == 10.0
         and r["event_case_scores"] == [12.5, 7.5] and r["event_cases"] == []),
        ("UI slot rule: ids leading with their number OK; letters / later numbers → API",
         r["slot"] == {"0-example": True, "1-a": True, "1-main": True, "3-c": True, "a": False, "b": False,
                       "2-b10": False, "x1": False}),
        ("UI upload that never reached the platform → retried via API; a sent one is not re-uploaded",
         r["retry_calls"] == {"ui": [["1-a", "2-b", "3-c"]], "api": [["1-a"]]}
         and r["retry_res"] == [["1-a", True], ["2-b", None], ["3-c", True]]),
        ("ids the file input cannot assign go straight to the API", r["letters_calls"] == {"ui": [], "api": [["a", "b"]]}),
        ("contest.penalty: 2 wrong, 60 s extra → 30 s each, emitted once", r["pen_n"] == 1
         and r["pen"] == {"extra_ms": 60000, "wrong": 2, "per_wrong_s": 30.0}),
        ("contest.penalty: timeMs = elapsed → 0 s per wrong (free)", r["pen_free"] == 0.0),
        ("contest.penalty: nothing passed / timeMs 0 → no event", r["pen_none"] == 0),
        ("view banner: none at first, then the human.ask (events after it do not hide it)",
         r["alert_none"] == {} and r["alert_ask"].get("type") == "human.ask" and "CAPTCHA" in r["alert_ask"].get("text", "")),
        ("view banner: a later health.failed replaces it; a `human` answer clears it",
         r["alert_health"].get("type") == "health.failed" and "process-died" in r["alert_health"]["text"]
         and r["alert_answered"] == {}),
    ]
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    ok = all(c for _, c in checks)
    print("ALL PASS" if ok else f"SOME FAILED {json.dumps(r)}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
