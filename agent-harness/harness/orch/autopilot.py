"""`autopilot`: the happy path without waiting for the orchestrator. A user service ccc-autopilot (outside herdr, like
statusd), started by `./ccc up`, restarted by supervise.

  level.ready (first, not a rerun; level not passed) → `./ccc dispatch N --pre`: every worker gets the generic task
      for intake's mode at once; the orchestrator's later `./ccc dispatch N` becomes the "brief ready" update.
  worker.status candidate (EXACT / THRESHOLD levels) → `./ccc verify N` → autopilot.verdict. SUBMIT-READY + submit
      policy auto + no auth.lost / net.down / pilot hold → `./ccc pack …` + `./ccc web submit N --manifest` →
      autopilot.submitted. Files whose exact bytes (sha1) already got a WRONG verdict are never resubmitted: dropped
      with --only, or the whole submit is skipped (a bridge error without a verdict is not WRONG). An upload lost to a
      network outage is held and sent again after net.up. Candidates arriving during a verify are coalesced into one
      more pass. OPTIMIZE: `verify --cand <arriving>` + `pack best` over the fresh gates AND the pool's check.py-valid
      files (levels/lN/pool/<agent>/, harness/orch/final.py); strict improvements over the LOCAL score of the accepted
      upload. UPLOAD QUEUE (OPTIMIZE; the platform keeps each file's best): at most one batch per level every
      [policy] upload_every_s (30 s); an improvement inside that window waits (hold "queue", no event) and the batch
      then carries the best valid output per file known at send time. A new pool file that beats the accepted score
      queues a batch without a verify (the pool is scanned every POOL_TICK_S). The final level's board.md is
      refreshed every [final] board_every_s. PROBES (files without a check.py SCORE=, e.g. hidden-label ML levels):
      a batch also carries at most one never-uploaded valid output per file every [policy] probe_every_s (pool
      files + fresh gate outputs, best holdout estimate first; final.probe_pick); probe_tick queues a quiet pass.
The orchestrator keeps everything else: DISAGREE / ORACLE-FAIL / THIN / WAIT, repairs, escalations, OPTIMIZE,
INTERACTIVE and UNKNOWN levels, and submits held back by auth.lost or a pilot hold.

    ./ccc autopilot [--foreground | --stop | --status]     (--stop also keeps supervise from restarting it)
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .. import events
from ..config import ROOT, RUN
from . import team
from .common import (PY, epoch_since_seq, is_fast, level_dir, level_mode, load_level, now_iso, parse_ts, read_json,
                     rel)

PID = RUN / "autopilot.pid"
OFF = RUN / "autopilot.off"
CURSOR = "autopilot"
MODES = ("EXACT", "THRESHOLD", "OPTIMIZE")  # OPTIMIZE: first all-valid set, then only strict per-file improvements
NON_SOLVERS = ("w1-forensics", "w5-judge", "pilot")  # their "candidate" counts only with a cand/<name>[.tag]/ dir
VERIFY_TIMEOUT_S = 1200


def read_pid() -> int | None:
    try:
        pid = int(PID.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def start() -> int | None:
    OFF.unlink(missing_ok=True)
    return read_pid() or team.start_daemon("ccc-autopilot", [PY, "-m", "harness.cli", "autopilot", "--foreground"],
                                           RUN / "autopilot.log", read_pid)


def stop() -> bool:
    RUN.mkdir(parents=True, exist_ok=True)
    OFF.write_text(now_iso() + "\n")  # supervise leaves it off until `./ccc autopilot` starts it again
    return team.stop_daemon("ccc-autopilot", PID, read_pid)


def run_ccc(args: list[str], timeout: float) -> tuple[int, str]:
    """`./ccc <args>` (tests replace this)."""
    try:
        cp = subprocess.run([str(ROOT / "ccc"), *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
        return cp.returncode, (cp.stdout or "") + (cp.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout:.0f}s"


def own_report(n: int, rc: int, out: str) -> dict:
    """The report THIS verify printed (`--json`); verify/report.json only as a fallback: since the level lock covers
    only the writes, a concurrent verify (orchestrator, workers) may rewrite that file before we read it."""
    if rc != 0:
        return {}
    i = out.rfind("\n{\n")
    s = out[i + 1:] if i >= 0 else (out if out.startswith("{") else "")
    try:
        rep = json.loads(s[:s.rfind("}") + 1]) if s else {}
    except ValueError:
        rep = {}
    return rep if isinstance(rep, dict) and rep.get("verdict") else (
        read_json(level_dir(n) / "verify" / "report.json", {}) or {})


def log(msg: str) -> None:
    print(f"{now_iso()} {msg}", flush=True)


def _ts(ev: dict | None) -> float:
    t = parse_ts((ev or {}).get("ts"))
    return t.timestamp() if t else time.time()


def net_down() -> bool:
    """The bridge's network incident is open (net.down, no net.up yet)."""
    try:
        from ..bridge import net
        return net.is_down()
    except Exception:  # noqa: BLE001
        return False


def block_reason() -> str | None:
    """Why submitting must wait: auth lost (last auth.* event of this contest), the network is down, or a pilot hold."""
    last = None
    for e in events.read(after=epoch_since_seq(), types=["auth.lost", "auth.restored"]):
        last = e["type"]
    if last == "auth.lost":
        return "auth.lost (no auth.restored yet)"
    if net_down():
        return "network down (net.down, no net.up yet)"
    from ..bridge import common as BC
    h = BC.hold_info()
    if h:
        return f"browser actions held by {h.get('by')}"
    if BC.rate_limited_left() > 0:
        return f"rate-limited by the platform ({BC.rate_limited_left():.0f} s back-off, submit.rate_limited)"
    return None


INSIGHT_WAIT_S = 12 * 60
BLOCK_MAX_HOLD_S = 300  # a pilot hold / auth.lost: autopilot keeps the submission this long, then hands it over
NET_MAX_HOLD_S = 1800   # a network outage: nobody can submit meanwhile, so autopilot keeps it longer
NET_MAX_TRIES = 3       # uploads lost to the network per level before the orchestrator takes over


def block_wait_s(why: str) -> float:
    return NET_MAX_HOLD_S if why.startswith("network") else BLOCK_MAX_HOLD_S


def insight_hold(n: int, lv: dict, cand: str | None, worker: str | None = None) -> str | None:
    """The card's "Insight first" rule: on a 100 % level (brief `insight: yes`, or threshold 1.0 / 100 on an accuracy
    metric) a candidate not by w4-detective waits until detective/HYPOTHESES.md starts with "exact answer:" or 12 min
    have passed since level.ready. Returns the hold reason, or None. Never on a fast level or with brief `insight: no`;
    the accuracy-1.0 guess never on EXACT (w4's exact/fast jobs write no HYPOTHESES.md: "100 % accurate" sorts)."""
    from .common import author_of
    if lv.get("insight") is False or is_fast(lv):
        return None
    thr, metric = lv.get("threshold"), str(lv.get("metric") or "").lower()
    vals = list(thr.values()) if isinstance(thr, dict) else [thr]
    hundred = lv.get("insight") is True or (level_mode(lv) != "EXACT" and "acc" in metric
                                            and any(v in (1, 1.0, 100) for v in vals if v is not None))
    if not hundred or worker == "w4-detective" or (cand and cand != "best" and author_of(cand) == "w4-detective"):
        return None
    hyp = level_dir(n) / "detective" / "HYPOTHESES.md"
    if hyp.exists() and hyp.read_text(encoding="utf-8", errors="replace").lstrip().lower().startswith("exact answer:"):
        return None
    ready = next((e for e in events.read(after=epoch_since_seq(), types=["level.ready"]) if e.get("level") == n), None)
    t0 = _ts(ready) if ready else (parse_ts(lv.get("ready_at")) or parse_ts(now_iso())).timestamp()
    left = INSIGHT_WAIT_S - (time.time() - t0)
    if left <= 0:
        return None
    return (f"insight-first hold: 100 % level, waiting for w4's detective/HYPOTHESES.md 'exact answer: …' "
            f"(or {left / 60:.0f} more min)")


UI_GRACE_S, UI_MAX_HOLD_S, PENALTY_MAX_HOLD_S = 20, 60, 120
POOL_TICK_S = 3.0  # pool scan (new files are validated with tests/check.py)
QUEUE_RETRIES = 6  # a queue pass whose pack failed is retried every 10 s this often


def keep_in_pool(n: int, man: dict) -> None:
    """A queued improvement waits up to upload_every_s; its author may edit the code meanwhile (`pack best` reads only
    gates fresh for the current code). Copy the packed bytes to pool/<author>.held/: the pool keeps them (check.py
    re-validates them) until something better exists."""
    from . import final
    from .common import author_of
    for f in man.get("files") or []:
        src, name = str(f.get("source_cand") or ""), str(f.get("name") or "")
        p = level_dir(n) / "submit" / name
        if not name or src.startswith("pool:") or not p.exists():
            continue
        d = final.pool_dir(n) / f"{author_of(src)}.held"
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{name}.tmp"
        tmp.write_bytes(p.read_bytes())
        os.replace(tmp, d / name)


def last_upload_ts(n: int) -> float | None:
    """When level N's last upload went out (its newest submit.sent in this contest, by anyone)."""
    last = None
    for ev in events.read(after=epoch_since_seq(), types=["submit.sent"]):
        if str(ev.get("level")) == str(n):
            last = ev
    return _ts(last) if last else None


def last_tour(n: int) -> dict | None:
    """The latest ui.tour of level N in this contest that found NEW-INFO (rules a human sees in the UI)."""
    return next((e for e in reversed(events.read(after=epoch_since_seq(), types=["ui.tour"]))
                 if e.get("level") == n and (e.get("new_info_count") or 0) > 0), None)


def ui_hold(n: int, lv: dict, author: str | None) -> tuple[str, dict] | None:
    """Non-OPTIMIZE level whose UI tour found NEW-INFO: the candidate's author must have re-marked its status at least
    UI_GRACE_S after the tour (it got the UI-MAP nudge then)."""
    tour = last_tour(n)
    if not tour or level_mode(lv) == "OPTIMIZE" or not author:
        return None
    st = read_json(level_dir(n) / "status" / f"{author}.json", {}) or {}
    upd = parse_ts(st.get("updated"))
    if upd and upd.timestamp() >= _ts(tour) + UI_GRACE_S:
        return None
    return "ui-map: author has not re-marked since the UI tour", tour


def corroborated(n: int, lv: dict, rep: dict) -> str | None:
    """Why the SUBMIT-READY pick is corroborated: a second author's byte-identical outputs (same signature), oracle
    PASS, or validator PASS on answers: many. None = a single unverified opinion."""
    from .common import author_of
    from .verify import answers_many
    rows = rep.get("cands") or []
    pick = next((r for r in rows if r.get("cand") == rep.get("cand")), None)
    if not pick:
        return None
    twins = {r.get("author") or author_of(r["cand"]) for r in rows if r.get("sig") == pick.get("sig") and r.get("gate_pass")}
    if len(twins) >= 2:
        return f"identical outputs from {', '.join(sorted(twins))}"
    if pick.get("oracle") not in (None, "-") and not pick.get("oracle_fail"):
        return f"oracle PASS ({pick['oracle']})"
    if answers_many(lv) and (level_dir(n) / "tests" / "check.py").exists() and pick.get("gate_pass"):
        return "validator PASS (answers: many)"
    return None


def accepted_scores(n: int, lower: bool) -> dict[str, float]:
    """Best LOCAL score per file id among this contest's accepted uploads of level N (not WRONG, not a bridge error):
    the tests/check.py SCORE= that the pack producing those bytes recorded (submit/history). Never the platform's
    number: its scale ("Accuracy 91.2 %", points, k/n) need not match check.py's, so comparing them misfires."""
    from .probes import _packs, pack_file
    packs, best = _packs(n), {}
    for ev in events.read(after=epoch_since_seq(), types=["submit.result"]):
        if str(ev.get("level")) != str(n) or ev.get("correct") is False or ev.get("error"):
            continue
        f = pack_file(packs, ev) or {}
        v, fid = f.get("metric"), str(f.get("file_id") or ev.get("file_id") or "")
        # NaN = packed before tests/check.py existed (mock rehearsal 2026-10-23: NaN "accepted" beat every later score)
        if isinstance(v, (int, float)) and v == v and fid and (fid not in best or (v < best[fid] if lower else v > best[fid])):
            best[fid] = float(v)
    return best


def wrong_files(n: int) -> set[tuple[str, str]]:
    """(file_id, sha1) of every upload of level N that got a WRONG verdict (correct: false) in this contest: the pack
    that produced the file is the latest one (submit/history) before the verdict that holds it. A bridge error
    (correct: null — HTTP 5xx, no verdict seen, a second 429) is not WRONG: those bytes may be sent again."""
    from .probes import _packs, pack_file
    packs, out = _packs(n), set()
    for ev in events.read(after=epoch_since_seq(), types=["submit.result"]):
        if str(ev.get("level")) != str(n) or ev.get("correct") is not False or ev.get("error"):
            continue
        f = pack_file(packs, ev)
        if f:
            out.add((str(f.get("file_id")), str(f.get("sha1"))))
    return out


def improving_after_pass(n: int, mode: str) -> bool:
    """OPTIMIZE level already passed: keep submitting strict improvements? [burst] improve_after_pass = "final"
    (default, also `true`: only the scored final level) | "all" (every passed scored level: the leaderboard ranks
    by score) | false; run/policy.json `improve_after_pass` overrides it at runtime."""
    if mode != "OPTIMIZE":
        return False
    from . import burst, policy
    v = (read_json(policy.OVERRIDE, {}) or {}).get("improve_after_pass", burst.conf().get("improve_after_pass", "final"))
    if v is False or str(v).lower() in ("false", "off", "no", "none", "0"):
        return False
    return str(v).lower() == "all" or burst.improve_after_pass(n)


class Autopilot:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy: set[int] = set()
        self.again: dict[int, dict] = {}
        self.held: dict[int, dict] = {}  # n → {ev, kind (insight|ui|penalty), since, until, …}; retried by retry_held()
        self.released: dict[tuple, object] = {}  # (kind, n) → what a timed-out hold released (tour seq / True)
        self.ui_nudged: set[tuple[int, int]] = set()
        self.net_tries: dict[int, int] = {}  # n → uploads lost to the network in a row
        self.last_sent: dict[int, float] = {}  # n → when our last `web submit` started (submit.sent may lag)
        self.ticks: dict[str, float] = {}      # pool / board tick clocks
        self.tick_busy: set[str] = set()
        self.kicked: set[int] = set()          # levels that had their start-up queue pass
        self.recent_up: dict[int, dict[str, float]] = {}  # n → file_id → our last upload (submit.sent may lag)

    def probe_plan(self, n: int, lv: dict, exclude: set | None = None) -> dict[str, dict]:
        """{file_id: probe} to add to level N's batch now ([policy] probe_every_s per file; final.probe_pick)."""
        from . import final, policy
        try:
            return final.probe_pick(n, lv, policy.probe_every_s(), exclude, self.recent_up.get(n))
        except Exception as exc:  # noqa: BLE001 — a probe never blocks the strict improvements
            log(f"L{n} probe pick error: {exc!r}")
            return {}

    def queue_wait(self, n: int) -> float:
        """Seconds until level N's next upload batch may go ([policy] upload_every_s since the last upload)."""
        from . import policy
        every = policy.upload_every_s()
        last = max(self.last_sent.get(n, 0.0), last_upload_ts(n) or 0.0)
        return max(0.0, every - (time.time() - last)) if every > 0 and last else 0.0

    def hold(self, n: int, ev: dict, kind: str, reason: str, wait_s: float | None = None, **extra) -> None:
        """Hold level N's submission (one hold per level); the first time: autopilot.hold (insight: autopilot.skipped)."""
        if (self.held.get(n) or {}).get("kind") != kind:
            now = time.time()
            self.held[n] = {"ev": ev, "kind": kind, "since": now, "until": now + wait_s if wait_s else None, **extra}
            if kind != "queue":  # the upload queue's wait is routine: no event (it would wake the orchestrator)
                events.emit("autopilot.skipped" if kind == "insight" else "autopilot.hold", level=n, reason=reason,
                            **({"wait_s": round(wait_s, 1)} if wait_s else {}),
                            **{k: v for k, v in extra.items() if k != "tour"})
            log(f"L{n} held ({kind}): {reason}")
        else:
            self.held[n]["ev"] = ev

    def retry_held(self) -> None:
        """Cheap checks only (files, events, the clock); a released level runs autosubmit again."""
        for n, h in list(self.held.items()):
            ev, kind, now = h["ev"], h["kind"], time.time()
            if kind == "insight":
                cand = (read_json(level_dir(n) / "verify" / "report.json", {}) or {}).get("cand")
                go = insight_hold(n, load_level(n), cand, ev.get("worker")) is None
            elif kind == "ui":
                go = ui_hold(n, load_level(n), h.get("author")) is None
                if not go and now >= h["until"]:
                    go, self.released[("ui", n)] = True, h["tour"].get("seq")  # max hold: submit anyway
            elif kind == "blocked":
                go = block_reason() is None
                if not go and now >= h["until"]:
                    self.held.pop(n, None)
                    self.skip(n, f"still blocked after {round(h['until'] - h['since'])} s: the orchestrator submits "
                                 "once it is clear", action=h.get("action"))
                    continue
            elif kind == "queue":  # the upload window is over: send the batch (no verify: the gates are fresh)
                go = now >= h["until"]
                ev = {**ev, "queued": True}
            else:  # penalty: new candidates re-run autosubmit by themselves; here only the deadline
                go = now >= h["until"]
                if go:
                    self.released[("penalty", n)] = True
            if go:
                self.held.pop(n, None)
                self.on_candidate(ev)

    # ------------------------------------------------------------ ui.tour → nudge the solvers once
    def on_ui_tour(self, ev: dict) -> dict | None:
        n, k = ev.get("level"), int(ev.get("new_info_count") or 0)
        if not isinstance(n, int) or k <= 0 or (n, ev.get("seq")) in self.ui_nudged:
            return None
        self.ui_nudged.add((n, ev.get("seq")))
        from .common import worker_names
        from .level import send
        msg = (f"levels/l{n}/UI-MAP.md has {k} NEW-INFO items a human sees in the UI (rules, ties, formats): read it "
               "and re-check your candidate")
        targets = [w for w in worker_names() if w not in NON_SOLVERS and (level_dir(n) / "tasks" / f"{w}.md").exists()]
        sent = {w: send(n, w, msg, False, "ui") for w in targets}
        try:
            from . import burst
            headless = sorted(burst.active(n))
        except Exception:  # noqa: BLE001
            headless = []
        res = {"level": n, "new_info": k, "sent": sent, "explorers_headless": headless}
        events.emit("autopilot.ui_nudge", **res)
        log(f"L{n} UI tour: {k} NEW-INFO → nudged {', '.join(targets) or 'nobody yet'}")
        return res

    # ------------------------------------------------------------ level.ready → pre-dispatch
    def on_ready(self, ev: dict) -> None:
        n = ev.get("level")
        if not isinstance(n, int) or ev.get("rerun"):
            return
        from .level import passed_event
        if passed_event(n) or (level_dir(n) / "tasks" / ".predispatch.json").exists():
            return
        t0 = time.time()
        rc, out = run_ccc(["dispatch", str(n), "--pre"], 120)
        sent = sum(1 for ln in out.splitlines() if " pre " in ln and "sent" in ln and "not sent" not in ln)
        res = {"level": n, "mode": level_mode(load_level(n)), "rc": rc, "sent": sent,
               "secs": round(time.time() - t0, 2), "since_ready_s": round(time.time() - _ts(ev), 2),
               "tail": out.strip().splitlines()[-1][:200] if out.strip() else ""}
        events.emit("autopilot.predispatched", **res)
        log(f"pre-dispatch L{n}: rc={rc}, {sent} sent, {res['since_ready_s']} s after level.ready")

    # ------------------------------------------------------------ worker.status candidate → verify → pack + submit
    def on_candidate(self, ev: dict) -> None:
        n = ev.get("level")
        if not isinstance(n, int):
            return
        w = str(ev.get("worker") or "")
        cand = level_dir(n) / "cand"
        if w in NON_SOLVERS and not (cand.is_dir() and any(d.is_dir() and (d.name == w or d.name.startswith(w + "."))
                                                           for d in cand.iterdir())):
            log(f"L{n}: {w} marked candidate without a cand/{w}*/ dir: not a solver candidate, ignored")
            return
        with self.lock:
            if n in self.busy:  # coalesced into one more pass after the current one; a real candidate (its verify
                prev = self.again.get(n)  # refreshes its gate) is never replaced by a pool / queue pass
                if not (prev and not (prev.get("pool") or prev.get("queued")) and (ev.get("pool") or ev.get("queued"))):
                    self.again[n] = ev
                return
            self.busy.add(n)
        threading.Thread(target=self._level_loop, args=(n, ev), name=f"autopilot-l{n}", daemon=True).start()

    def _level_loop(self, n: int, ev: dict) -> None:
        try:
            while ev is not None:
                try:
                    self.autosubmit(n, ev)
                except Exception as exc:  # noqa: BLE001 — never die; the orchestrator still has the event
                    log(f"L{n} error: {exc!r}")
                    events.emit("autopilot.skipped", level=n, reason=f"error: {exc!r}"[:200])
                with self.lock:
                    ev = self.again.pop(n, None)
        finally:
            with self.lock:
                self.busy.discard(n)

    def skip(self, n: int, reason: str, quiet: bool = False, **extra) -> None:
        if not quiet:  # quiet: a queue / pool pass that found nothing to send is routine, not news for the orchestrator
            events.emit("autopilot.skipped", level=n, reason=reason, **extra)
        log(f"L{n} skipped: {reason}")

    @staticmethod
    def fast_cand(n: int, w: str) -> str | None:
        """The arriving candidate's dir: cand/<w>/ or a variant cand/<w>.<tag>/ with a solve.py, the newest code first
        (w3-model marking its cand/w3-model.lgbm/ must not verify a stale cand/w3-model/)."""
        from .verify import code_mtime
        d = level_dir(n) / "cand"
        if not w or not d.is_dir():
            return None
        dirs = [p for p in d.iterdir() if p.is_dir() and (p.name == w or p.name.startswith(w + "."))
                and (p / "solve.py").exists()]
        return max(dirs, key=code_mtime).name if dirs else None

    def autosubmit(self, n: int, ev: dict) -> dict | None:
        from .level import passed_event
        t0, since = time.time(), _ts(ev)
        lv = load_level(n)
        mode = level_mode(lv)
        improving = improving_after_pass(n, mode)  # scored final level (or "all"): strict improvements after the pass
        if passed_event(n) and not improving:
            return None
        if mode not in MODES:
            self.skip(n, f"mode {mode}: the orchestrator handles it")
            return None
        from . import policy
        # upload queue release / a new pool file (OPTIMIZE): no verify; `pack best` reads the fresh gates + the pool
        quick = mode == "OPTIMIZE" and bool(ev.get("queued") or ev.get("pool"))
        # Fast path (round 9: a full verify took 140 s under load, re-running every changed cand/ dir incl. explorers'
        # half-done solvers): the first pass of an EXACT / THRESHOLD level without a penalty needs only THIS
        # candidate to be gate-clean; the full verify still runs when it is not, and with a penalty. OPTIMIZE always
        # verifies only the arriving candidate (`pack best` then reads the other candidates' fresh gates): a full
        # verify of 11 agents' changing dirs on the scored final level outruns VERIFY_TIMEOUT_S, every pass.
        if quick:
            rep = {"verdict": "SUBMIT-READY", "cand": "best", "action": f"./ccc pack {n} best"}
            log(f"L{n} {'upload queue' if ev.get('queued') else 'pool'} pass: ./ccc pack {n} best")
        else:
            fc = self.fast_cand(n, str(ev.get("worker") or ""))
            fast = bool(fc) and (mode == "OPTIMIZE" or (mode in ("EXACT", "THRESHOLD") and policy.penalty_s() <= 0
                                                        and not passed_event(n)))
            rc, out = run_ccc(["verify", str(n)] + (["--cand", fc] if fast else []) + ["--json"], VERIFY_TIMEOUT_S)
            rep = own_report(n, rc, out)
            if fast and mode != "OPTIMIZE" and (rc != 0 or rep.get("verdict") != "SUBMIT-READY"):
                rc, out = run_ccc(["verify", str(n), "--json"], VERIFY_TIMEOUT_S)
                rep = own_report(n, rc, out)
            if rc != 0 or not rep.get("verdict"):  # never an empty ERROR: say what went wrong
                tail = " | ".join(ln.strip() for ln in out.strip().splitlines()[-3:] if ln.strip())
                rep = {"verdict": "ERROR", "note": f"./ccc verify {n} rc={rc}: {tail or 'no output'}"}
            verdict, action = rep["verdict"], rep.get("action") or ""
            events.emit("autopilot.verdict", level=n, verdict=verdict, cand=rep.get("cand"), action=action,
                        note=str(rep.get("note") or "")[:200], worker=ev.get("worker"), secs=round(time.time() - t0, 2))
            log(f"L{n} verify ({ev.get('worker')} candidate): {verdict} {action}")
        verdict, action = rep["verdict"], rep.get("action") or ""
        if verdict != "SUBMIT-READY":
            return None  # DISAGREE / ORACLE-FAIL / THIN / WAIT: the orchestrator acts on autopilot.verdict
        from .common import author_of
        if str(policy.effective().get("submit", "auto")) != "auto":
            self.skip(n, "submit policy is not auto")
            return None
        if passed_event(n) and not improving:
            return None
        hold = insight_hold(n, lv, rep.get("cand"), ev.get("worker"))
        if hold:
            self.hold(n, ev, "insight", hold, cand=rep.get("cand"))
            return None
        author = ev.get("worker") if rep.get("cand") in (None, "best") else author_of(rep["cand"])
        # UI-map hold only when a wrong upload costs time: free, a wrong verdict costs the 4 s cooldown and tells the
        # author what is off, while the hold cost 61 s on round 9's L1 (the candidate was right)
        ui = ui_hold(n, lv, author) if policy.penalty_s() > 0 else None
        if ui and self.released.get(("ui", n)) != ui[1].get("seq"):
            self.hold(n, ev, "ui", ui[0], UI_MAX_HOLD_S, cand=rep.get("cand"), author=author, tour=ui[1])
            return None
        pen = policy.penalty_s()
        if pen > 0 and mode != "OPTIMIZE" and not self.released.pop(("penalty", n), None):
            why_ok = corroborated(n, lv, rep)
            if not why_ok:
                self.hold(n, ev, "penalty", "penalty: waiting for corroboration", min(pen, PENALTY_MAX_HOLD_S),
                          cand=rep.get("cand"), penalty_s=pen)
                return None
            log(f"L{n} penalty {pen:g} s, corroborated: {why_ok}")
        self.held.pop(n, None)
        why = block_reason()
        if why:
            # round 10: a pilot hold at T0 made autopilot skip L1 for 30 s; wait it out and submit the moment it clears
            # (auth.lost too: the bridge re-logs in by itself; net.down: the bridge probes until net.up). Past
            # BLOCK_MAX_HOLD_S (network: NET_MAX_HOLD_S) the orchestrator takes over.
            self.hold(n, ev, "blocked", f"{why}: submitting as soon as it clears", block_wait_s(why), action=action)
            return None
        args = shlex.split(action)
        if args[:2] != ["./ccc", "pack"]:
            self.skip(n, f"unexpected action {action!r}")
            return None
        rc, out = run_ccc(args[1:], 300)
        man = read_json(level_dir(n) / "submit" / "MANIFEST.json", {}) or {}
        # probe uploads (OPTIMIZE files without a check.py SCORE=, e.g. hidden labels: the website judges): the batch
        # also carries at most one never-uploaded valid output per file every [policy] probe_every_s (final.probe_pick)
        probing = mode == "OPTIMIZE" and policy.probe_every_s() > 0
        plan: dict[str, dict] = {}
        if rc != 0 or not man.get("files"):
            plan = self.probe_plan(n, lv) if probing else {}
            if not plan:
                why = f"pack failed: {out.strip().splitlines()[-1][:160] if out.strip() else rc}"
                tries = int(ev.get("retries") or 0)
                if quick and tries < QUEUE_RETRIES:  # e.g. an out/ file mid-rewrite: the queued improvement must not vanish
                    self.hold(n, {**ev, "retries": tries + 1}, "queue", f"upload queue: {why}; retry {tries + 1}", 10)
                    return None
                self.skip(n, why, quiet=quick)
                return None
            man = {"files": []}  # nothing scored to pack (e.g. only unscored pool files): the probes alone
        files = man["files"]
        wrong = wrong_files(n)
        keep = [f for f in files if (str(f.get("file_id")), str(f.get("sha1"))) not in wrong]
        if files and not keep and not (plan := self.probe_plan(n, lv) if probing else {}):
            self.skip(n, "unchanged after WRONG: every file is byte-identical to an upload that got WRONG",
                      quiet=quick, files=[f.get("file_id") for f in files])
            return None
        scores = None
        num = lambda f: isinstance(f.get("metric"), (int, float))  # noqa: E731
        if mode == "OPTIMIZE":
            lower = str(lv.get("score_dir") or "max") == "min"
            acc = accepted_scores(n, lower)
            # strict per-file improvements over the accepted local scores (the first accepted set: every scored file)
            keep = [f for f in keep if num(f) and (str(f["file_id"]) not in acc or (
                f["metric"] < acc[str(f["file_id"])] if lower else f["metric"] > acc[str(f["file_id"])]))]
            if probing:
                plan = self.probe_plan(n, lv, {str(f["file_id"]) for f in keep})
            if any(not num(f) for f in files) and not plan:
                self.skip(n, "OPTIMIZE: a file has no SCORE= from tests/check.py", quiet=quick)
                return None
            scores = {str(f["file_id"]): {"local": f["metric"], "accepted": acc.get(str(f["file_id"]))} for f in keep}
            scores.update({fid: {"local": p["est"], "accepted": acc.get(fid), "probe": True} for fid, p in plan.items()})
            if not keep and not plan:
                self.skip(n, "OPTIMIZE: no strict improvement over the accepted scores", quiet=quick, accepted=acc)
                return None
        if len(keep) < len(files) or plan:
            only = [str(f["file_id"]) for f in keep] + [fid for fid in plan if fid not in {str(f["file_id"]) for f in keep}]
            pick = ["--pick", ",".join(f"{fid}={p['source']}" for fid, p in plan.items())] if plan else []
            rc, out = run_ccc(args[1:] + ["--only", ",".join(only)] + pick, 300)
            man = read_json(level_dir(n) / "submit" / "MANIFEST.json", {}) or {}
            if rc != 0 or not man.get("files"):
                self.skip(n, f"re-pack without the unchanged WRONG files failed: {out.strip()[-160:]}", quiet=quick)
                return None
            if scores is not None and any(not f.get("probe") and (not num(f) or (
                    str(f.get("file_id")) in acc and not (f["metric"] < acc[str(f["file_id"])] if lower
                                                          else f["metric"] > acc[str(f["file_id"])])))
                    for f in man.get("files", [])):  # `pack best` re-picked (a gate changed between the two packs)
                self.skip(n, "OPTIMIZE: the --only re-pack is no strict improvement any more", quiet=quick,
                          accepted=acc)
                return None
            if plan:  # a probe's source changed between the plan and the pack: never the same bytes twice
                from . import final
                sent = final.uploads(n)[0] | wrong
                if any(f.get("probe") and (str(f.get("file_id")), str(f.get("sha1"))) in sent for f in man["files"]):
                    self.skip(n, "probe: the packed bytes were uploaded before (source changed); next pass",
                              quiet=True)
                    return None
        if mode == "OPTIMIZE":
            wait = self.queue_wait(n)
            if wait > 0:  # one batch per upload_every_s: this improvement goes with the next batch (best at send time)
                keep_in_pool(n, man)
                self.hold(n, ev, "queue", f"upload queue: next batch in {wait:.0f} s "
                                          f"({', '.join(str(f.get('file_id')) for f in man.get('files', []))} waiting)",
                          wait)
                return None
        why = block_reason()
        if why:
            self.hold(n, ev, "blocked", f"{why}: submitting as soon as it clears", block_wait_s(why), action=action)
            return None
        t1 = time.time()
        self.last_sent[n] = t1
        rc, out = run_ccc(["web", "submit", str(n), "--manifest"] + (["--force"] if man.get("forced") else []), 300)
        if rc != 3:  # 3 = network down, nothing went out; any other upload counts for the probe cadence
            self.recent_up.setdefault(n, {}).update({str(f.get("file_id")): t1 for f in man.get("files", [])})
        probed = [f.get("file_id") for f in man.get("files", []) if f.get("probe")]
        res = {"level": n, "cand": man.get("cand"), "files": [f.get("file_id") for f in man.get("files", [])], "rc": rc,
               **({"probes": probed} if probed else {}),
               "verify_s": round(t1 - t0, 2), "submit_s": round(time.time() - t1, 2),
               "since_candidate_s": round(time.time() - since, 2), "worker": ev.get("worker"),
               **({"scores": scores} if scores is not None else {}),
               "tail": out.strip().splitlines()[-1][:200] if out.strip() else ""}
        events.emit("autopilot.submitted", **res)
        log(f"L{n} submitted {man.get('cand')} {res['files']} rc={rc} ({res['since_candidate_s']} s after the candidate)")
        if rc != 0 and (rc == 3 or "network down" in out.lower() or net_down()):
            # the upload (or its verdict) was lost to an outage: send it again after net.up (the bridge skips files
            # the platform already passed; error results are not WRONG, so the same bytes may go again)
            k = self.net_tries[n] = self.net_tries.get(n, 0) + 1
            if k <= NET_MAX_TRIES:
                self.hold(n, ev, "blocked", f"network down during the upload (try {k}/{NET_MAX_TRIES}): submitting as "
                                            "soon as it clears", NET_MAX_HOLD_S, action=action)
            else:
                self.skip(n, f"network: {k} uploads lost in a row: the orchestrator submits after net.up", action=action)
        else:
            self.net_tries.pop(n, None)
        return res


def _optimize_levels() -> list[int]:
    """Levels with a pool dir that are OPTIMIZE and still worth uploading (not passed, or improving after the pass).
    The final level counts before its first pool drop (nothing creates pool/ but a drop; its probe / queue ticks
    must not wait for one: a candidate arriving inside probe_every_s was never probed otherwise)."""
    from ..config import LEVELS
    from . import final
    from .level import passed_event
    out = []
    for d in LEVELS.glob("l*"):
        if not d.name[1:].isdigit():
            continue
        n = int(d.name[1:])
        if not (d / "pool").is_dir() and not final.final_mode(n):
            continue
        mode = level_mode(load_level(n))
        if mode == "OPTIMIZE" and (not passed_event(n) or improving_after_pass(n, mode)):
            out.append(n)
    return sorted(out)


def pool_tick(ap: "Autopilot") -> list[int]:
    """Validate new pool files; a valid one that beats the accepted upload of its file queues a batch."""
    from . import final
    hit = []
    for n in _optimize_levels():
        lv = load_level(n)
        recs = final.scan(n, lv)
        if n not in ap.kicked:  # after an autopilot (re)start: one quiet queue pass (in-memory holds were lost)
            ap.kicked.add(n)
            if (final.pool_dir(n) / "index.json").exists():
                ap.on_candidate({"type": "worker.status", "level": n, "worker": "pool", "state": "candidate",
                                 "queued": True, "ts": now_iso(), "summary": "autopilot start: queue pass"})
        if not recs:
            continue
        better = final.pool_news(n, recs, accepted_scores(n, final.lower_is_better(lv)), lv)
        if any(r.get("valid") and r.get("score") is None for r in recs):  # new unscored drop: probe_tick looks now
            ap.ticks.pop(f"probe-{n}", None)
        for r in recs:
            log(f"L{n} pool {r['agent']}/{r['name']}: {'valid' if r.get('valid') else 'INVALID'} "
                f"score={r.get('score')} ({str(r.get('why'))[:80]})")
        if better:
            hit.append(n)
            ap.on_candidate({"type": "worker.status", "level": n, "worker": "pool", "state": "candidate", "pool": True,
                             "ts": now_iso(), "summary": ", ".join(f"{r['agent']}/{r['file_id']}={r['score']:g}"
                                                                   for r in better)[:200]})
    return hit


PROBE_TICK_S = 10.0  # probe trigger: a level's probe candidates are looked at this often


def probe_tick(ap: "Autopilot") -> list[int]:
    """A probe that is due (a new valid unscored pool file, a never-uploaded gate output, a file's probe_every_s over)
    queues a quiet pass when nothing else would: not while the level is busy, held (queue / blocked) or blocked."""
    from . import policy
    hit = []
    if policy.probe_every_s() <= 0 or str(policy.effective().get("submit", "auto")) != "auto":
        return hit
    for n in _optimize_levels():
        now = time.time()
        if n in ap.busy or n in ap.held or now - ap.ticks.get(f"probe-{n}", 0.0) < PROBE_TICK_S:
            continue
        ap.ticks[f"probe-{n}"] = now
        if block_reason():
            continue
        plan = ap.probe_plan(n, load_level(n))
        if plan:
            hit.append(n)
            ap.on_candidate({"type": "worker.status", "level": n, "worker": "pool", "state": "candidate",
                             "queued": True, "ts": now_iso(),
                             "summary": "probe: " + ", ".join(f"{p['source']}/{fid}" for fid, p in plan.items())[:190]})
    return hit


def board_tick() -> list[int]:
    """The final level's board.md (the orchestrator reads it at every wake)."""
    from ..config import LEVELS
    from . import final
    done = []
    for d in LEVELS.glob("l*"):
        if d.name[1:].isdigit() and final.final_mode(int(d.name[1:])):
            final.write_board(int(d.name[1:]))
            done.append(int(d.name[1:]))
    return done


def _tick(ap: "Autopilot", name: str, every: float, fn) -> None:
    """Run fn in a background thread at most every `every` s, one at a time (a check.py run must not stall the loop)."""
    now = time.time()
    if name in ap.tick_busy or now - ap.ticks.get(name, 0.0) < every:
        return
    ap.ticks[name] = now
    ap.tick_busy.add(name)

    def run():
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            log(f"{name} tick error: {exc!r}")
        finally:
            ap.tick_busy.discard(name)
    threading.Thread(target=run, name=f"autopilot-{name}", daemon=True).start()


def foreground() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    PID.write_text(str(os.getpid()))
    flag = {"stop": False}
    signal.signal(signal.SIGTERM, lambda *_: flag.update(stop=True))
    signal.signal(signal.SIGINT, lambda *_: flag.update(stop=True))
    ap = Autopilot()
    cur = events.get_cursor(CURSOR) if events.cursor_path(CURSOR).exists() else events.last_seq()
    log(f"autopilot started pid {os.getpid()} (run {RUN}; events after seq {cur})")
    try:
        while not flag["stop"]:
            for ev in events.read(after=cur, types=["level.ready", "worker.status", "ui.tour"]):
                cur = ev["seq"]
                try:
                    if ev["type"] == "level.ready":
                        threading.Thread(target=ap.on_ready, args=(ev,), daemon=True).start()
                    elif ev["type"] == "ui.tour":
                        threading.Thread(target=ap.on_ui_tour, args=(ev,), daemon=True).start()
                    elif ev.get("state") == "candidate":
                        ap.on_candidate(ev)
                except Exception as exc:  # noqa: BLE001
                    log(f"event {ev.get('seq')} error: {exc!r}")
                events.set_cursor(CURSOR, cur)
            try:  # never let one bad hold end the service (held submissions would be lost with it)
                ap.retry_held()
            except Exception as exc:  # noqa: BLE001
                log(f"retry_held error: {exc!r}")
            try:  # OPTIMIZE: pool files → upload queue; the final level's board
                from . import final
                _tick(ap, "pool", POOL_TICK_S, lambda: (pool_tick(ap), probe_tick(ap)))
                _tick(ap, "board", float(final.conf().get("board_every_s") or 60), board_tick)
            except Exception as exc:  # noqa: BLE001
                log(f"pool/board tick error: {exc!r}")
            try:  # last levels: launch the default burst when nobody did within [burst] fallback_after_s
                from . import burst
                burst.boost_tick()  # last levels: solvers relaunched once on fable/opus at effort max
                r = burst.fallback_tick()
                if r:
                    log(f"L{r['level']}: no burst {burst.conf()['fallback_after_s']} s after level.ready: "
                        f"launched the default matrix ({r['explorers']} explorers)")
            except Exception as exc:  # noqa: BLE001
                log(f"burst fallback error: {exc!r}")
            time.sleep(0.3)
    finally:
        if PID.exists() and PID.read_text().strip() == str(os.getpid()):
            PID.unlink(missing_ok=True)
        log("autopilot stopped")
    return 0


def cmd_autopilot(a) -> int:
    if a.stop:
        print("autopilot stopped (supervise will not restart it; `./ccc autopilot` starts it again)" if stop()
              else "autopilot not running (now off for supervise too)")
        return 0
    if a.status:
        pid = read_pid()
        print(f"autopilot {'running pid ' + str(pid) + ', ' + team.daemon_where('ccc-autopilot') if pid else 'not running'}"
              + (" (off: ./ccc autopilot --stop)" if OFF.exists() else ""))
        return 0 if pid else 1
    if a.foreground:
        return foreground()
    pid = start()
    print(f"autopilot pid {pid}, {team.daemon_where('ccc-autopilot')} (log {rel(RUN / 'autopilot.log')})")
    return 0


if __name__ == "__main__":
    sys.exit(foreground())
