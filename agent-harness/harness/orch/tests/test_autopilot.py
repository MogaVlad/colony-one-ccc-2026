"""autopilot + pre-dispatch with a fake `./ccc` (verify / pack / web submit) in temp run/levels dirs (no herdr, no browser).

    .venv/bin/python -m harness.orch.tests.test_autopilot     (also a step of ./ccc selftest --offline)

Covers: pre-dispatch once on level.ready (not on a rerun, not on a passed level) and the orchestrator's dispatch
turning into "brief ready" updates (per worker; mode change; stand-down for a SKIP job); SUBMIT-READY on EXACT /
THRESHOLD → pack + submit + autopilot.submitted; OPTIMIZE / INTERACTIVE / UNKNOWN and DISAGREE left to the
orchestrator; policy ask, auth.lost, a pilot hold block it; files byte-identical to a WRONG upload are never resubmitted
(all → skip, some → --only the changed ones); candidates during a verify coalesce into one more pass.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import threading
import time

if __name__ == "__main__" and not os.environ.get("CCC_TEST_AP_TMP"):  # isolate before harness.config is imported
    tmp = tempfile.mkdtemp(prefix="ccc-test-ap-")
    os.environ.update(CCC_RUN_DIR=f"{tmp}/run", CCC_LEVELS_DIR=f"{tmp}/levels", CCC_STATE_FILE=f"{tmp}/STATE.md",
                      CCC_TEST_AP_TMP=tmp, CCC_NO_HERDR="1", CCC_CDP_PORT="9390")
    os.execv(sys.executable, [sys.executable, "-m", "harness.orch.tests.test_autopilot"])

from harness import events  # noqa: E402
from harness.bridge import common as BC  # noqa: E402
from harness.orch import autopilot as AP  # noqa: E402
from harness.orch import level  # noqa: E402
from harness.orch.common import level_dir, now_iso, read_json, update_level, write_json  # noqa: E402

FAILS: list[str] = []


def check(cond, what: str) -> bool:
    print(("PASS  " if cond else "FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)
    return bool(cond)


class FakeCcc:
    """verify writes report.json (self.verdict); pack writes MANIFEST.json + history from self.outputs[file_id];
    web submit records the call and emits submit.result per file (self.correct[file_id])."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.verdict, self.cand = "SUBMIT-READY", "w2-fast"
        self.outputs = {"1-a": "A1", "2-b": "B1"}
        self.correct = {"1-a": True, "2-b": True}
        self.verify_delay = 0.0
        self.scores: dict[str, float | None] = {}  # OPTIMIZE: per-file SCORE= of `pack best`
        self.rows: list[dict] = []  # report.json "cands" (corroboration: sig / oracle per candidate)
        self.platform_msg: str | None = None  # OPTIMIZE: the platform's own wording, no score field (another scale)
        self.web_rc: int | None = None  # 3 = the bridge's "NETWORK DOWN": no upload, no verdict
        self.probes: dict[str, list[dict]] = {}  # probe candidates per file id (final.probe_candidates is patched)

    def __call__(self, args, timeout):
        self.calls.append(list(args))
        n = int(args[1]) if len(args) > 1 and args[1].isdigit() else int(args[2])
        L = level_dir(n)
        if args[0] == "dispatch":
            res = level.dispatch(n, pre="--pre" in args, no_send=True)
            return 0, "\n".join(f"  {w} {k} {f} {r}" for w, k, f, r in res)
        if args[0] == "verify":
            time.sleep(self.verify_delay)
            write_json(L / "verify" / "report.json", {"verdict": self.verdict, "cand": self.cand, "cands": self.rows,
                                                       "action": f"./ccc pack {n} {self.cand}", "note": ""})
            return 0, f"level verdict: {self.verdict}"
        if args[0] == "pack":
            only = args[args.index("--only") + 1].split(",") if "--only" in args else list(self.outputs)
            picks = dict(x.split("=", 1) for x in args[args.index("--pick") + 1].split(",")) if "--pick" in args else {}
            files = [{"file_id": f, "name": f"out_level-{n}_{f}.txt", "source_cand": args[2], "metric": self.scores.get(f),
                      "sha1": hashlib.sha1(self.outputs[f].encode()).hexdigest()[:10]} for f in only if f not in picks]
            for f, src in picks.items():  # --pick FILE_ID=SOURCE: a probe upload
                pr = next(p for p in self.probes.get(f, []) if p["source"] == src)
                files.append({"file_id": f, "name": f"out_level-{n}_{f}.txt", "source_cand": src,
                              "metric": pr.get("est"), "sha1": pr["sha1"], "probe": True})
            man = {"level": n, "cand": args[2], "gate_pass": True, "forced": False, "packed_at": now_iso(),
                   "packed_epoch": time.time(), "files": files}
            write_json(L / "submit" / "MANIFEST.json", man)
            write_json(L / "submit" / "history" / f"{time.time_ns()}-{args[2]}.json", man)
            return 0, "packed"
        if args[0] == "web":
            if self.web_rc == 3:
                return 3, "NETWORK DOWN (net.down; no capability.fail): submit could not reach the portal"
            man = read_json(L / "submit" / "MANIFEST.json")
            time.sleep(0.01)
            for f in man["files"]:
                ok = self.correct[f["file_id"]]  # None: a bridge error (HTTP 500 / no verdict seen), not a verdict
                msg = self.platform_msg or ("ok" if ok else "WRONG" if ok is False else "HTTP 500: Bad gateway")
                events.emit("submit.result", level=n, file_id=f["file_id"], file=f"levels/l{n}/submit/{f['name']}",
                            correct=ok, message=msg, score=None if self.platform_msg else f.get("metric"),
                            **({"error": True} if ok is None else {}))
            return (0 if all(self.correct[f["file_id"]] for f in man["files"]) else 2), "submitted"
        return 1, "?"


def wait_for(fn, timeout: float = 5) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline and not fn():
        time.sleep(0.1)


def mk_level(n: int, mode: str) -> None:
    L = level_dir(n)
    (L / "in").mkdir(parents=True, exist_ok=True)
    write_json(L / "level.json", {"level": n, "mode": mode, "mode_hint": mode, "detected_at": now_iso(),
                                  "inputs": [f"in/in_level-{n}_1-a.txt", f"in/in_level-{n}_2-b.txt"], "examples": []})


def kinds(res) -> dict[str, str]:
    return {w: k for w, k, _, _ in res}


def evs(t: str, seq: int, n: int) -> list[dict]:
    return [e for e in events.read(after=seq, types=[t]) if e.get("level") == n]


def cand_ev(n: int, w: str = "w2-fast") -> dict:
    return {"type": "worker.status", "level": n, "worker": w, "state": "candidate", "ts": now_iso()}


def main() -> int:
    fake = FakeCcc()
    AP.run_ccc = fake
    # the OPTIMIZE checks below submit back to back: the 30 s upload queue has its own section at the end
    queue_wait = AP.Autopilot.queue_wait
    AP.Autopilot.queue_wait = lambda self, n: 0.0
    ap = AP.Autopilot()

    # ---- pre-dispatch
    mk_level(1, "EXACT")
    seq = events.last_seq()
    ap.on_ready({"type": "level.ready", "level": 1, "mode_hint": "EXACT", "ts": now_iso()})
    T = level_dir(1) / "tasks"
    pre = evs("autopilot.predispatched", seq, 1)
    task = (T / "w2-fast.md").read_text() if (T / "w2-fast.md").exists() else ""
    check(pre and (T / ".predispatch.json").exists() and "no brief.md yet" in task
          and "--pre" in fake.calls[-1] and pre[-1]["since_ready_s"] < 10,
          f"level.ready → pre-dispatch: generic EXACT tasks, no brief yet ({pre[-1]['since_ready_s'] if pre else '-'} s)")
    n_calls = len(fake.calls)
    ap.on_ready({"type": "level.ready", "level": 1, "rerun": True, "ts": now_iso()})
    ap.on_ready({"type": "level.ready", "level": 1, "ts": now_iso()})
    check(len(fake.calls) == n_calls, "pre-dispatch once: a rerun level.ready or a second one does nothing")
    (level_dir(1) / "brief.md").write_text("mode: EXACT\nfast: no\n## Task\nsort\n")
    res = level.dispatch(1, only=["w2-fast"], no_send=True)
    check(kinds(res).get("w2-fast") == "brief", "orchestrator dispatch --only w2-fast → its 'brief ready' update")
    res = level.dispatch(1, no_send=True)
    k = kinds(res)
    check(k.get("w2-fast") == "task" and k.get("w1-forensics") == "brief" and k.get("w4-detective") == "brief",
          f"full dispatch → 'brief ready' for the others, w2-fast already had it ({k})")
    check(all(r == "task" for w, r in kinds(level.dispatch(1, no_send=True)).items() if w != "pilot"),
          "after the brief-ready round, dispatches are plain task nudges again")
    mk_level(2, "EXACT")
    ap.on_ready({"type": "level.ready", "level": 2, "ts": now_iso()})
    (level_dir(2) / "brief.md").write_text("mode: THRESHOLD\nfast: yes\nmetric: rmse\nthreshold: 3\n## Task\nx\n")
    res = level.dispatch(2, no_send=True)
    k = kinds(res)
    msgs = (level_dir(2) / "tasks" / "dispatch.log").read_text()
    check(k.get("w2-fast") == "brief_mode" and "mode is THRESHOLD (guessed EXACT)" in msgs,
          "brief changed the mode → 'brief ready, mode is THRESHOLD (guessed EXACT): read … it replaces your task'")
    check("w3-model" in k and "not needed on this level" in msgs,
          "fast path: w3-model (pre-dispatched) is told to stand down")
    mk_level(9, "EXACT")
    (level_dir(9) / "brief.md").write_text("mode: EXACT\nhard: yes\n## Task\nx\n")
    level.dispatch(9, no_send=True)
    T9 = level_dir(9) / "tasks"
    t2, t5, t1, t4 = ((T9 / f"{w}.md").read_text() for w in ("w2-fast", "w5-judge", "w1-forensics", "w4-detective"))
    check("hard: yes" in t2 and "**Solvers**" in t2 and "## 3. Speed rules" in t2 and "**w5-judge**" in t5
          and "## 1. Recognise the type" in t1 and "**w4-detective**" in t4 and "**Solvers**" not in t5,
          "hard: yes → tasks say so and carry the playbook's section per role (solvers / w5 / w1 / w4)")
    (level_dir(9) / "brief.md").write_text("mode: EXACT\nhard: no\n## Task\nx\n")
    level.dispatch(9, no_send=True)
    t2 = (T9 / "w2-fast.md").read_text()
    check("hard: no" in t2 and "HARD level" not in t2, "hard: no → no playbook section")
    mk_level(3, "EXACT")
    events.emit("level.passed", level=3)
    n_calls = len(fake.calls)
    ap.on_ready({"type": "level.ready", "level": 3, "ts": now_iso()})
    check(len(fake.calls) == n_calls, "no pre-dispatch for a level that already passed")

    # ---- autosubmit
    mk_level(4, "EXACT")
    seq = events.last_seq()
    fake.calls.clear()
    r = ap.autosubmit(4, cand_ev(4))
    sub = evs("autopilot.submitted", seq, 4)
    check(r and [c[0] for c in fake.calls] == ["verify", "pack", "web"] and sub and sub[-1]["files"] == ["1-a", "2-b"]
          and "since_candidate_s" in sub[-1] and evs("autopilot.verdict", seq, 4)[-1]["verdict"] == "SUBMIT-READY",
          f"EXACT + SUBMIT-READY → verify, pack, submit; autopilot.submitted ({sub[-1]['since_candidate_s'] if sub else '-'} s)")
    for i, mode in enumerate(("INTERACTIVE", "UNKNOWN")):
        mk_level(10 + i, mode)
    fake.calls.clear()
    for i in range(2):
        ap.autosubmit(10 + i, cand_ev(10 + i))
    check(fake.calls == [] and all(evs("autopilot.skipped", seq, 10 + i) for i in range(2)),
          "INTERACTIVE / UNKNOWN: not even verify; skipped for the orchestrator")

    # ---- OPTIMIZE: the first all-valid set, then strict per-file improvements over the ACCEPTED scores
    mk_level(20, "OPTIMIZE")
    fake.cand, fake.correct, fake.outputs = "best", {"1-a": True, "2-b": True}, {"1-a": "a", "2-b": "b"}
    fake.scores = {"1-a": 10.0, "2-b": None}
    ap.autosubmit(20, cand_ev(20))
    no_score = "no SCORE=" in evs("autopilot.skipped", seq, 20)[-1]["reason"]
    fake.scores["2-b"] = 20.0
    ap.autosubmit(20, cand_ev(20))
    first = evs("autopilot.submitted", seq, 20)
    fake.scores, fake.outputs = {"1-a": 12.0, "2-b": 20.0}, {"1-a": "a2", "2-b": "b2"}
    fake.calls.clear()
    ap.autosubmit(20, cand_ev(20))
    second = evs("autopilot.submitted", seq, 20)
    packs = [c for c in fake.calls if c[0] == "pack"]
    fake.scores, fake.outputs = {"1-a": 11.0, "2-b": 19.0}, {"1-a": "a3", "2-b": "b3"}
    ap.autosubmit(20, cand_ev(20))
    check(no_score and first and first[-1]["files"] == ["1-a", "2-b"] and len(second) == 2
          and second[-1]["files"] == ["1-a"] and packs[-1][-2:] == ["--only", "1-a"]
          and second[-1]["scores"] == {"1-a": {"local": 12.0, "accepted": 10.0}}
          and "no strict improvement" in evs("autopilot.skipped", seq, 20)[-1]["reason"],
          "OPTIMIZE: needs SCORE= on every file; first set all files; then only 1-a (12 > 10, 2-b 20 = 20 not resent); "
          "worse/equal → skipped")
    mk_level(21, "OPTIMIZE")
    update_level(21, score_dir="min")
    fake.scores, fake.outputs = {"1-a": 10.0, "2-b": 10.0}, {"1-a": "m1", "2-b": "m2"}
    ap.autosubmit(21, cand_ev(21))
    fake.scores, fake.outputs = {"1-a": 9.0, "2-b": 11.0}, {"1-a": "m3", "2-b": "m4"}
    ap.autosubmit(21, cand_ev(21))
    sub = evs("autopilot.submitted", seq, 21)
    check(len(sub) == 2 and sub[-1]["files"] == ["1-a"], "OPTIMIZE score_dir min: 9 < 10 resubmitted, 11 > 10 not")
    # ---- scored FINAL level: strict improvements still go in after level.passed; a scored non-final level stops
    from harness.orch import burst as B
    orig_count = B.level_count
    subs = {}
    for n, count in ((22, 22), (23, 30)):
        B.level_count = lambda c=count: c
        mk_level(n, "OPTIMIZE")
        fake.scores, fake.outputs = {"1-a": 10.0, "2-b": 10.0}, {"1-a": f"f{n}a", "2-b": f"f{n}b"}
        ap.autosubmit(n, cand_ev(n))
        events.emit("level.passed", level=n)
        fake.scores, fake.outputs = {"1-a": 12.0, "2-b": 10.0}, {"1-a": f"g{n}a", "2-b": f"g{n}b"}
        ap.autosubmit(n, cand_ev(n))
        subs[n] = evs("autopilot.submitted", seq, n)
    B.level_count = orig_count
    check(len(subs[22]) == 2 and subs[22][-1]["files"] == ["1-a"] and len(subs[23]) == 1,
          "scored FINAL level: 1-a 12 > 10 submitted after level.passed; scored non-final level: nothing after the pass")
    fake.cand, fake.scores = "w2-fast", {}
    mk_level(5, "THRESHOLD")
    fake.verdict = "DISAGREE"
    fake.calls.clear()
    ap.autosubmit(5, cand_ev(5))
    v = evs("autopilot.verdict", seq, 5)
    check([c[0] for c in fake.calls] == ["verify"] and v and v[-1]["verdict"] == "DISAGREE",
          "DISAGREE: autopilot.verdict for the orchestrator, no pack / submit")
    fake.verdict = "SUBMIT-READY"
    from harness.orch import policy as _pol
    real_cfg = _pol.cfg
    _pol.cfg = lambda: {**real_cfg(), "policy": {"submit": "ask"}}
    fake.calls.clear()
    ap.autosubmit(5, cand_ev(5))
    _pol.cfg = real_cfg
    check("pack" not in [c[0] for c in fake.calls] and "policy" in evs("autopilot.skipped", seq, 5)[-1]["reason"],
          "submit policy ask: no pack / submit")
    events.emit("auth.lost", detail="test")
    fake.calls.clear()
    ap.autosubmit(5, cand_ev(5))
    blocked = "web" not in [c[0] for c in fake.calls] and "auth.lost" in evs("autopilot.hold", seq, 5)[-1]["reason"]
    ap.retry_held()
    still = "web" not in [c[0] for c in fake.calls] and 5 in ap.held
    events.emit("auth.restored")
    ap.held.pop(5, None)
    BC.set_hold("pilot", 1)
    fake.calls.clear()
    ap.autosubmit(5, cand_ev(5))
    held = "web" not in [c[0] for c in fake.calls] and "held by pilot" in evs("autopilot.hold", seq, 5)[-1]["reason"]
    BC.release_hold()
    ap.retry_held()  # round 10: the moment the pilot lets go, autopilot submits by itself
    deadline = time.time() + 5
    while time.time() < deadline and not evs("autopilot.submitted", seq, 5):
        time.sleep(0.1)
    check(blocked and still and held and evs("autopilot.submitted", seq, 5),
          "auth.lost / a pilot hold: never submits while blocked (autopilot.hold), submits by itself once it clears")

    # ---- never resubmit unchanged after WRONG
    mk_level(6, "EXACT")
    fake.outputs, fake.correct = {"1-a": "A1", "2-b": "B1"}, {"1-a": False, "2-b": False}
    ap.autosubmit(6, cand_ev(6))
    fake.calls.clear()
    seq = events.last_seq()
    ap.autosubmit(6, cand_ev(6))
    check("web" not in [c[0] for c in fake.calls] and "unchanged after WRONG" in evs("autopilot.skipped", seq, 6)[-1]["reason"],
          "WRONG, then the same bytes again → skipped, nothing uploaded")
    fake.outputs["2-b"] = "B2"
    fake.correct["2-b"] = True
    fake.calls.clear()
    ap.autosubmit(6, cand_ev(6))
    packs = [c for c in fake.calls if c[0] == "pack"]
    sub = evs("autopilot.submitted", seq, 6)
    check(len(packs) == 2 and packs[1][-2:] == ["--only", "2-b"] and sub and sub[-1]["files"] == ["2-b"],
          "one file changed → re-pack --only 2-b, only it is uploaded")

    # ---- review fixes 2026-10-22: bridge errors, network outages, OPTIMIZE local baseline, insight scope, improve all
    mk_level(70, "EXACT")
    fake.cand, fake.outputs, fake.correct = "w2-fast", {"1-a": "E1", "2-b": "E2"}, {"1-a": None, "2-b": None}
    seq = events.last_seq()
    ap.autosubmit(70, cand_ev(70))
    fake.correct = {"1-a": True, "2-b": True}
    ap.autosubmit(70, cand_ev(70))
    sub = evs("autopilot.submitted", seq, 70)
    check(len(sub) == 2 and sub[-1]["files"] == ["1-a", "2-b"] and AP.wrong_files(70) == set()
          and not any("unchanged after WRONG" in e["reason"] for e in evs("autopilot.skipped", seq, 70)),
          "a bridge error result (correct null, error: HTTP 500 / no verdict seen) is not WRONG: the same bytes go again")

    from harness.bridge import net
    mk_level(71, "EXACT")
    fake.outputs = {"1-a": "N1", "2-b": "N2"}
    net.mark_down("test: wifi gone")
    seq = events.last_seq()
    fake.calls.clear()
    ap.autosubmit(71, cand_ev(71))
    h = evs("autopilot.hold", seq, 71)
    held_net = ("web" not in [c[0] for c in fake.calls] and h and "network down" in h[-1]["reason"]
                and h[-1].get("wait_s") == AP.NET_MAX_HOLD_S)
    ap.retry_held()
    still = 71 in ap.held and not evs("autopilot.submitted", seq, 71)
    net.mark_up("test")
    ap.retry_held()
    wait_for(lambda: evs("autopilot.submitted", seq, 71))
    check(held_net and still and evs("autopilot.submitted", seq, 71),
          "net.down: autopilot holds the submission (30 min), net.up: it submits by itself")
    mk_level(72, "EXACT")
    fake.outputs, fake.web_rc = {"1-a": "M1", "2-b": "M2"}, 3
    seq = events.last_seq()
    ap.autosubmit(72, cand_ev(72))
    lost = (evs("autopilot.submitted", seq, 72)[-1]["rc"] == 3 and (ap.held.get(72) or {}).get("kind") == "blocked"
            and "network down during the upload" in evs("autopilot.hold", seq, 72)[-1]["reason"])
    fake.web_rc = None
    ap.retry_held()  # the network is up again (the bridge never marked it down): sent again at once
    wait_for(lambda: len(evs("autopilot.submitted", seq, 72)) == 2)
    sub = evs("autopilot.submitted", seq, 72)
    check(lost and len(sub) == 2 and sub[-1]["rc"] == 0 and 72 not in ap.held and 72 not in ap.net_tries,
          "an upload lost to the network (web submit rc 3) is held and sent again once the network answers")
    mk_level(73, "EXACT")
    fake.outputs, fake.web_rc = {"1-a": "L1", "2-b": "L2"}, 3
    for _ in range(AP.NET_MAX_TRIES + 1):
        ap.held.pop(73, None)
        ap.autosubmit(73, cand_ev(73))
    fake.web_rc = None
    ap.held.pop(73, None)
    check("uploads lost in a row" in evs("autopilot.skipped", seq, 73)[-1]["reason"],
          f"network: after {AP.NET_MAX_TRIES} lost uploads in a row the orchestrator takes over (no endless loop)")

    mk_level(74, "OPTIMIZE")
    fake.cand, fake.correct, fake.platform_msg = "best", {"1-a": True, "2-b": True}, "Accuracy 91.2% (needs 90%)"
    seq = events.last_seq()
    for sc, out in (((0.80, 0.70), ("o1", "o2")), ((0.85, 0.70), ("o3", "o4")), ((0.84, 0.69), ("o5", "o6"))):
        fake.scores, fake.outputs = dict(zip(("1-a", "2-b"), sc)), dict(zip(("1-a", "2-b"), out))
        ap.autosubmit(74, cand_ev(74))
    fake.platform_msg = None
    sub = evs("autopilot.submitted", seq, 74)
    check(len(sub) == 2 and sub[-1]["files"] == ["1-a"] and sub[-1]["scores"] == {"1-a": {"local": 0.85, "accepted": 0.8}}
          and "no strict improvement" in evs("autopilot.skipped", seq, 74)[-1]["reason"],
          "OPTIMIZE: the baseline is OUR local score of the accepted upload (0.85 > 0.80), never the platform's "
          "'Accuracy 91.2%' (another scale)")

    events.emit("level.ready", level=75)
    acc1 = {"metric": "accuracy", "threshold": 1.0}
    off = {k: AP.insight_hold(75, lv, "w2-fast", "w2-fast") for k, lv in (
        ("EXACT", {"mode": "EXACT", **acc1}), ("fast", {"mode": "THRESHOLD", "fast": True, **acc1}),
        ("insight: no", {"mode": "THRESHOLD", "insight": False, **acc1}))}
    on = (AP.insight_hold(75, {"mode": "THRESHOLD", **acc1}, "w2-fast", "w2-fast"),
          AP.insight_hold(75, {"mode": "EXACT", "insight": True}, "w2-fast", "w2-fast"))
    check(all(v is None for v in off.values()) and all(on),
          f"insight-first: no hold on EXACT accuracy-1.0 guesses, fast levels or brief 'insight: no' ({off}); "
          "still on THRESHOLD accuracy 1.0 and on brief 'insight: yes'")

    B.level_count = lambda: 100  # level 76 is not the final level
    mk_level(76, "OPTIMIZE")
    seq = events.last_seq()
    fake.scores, fake.outputs = {"1-a": 10.0, "2-b": 10.0}, {"1-a": "h1", "2-b": "h2"}
    ap.autosubmit(76, cand_ev(76))
    events.emit("level.passed", level=76)
    fake.scores, fake.outputs = {"1-a": 12.0, "2-b": 10.0}, {"1-a": "h3", "2-b": "h4"}
    ap.autosubmit(76, cand_ev(76))
    n_final = len(evs("autopilot.submitted", seq, 76))
    write_json(_pol.OVERRIDE, {"improve_after_pass": "all"})
    ap.autosubmit(76, cand_ev(76))
    _pol.OVERRIDE.unlink()
    B.level_count = orig_count
    sub = evs("autopilot.submitted", seq, 76)
    check(n_final == 1 and len(sub) == 2 and sub[-1]["files"] == ["1-a"],
          "improve_after_pass 'all' (run/policy.json): a passed NON-final OPTIMIZE level still gets strict improvements")

    mk_level(77, "OPTIMIZE")
    C77 = level_dir(77) / "cand"
    for d, t in (("w3-model", 1000), ("w3-model.lgbm", 2000), ("w3-modelx", 3000)):
        (C77 / d).mkdir(parents=True)
        (C77 / d / "solve.py").write_text("print(1)\n")
        os.utime(C77 / d / "solve.py", (t, t))
    pick = AP.Autopilot.fast_cand(77, "w3-model")
    fake.verdict = "WAIT"
    fake.calls.clear()
    ap.autosubmit(77, cand_ev(77, "w3-model"))
    verifies = [c for c in fake.calls if c[0] == "verify"]
    fake.verdict, fake.cand, fake.scores = "SUBMIT-READY", "w2-fast", {}
    check(pick == "w3-model.lgbm" and verifies == [["verify", "77", "--cand", "w3-model.lgbm", "--json"]],
          f"fast path takes the worker's newest variant dir ({pick}); OPTIMIZE verifies only it, no full-verify "
          f"fallback ({verifies})")

    # ---- insight-first: 100 % levels hold non-w4 candidates until HYPOTHESES.md or 12 min after level.ready
    mk_level(30, "THRESHOLD")
    update_level(30, metric="accuracy", threshold=1.0)
    events.emit("level.ready", level=30, mode_hint="THRESHOLD")
    fake.correct, fake.outputs, fake.cand = {"1-a": True, "2-b": True}, {"1-a": "i1", "2-b": "i2"}, "w2-fast"
    seq = events.last_seq()
    ap.autosubmit(30, cand_ev(30, "w2-fast"))
    held = not evs("autopilot.submitted", seq, 30) and "insight-first hold" in evs("autopilot.skipped", seq, 30)[-1]["reason"]
    ap.retry_held()
    still = not evs("autopilot.submitted", seq, 30)
    (level_dir(30) / "detective").mkdir(parents=True)
    (level_dir(30) / "detective" / "HYPOTHESES.md").write_text("exact answer: no — the data is noisy\n")
    ap.retry_held()
    deadline = time.time() + 5
    while time.time() < deadline and not evs("autopilot.submitted", seq, 30):
        time.sleep(0.1)
    check(held and still and evs("autopilot.submitted", seq, 30),
          "insight-first: accuracy 1.0 → w2-fast held (autopilot.skipped insight-first hold) until HYPOTHESES.md "
          "'exact answer: …', then submitted by the retry")
    mk_level(31, "EXACT")
    update_level(31, insight=True)
    fake.cand = "w4-detective"
    seq = events.last_seq()
    ap.autosubmit(31, cand_ev(31, "w4-detective"))
    w4_ok = bool(evs("autopilot.submitted", seq, 31))
    mk_level(32, "EXACT")
    update_level(32, insight=True, ready_at="2020-01-01T00:00:00Z")
    fake.cand = "w2-fast"
    ap.autosubmit(32, cand_ev(32))
    check(w4_ok and evs("autopilot.submitted", seq, 32) and level.parse_brief("insight: yes\n").get("insight") is True,
          "insight-first: w4's own candidate goes at once; past 12 min the hold lifts; brief 'insight: yes' parses")
    fake.cand = "w2-fast"

    # ---- round 8: the UI-MAP line in every task, the ui.tour nudge, the ui-map hold
    t1 = (level_dir(1) / "tasks" / "w2-fast.md").read_text()
    check("Hidden rules: " in t1 and "/l1/UI-MAP.md (the UI tour writes it within ~15 s" in t1,
          "every task carries the fixed 'Hidden rules: levels/lN/UI-MAP.md …' line")
    mk_level(40, "EXACT")
    ap.on_ready({"type": "level.ready", "level": 40, "ts": now_iso()})
    tour = events.emit("ui.tour", level=40, new_info_count=3, map="levels/l40/UI-MAP.md")
    r = ap.on_ui_tour(tour) or {}
    log40 = (level_dir(40) / "tasks" / "dispatch.log").read_text()
    check(set(r.get("sent", {})) == {"w2-fast", "w3-model", "w4-detective"} and "ui w2-fast" in log40
          and "3 NEW-INFO items a human sees in the UI" in log40 and ap.on_ui_tour(tour) is None
          and evs("autopilot.ui_nudge", tour["seq"] - 1, 40),
          "ui.tour with NEW-INFO → one nudge per solver with a task (not w1/w5), once; autopilot.ui_nudge")

    def status(n, w, ts):
        write_json(level_dir(n) / "status" / f"{w}.json", {"worker": w, "level": n, "state": "candidate", "updated": ts})

    def wait_free(n):
        deadline = time.time() + 5
        while time.time() < deadline and (n in ap.busy):
            time.sleep(0.1)

    import datetime as _dt

    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    fake.correct, fake.outputs, fake.cand = {"1-a": True, "2-b": True}, {"1-a": "u1", "2-b": "u2"}, "w2-fast"
    # free uploads (penalty 0, the default): no ui-map hold at all (round 9: it cost 61 s on a right candidate)
    from harness.orch import policy as _pol0
    _pol0.set_penalty(0)
    mk_level(47, "EXACT")
    events.emit("ui.tour", level=47, new_info_count=2)
    status(47, "w2-fast", iso(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=5)))
    seq = events.last_seq()
    ap.autosubmit(47, cand_ev(47))
    check(evs("autopilot.submitted", seq, 47) and not evs("autopilot.hold", seq, 47),
          "penalty 0: a candidate marked right after the UI tour goes at once (no ui-map hold)")
    # with a penalty the ui-map hold applies (corroboration stubbed: this checks only the ui hold)
    _pol0.set_penalty(30)
    _corr = AP.corroborated
    AP.corroborated = lambda n, lv, rep: "stub"
    for n in (41, 42):
        mk_level(n, "EXACT")
        events.emit("ui.tour", level=n, new_info_count=2)
        status(n, "w2-fast", iso(_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(seconds=5)))
    seq = events.last_seq()
    ap.autosubmit(41, cand_ev(41))
    held = (not evs("autopilot.submitted", seq, 41)
            and evs("autopilot.hold", seq, 41)[-1]["reason"] == "ui-map: author has not re-marked since the UI tour")
    status(41, "w2-fast", iso(_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=30)))
    ap.retry_held()
    wait_free(41)
    check(held and evs("autopilot.submitted", seq, 41), "ui-map hold: the author re-marks after the tour → submitted")
    ap.autosubmit(42, cand_ev(42))
    ap.held[42]["until"] = time.time() - 1  # the 60 s max hold is over
    ap.retry_held()
    wait_free(42)
    check(evs("autopilot.submitted", seq, 42), "ui-map hold: after its 60 s maximum it submits anyway")
    AP.corroborated = _corr
    _pol0.set_penalty(0)
    # fast path: the first pass of an EXACT level verifies only the arriving candidate (verify --cand)
    mk_level(48, "EXACT")
    (level_dir(48) / "cand" / "w2-fast").mkdir(parents=True, exist_ok=True)
    (level_dir(48) / "cand" / "w2-fast" / "solve.py").write_text("print('x')\n")
    fake.calls.clear()
    seq = events.last_seq()
    ap.autosubmit(48, cand_ev(48))
    vcalls = [c for c in fake.calls if c[0] == "verify"]
    check(vcalls and vcalls[0][-3:] == ["--cand", "w2-fast", "--json"] and len(vcalls) == 1 and evs("autopilot.submitted", seq, 48),
          f"fast path: first pass verifies only the arriving candidate ({vcalls}) and submits")

    # ---- penalty-aware submits
    from harness.orch import policy
    policy.set_penalty(30)
    one = [{"cand": "w2-fast", "author": "w2-fast", "sig": "s1", "gate_pass": True, "oracle": "-"}]
    for n in (43, 44, 45):
        mk_level(n, "EXACT")
    mk_level(46, "OPTIMIZE")
    seq = events.last_seq()
    fake.rows = one
    ap.autosubmit(43, cand_ev(43))
    h = evs("autopilot.hold", seq, 43)
    pen_held = not evs("autopilot.submitted", seq, 43) and h and h[-1]["reason"] == "penalty: waiting for corroboration"
    fake.rows = one + [{"cand": "w3-model", "author": "w3-model", "sig": "s1", "gate_pass": True, "oracle": "-"}]
    ap.autosubmit(43, cand_ev(43, "w3-model"))
    check(pen_held and h[-1]["wait_s"] == 30 and evs("autopilot.submitted", seq, 43),
          "penalty 30 s: a single unverified candidate waits (autopilot.hold); a 2nd author's identical outputs → submit")
    fake.rows = [{**one[0], "oracle": "5/5"}]
    ap.autosubmit(44, cand_ev(44))
    fake.rows = one
    ap.autosubmit(45, cand_ev(45))
    ap.held[45]["until"] = time.time() - 1
    ap.retry_held()
    wait_free(45)
    fake.scores, fake.cand = {"1-a": 5.0, "2-b": 6.0}, "best"
    ap.autosubmit(46, cand_ev(46))
    fake.scores, fake.cand, fake.rows = {}, "w2-fast", []
    check(evs("autopilot.submitted", seq, 44) and evs("autopilot.submitted", seq, 45) and evs("autopilot.submitted", seq, 46)
          and not evs("autopilot.hold", seq, 46),
          "penalty: oracle PASS submits at once; the hold expires into a submit; OPTIMIZE is not held")
    import subprocess as _sp
    cp = _sp.run([str(AP.ROOT / "ccc"), "policy", "penalty", "45"], capture_output=True, text=True, timeout=60)
    cp2 = _sp.run([str(AP.ROOT / "ccc"), "policy"], capture_output=True, text=True, timeout=60)
    check(cp.returncode == 0 and policy.penalty_s() == 45 and "wrong_penalty_s  45" in cp2.stdout
          and "run/policy.json" in cp2.stdout and events.read(after=seq, types=["policy.changed"]),
          "./ccc policy penalty 45 → run/policy.json + policy.changed; ./ccc policy shows it and its source")
    policy.set_penalty(0)

    # ---- non-solver roles; ERROR always carries a reason
    mk_level(15, "EXACT")
    fake.calls.clear()
    ap.on_candidate(cand_ev(15, "w5-judge"))
    time.sleep(0.3)
    no_verify = "verify" not in [c[0] for c in fake.calls]
    (level_dir(15) / "cand" / "w5-judge.blend").mkdir(parents=True)
    ap.on_candidate(cand_ev(15, "w5-judge"))
    deadline = time.time() + 5
    while time.time() < deadline and 15 in ap.busy:
        time.sleep(0.1)
    check(no_verify and "verify" in [c[0] for c in fake.calls],
          "w5-judge 'candidate' without cand/w5-judge*/ ignored; with cand/w5-judge.blend/ it counts")
    real_ccc = AP.run_ccc
    AP.run_ccc = lambda args, timeout: (2, "Traceback …\nOrchError: boom in verify") if args[0] == "verify" else real_ccc(args, timeout)
    seq = events.last_seq()
    ap.autosubmit(15, cand_ev(15))
    AP.run_ccc = real_ccc
    v = evs("autopilot.verdict", seq, 15)
    check(v and v[-1]["verdict"] == "ERROR" and "rc=2" in v[-1]["note"] and "boom in verify" in v[-1]["note"],
          f"a failed verify → ERROR with its reason ({v[-1]['note'][:60] if v else '-'})")

    # ---- coalescing
    mk_level(7, "EXACT")
    fake.outputs, fake.correct = {"1-a": "X", "2-b": "Y"}, {"1-a": True, "2-b": True}
    fake.verify_delay = 0.6
    fake.calls.clear()
    for w in ("w2-fast", "w3-model", "w4-detective"):
        ap.on_candidate(cand_ev(7, w))
        time.sleep(0.05)
    deadline = time.time() + 10
    while time.time() < deadline and 7 in ap.busy:
        time.sleep(0.1)
    check([c[0] for c in fake.calls].count("verify") == 2, "3 candidates during one verify → one more pass (2 verifies)")
    fake.verify_delay = 0.0

    # ---- the service loop: events in, actions out
    mk_level(8, "EXACT")
    update_level(8, mode="EXACT")
    stop = threading.Event()
    seq = events.last_seq()
    t = threading.Thread(target=_loop, args=(stop, seq), daemon=True)  # cursor fixed before the emit (no race)
    t.start()
    events.emit("level.ready", level=8, mode_hint="EXACT")
    t0 = time.time()
    while time.time() - t0 < 10 and not evs("autopilot.predispatched", seq, 8):
        time.sleep(0.1)
    pre_s = time.time() - t0
    events.emit("worker.status", level=8, worker="w2-fast", state="candidate", summary="v1")
    t1 = time.time()
    while time.time() - t1 < 10 and not evs("autopilot.submitted", seq, 8):
        time.sleep(0.1)
    sub_s = time.time() - t1
    stop.set()
    check(evs("autopilot.predispatched", seq, 8) and evs("autopilot.submitted", seq, 8),
          f"service loop: level.ready → pre-dispatched in {pre_s:.1f} s; candidate → submitted in {sub_s:.1f} s")

    probe_section(fake)

    # ---- OPTIMIZE upload queue: one batch per upload_every_s; an improvement inside the window waits (no event)
    #      and goes with the next batch without a verify; the batch carries the best known at send time
    AP.Autopilot.queue_wait = queue_wait
    from harness.orch import policy
    write_json(policy.OVERRIDE, {**(read_json(policy.OVERRIDE, {}) or {}), "upload_every_s": 1.5})
    ap = AP.Autopilot()
    mk_level(90, "OPTIMIZE")
    update_level(90, score_dir="min")
    fake.cand, fake.correct = "best", {"1-a": True, "2-b": True}
    fake.scores, fake.outputs = {"1-a": 10.0, "2-b": 10.0}, {"1-a": "q1", "2-b": "q2"}
    seq = events.last_seq()
    ap.autosubmit(90, cand_ev(90))
    first = evs("autopilot.submitted", seq, 90)
    fake.scores, fake.outputs = {"1-a": 9.0, "2-b": 10.0}, {"1-a": "q3", "2-b": "q4"}
    fake.calls.clear()
    ap.autosubmit(90, cand_ev(90))
    held = (ap.held.get(90) or {}).get("kind")
    quiet = not evs("autopilot.hold", seq, 90) and not evs("autopilot.skipped", seq, 90)
    no_web = "web" not in [c[0] for c in fake.calls]
    fake.scores, fake.outputs = {"1-a": 8.0, "2-b": 9.0}, {"1-a": "q5", "2-b": "q6"}  # better still, before the window ends
    fake.calls.clear()
    deadline = time.time() + 6
    while time.time() < deadline and len(evs("autopilot.submitted", seq, 90)) < 2:
        ap.retry_held()
        time.sleep(0.1)
    wait_for(lambda: 90 not in ap.busy)
    sub = evs("autopilot.submitted", seq, 90)
    calls = [c[0] for c in fake.calls]
    check(first and held == "queue" and quiet and no_web and len(sub) == 2 and "verify" not in calls
          and sub[-1]["files"] == ["1-a", "2-b"] and sub[-1]["scores"]["1-a"]["local"] == 8.0
          and time.time() - _ts_of(first[-1]) >= 1.4,
          f"upload queue: 1st batch at once; an improvement inside {1.5} s waits (hold 'queue', no event, no upload), "
          f"then ONE batch with the best at send time and no verify ({calls}; {sub[-1]['files'] if sub else '-'})")
    seq = events.last_seq()
    ap.on_candidate({"type": "worker.status", "level": 90, "worker": "pool", "state": "candidate", "pool": True,
                     "ts": now_iso()})
    deadline = time.time() + 6
    while time.time() < deadline:
        ap.retry_held()
        time.sleep(0.1)
        if 90 not in ap.busy and 90 not in ap.held:
            break
    check(not evs("autopilot.skipped", seq, 90) and not evs("autopilot.verdict", seq, 90)
          and not evs("autopilot.submitted", seq, 90),
          "pool pass with nothing better: quiet (no verdict / skipped event wakes the orchestrator), nothing uploaded")
    ap.busy.add(91)
    real = cand_ev(91)
    ap.on_candidate(real)
    ap.on_candidate({"type": "worker.status", "level": 91, "worker": "pool", "state": "candidate", "pool": True})
    check(ap.again.get(91) is real, "a pool / queue pass never replaces a real candidate waiting behind a verify")
    ap.busy.discard(91)
    ap.again.pop(91, None)
    real_ccc = AP.run_ccc
    AP.run_ccc = lambda args, timeout: (1, "pack: out/x.txt missing") if args[0] == "pack" else real_ccc(args, timeout)
    mk_level(92, "OPTIMIZE")
    ap.autosubmit(92, {"type": "worker.status", "level": 92, "worker": "pool", "state": "candidate", "queued": True,
                       "ts": now_iso()})
    AP.run_ccc = real_ccc
    h = ap.held.get(92) or {}
    check(h.get("kind") == "queue" and h["ev"].get("retries") == 1,
          "a queue pass whose pack failed re-holds itself (retry in 10 s) instead of dropping the improvement")
    ap.held.pop(92, None)

    # accepted_scores: a NaN local metric (the first batch packed before tests/check.py existed; mock rehearsal
    # 2026-10-23) must never count as accepted: NaN beats every later score and blocks every improvement
    n = 93
    mk_level(n, "OPTIMIZE")
    man = {"level": n, "cand": "best", "packed_at": now_iso(), "packed_epoch": time.time(),
           "files": [{"file_id": "1-a", "name": f"out_level-{n}_1-a.txt", "source_cand": "w2-fast",
                      "metric": float("nan"), "sha1": "0" * 10}]}
    write_json(level_dir(n) / "submit" / "history" / f"{time.time_ns()}-best.json", man)
    time.sleep(0.01)
    events.emit("submit.result", level=n, file_id="1-a", file=f"levels/l{n}/submit/out_level-{n}_1-a.txt",
                correct=True, message="ok", score=0.5)
    check(AP.accepted_scores(n, True) == {},
          f"accepted_scores: a NaN local metric (packed before check.py) is not an accepted score ({AP.accepted_scores(n, True)})")
    print(f"\nautopilot: {'all PASS' if not FAILS else f'{len(FAILS)} FAIL'}")
    return 1 if FAILS else 0


def probe_section(fake: FakeCcc) -> None:
    """Probe uploads (ML-scored OPTIMIZE: files without a check.py SCORE=, the website judges): a batch = the strict
    improvements + at most one never-uploaded probe per file every probe_every_s; nothing while rate-limited."""
    from harness.orch import final as FIN
    from harness.orch import policy
    over = read_json(policy.OVERRIDE, {}) or {}
    write_json(policy.OVERRIDE, {**over, "probe_every_s": 1.5})
    real_pc = FIN.probe_candidates
    FIN.probe_candidates = lambda n, lv=None, sent=None: {
        fid: [p for p in ps if (fid, p["sha1"]) not in (sent or set())] for fid, ps in fake.probes.items()}
    ap = AP.Autopilot()
    n = 95
    mk_level(n, "OPTIMIZE")
    update_level(n, score_dir="min")

    def pr(fid: str, src: str, sha: str, est: float | None = None) -> dict:
        return {"file_id": fid, "name": f"out_level-{n}_{fid}.txt", "source": src, "sha1": sha, "est": est, "mtime": 0.0}

    def batch() -> dict:
        m = read_json(level_dir(n) / "submit" / "MANIFEST.json", {}) or {}
        return {f["file_id"]: f["source_cand"] for f in m.get("files", [])}
    fake.cand, fake.correct, fake.probes = "best", {"1-a": True, "2-b": True}, {}
    fake.scores, fake.outputs = {"1-a": 10.0, "2-b": 10.0}, {"1-a": "r1", "2-b": "r2"}
    seq = events.last_seq()
    ap.autosubmit(n, cand_ev(n))
    time.sleep(1.6)
    fake.probes = {"1-a": [pr("1-a", "pool:x3", "p3")],
                   "2-b": [pr("2-b", "w4-detective", "p1", 0.5), pr("2-b", "pool:x2", "p2")]}
    fake.scores, fake.outputs = {"1-a": 9.0, "2-b": 10.0}, {"1-a": "r3", "2-b": "r4"}
    fake.calls.clear()
    ap.autosubmit(n, cand_ev(n))
    sub = evs("autopilot.submitted", seq, n)
    packs = [c for c in fake.calls if c[0] == "pack"]
    src = batch()
    check(len(sub) == 2 and "probes" not in sub[0] and sub[-1]["files"] == ["1-a", "2-b"]
          and sub[-1].get("probes") == ["2-b"] and src == {"1-a": "best", "2-b": "w4-detective"}
          and packs[-1][-4:] == ["--only", "1-a,2-b", "--pick", "2-b=w4-detective"]
          and sub[-1]["scores"]["2-b"].get("probe") and sub[-1]["scores"]["1-a"] == {"local": 9.0, "accepted": 10.0},
          f"probes: a batch = the strict improvement (1-a 9 < 10) + one probe for 2-b (its best estimate first; 1-a's "
          f"own probe waits: its improvement is in the batch) ({src})")
    fake.calls.clear()
    ap.autosubmit(n, {**cand_ev(n), "queued": True})
    held_cadence = "web" not in [c[0] for c in fake.calls] and not evs("autopilot.skipped", seq, n)
    time.sleep(1.6)
    ap.autosubmit(n, {**cand_ev(n), "queued": True})
    sub = evs("autopilot.submitted", seq, n)
    src = batch()
    check(held_cadence and len(sub) == 3 and sub[-1].get("probes") == ["1-a", "2-b"]
          and src == {"1-a": "pool:x3", "2-b": "pool:x2"},
          f"probe cadence: right after a batch nothing goes (quiet); {1.5} s later one probe per file, never the "
          f"uploaded w4-detective bytes again ({src})")
    fake.probes["2-b"].append(pr("2-b", "pool:x5", "p5"))
    time.sleep(1.6)
    write_json(BC.RATE_BACKOFF, {"until": time.time() + 60})
    fake.calls.clear()
    ap.autosubmit(n, {**cand_ev(n), "queued": True})
    rl = "web" not in [c[0] for c in fake.calls] and (ap.held.get(n) or {}).get("kind") == "blocked"
    ap.held.pop(n, None)
    ap.ticks.clear()
    rl_tick = AP.probe_tick(ap)
    BC.RATE_BACKOFF.unlink()
    write_json(policy.OVERRIDE, {**over, "probe_every_s": 0})
    fake.calls.clear()
    ap.autosubmit(n, {**cand_ev(n), "queued": True})
    off = "web" not in [c[0] for c in fake.calls]
    check(rl and rl_tick == [] and off, "probes: nothing during a rate-limit back-off (held 'blocked', no probe tick); "
                                        "probe_every_s 0 = probes off")
    write_json(policy.OVERRIDE, over)
    # the final level has its probe / pool / start-up ticks before any pool drop (nothing else creates pool/)
    no_pool = not (level_dir(n) / "pool").exists() and n not in AP._optimize_levels()
    update_level(n, final_level=True)
    FIN._FM.pop(n, None)
    check(no_pool and n in AP._optimize_levels(),
          "_optimize_levels: the final level is ticked before its first pool drop (no pool/ dir yet)")
    update_level(n, final_level=False)
    FIN._FM.pop(n, None)
    FIN.probe_candidates = real_pc
    fake.probes = {}


def _ts_of(ev: dict) -> float:
    from harness.orch.common import parse_ts
    return parse_ts(ev.get("ts")).timestamp()


def _loop(stop: threading.Event, cur: int) -> None:
    """AP.foreground's loop body (without the PID file / signals)."""
    ap = AP.Autopilot()
    while not stop.is_set():
        for ev in events.read(after=cur, types=["level.ready", "worker.status"]):
            cur = ev["seq"]
            if ev["type"] == "level.ready":
                threading.Thread(target=ap.on_ready, args=(ev,), daemon=True).start()
            elif ev.get("state") == "candidate":
                ap.on_candidate(ev)
        time.sleep(0.3)


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(os.environ["CCC_TEST_AP_TMP"], ignore_errors=True)
    sys.exit(rc)
