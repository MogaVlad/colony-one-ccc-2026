"""`play`: drive an INTERACTIVE level with a candidate's policy, one action at a time, in the contest browser.

    ./ccc play N CAND [--state-path P] [--action-path P] [--method M] [--max-actions K] [--min-interval S]
                      [--dry-run] [--policy-timeout S] [--lock-wait S] [--port CDP]

Loop: GET state in the game frame (captured auth, like `./ccc web fetch`) → `python cand/CAND/policy.py` with the state
JSON on stdin → one action JSON on stdout → POST it in-frame, holding run/actions.lock for that one action (429 → wait
the cooldown it names, retry) → GET the new state … until the policy says done, --max-actions, or 3 errors in a row.

Policy contract (levels/lN/cand/CAND/policy.py): stdin = the state JSON exactly as the game returned it (an HTTP error
arrives as {"_http_status": 409, ...body}); stdout = ONE JSON object:
  {"move": "N"}                          the body posted to action_path
  {"_path": "/api/…/reset", …}           keys starting with "_" steer the request (_path, _method) and are not sent
  {"done": true, "answer": "3 3"}        stop; the answer → levels/lN/play/answer.txt and cand/CAND.play/out/<upload>
                                         (a dict {file_id: text} for several files) so `./ccc pack N CAND.play` works
Paths default to level.json "interactive": {"state_path", "action_path", "method", "max_actions", "min_interval"};
"{N}" in a path is the level number. Every step → levels/lN/play/<ts>-CAND.jsonl; events play.step, play.done.

Memory (both modes): the policy's env has CCC_PLAY_LOG = this episode's log so far (one JSON line per step: state,
action, response), so a stateless policy can use everything it observed earlier.

UI mode (`--ui`, or level.json interactive.state_path "ui"): for games with no JSON API (buttons, keyboard, canvas).
State = {"_mode": "ui", "step", "url", "text": the game frame's visible text, "elements": [{tag, text, sel, x, y, w,
h, disabled}] (clickable things, frame coordinates), "screenshot": PNG path of the game frame}. Action =
{"_ui": [op, …]} (or one op), ops: {"click": "<css or text=…>"} · {"click_xy": [x, y]} (frame coordinates) ·
{"key": "ArrowUp", "on": "<css>"} (default body) · {"type": "text", "into": "<css>"} · {"wait": s} (≤ 10) ·
{"reload": true} (a stale page: reload, the next state comes from the fresh page). Keys starting with "_" (e.g. a
"_note") are kept in the log for the policy's own memory.
Each action holds run/actions.lock; done / max-actions / pacing / errors as in API mode.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import time

from .. import events
from . import verify as V
from .common import PY, OrchError, clock_tag, level_dir, load_level, now_iso, rel, write_atomic

MAX_ERRORS = 3        # policy or HTTP errors in a row before giving up
MAX_BUSY = 30         # 429 retries for one request
MAX_WAIT_S = 30.0     # longest cooldown honoured in one sleep
LOG_TRUNC = 20_000    # chars of state / response kept per log line
DEFAULTS = {"method": "POST", "max_actions": 200, "min_interval": 0.25}
COOLDOWN_KEYS = (("cooldownMs", 0.001), ("retryAfterMs", 0.001), ("cooldownSec", 1), ("retryAfter", 1))


def settings(n: int, lv: dict, state_path=None, action_path=None, method=None, max_actions=None,
             min_interval=None) -> dict:
    it = {**DEFAULTS, **(lv.get("interactive") or {})}
    for k, v in (("state_path", state_path), ("action_path", action_path), ("method", method),
                 ("max_actions", max_actions), ("min_interval", min_interval)):
        if v is not None:
            it[k] = v
    if str(it.get("state_path") or "") == "ui" or it.get("mode") == "ui":
        it["state_path"] = it["action_path"] = "ui"
    missing = [k for k in ("state_path", "action_path") if not it.get(k)]
    if missing:
        raise OrchError(f"no {' / '.join(missing)}: pass --state-path/--action-path, or set level.json once: ./ccc level {n} "
                        "--set 'interactive={\"state_path\": \"/api/…/state\", \"action_path\": \"/api/…/action\", "
                        "\"method\": \"POST\"}'")
    for k in ("state_path", "action_path"):
        it[k] = str(it[k]).replace("{N}", str(n))
    it["method"] = str(it["method"]).upper()
    it["max_actions"], it["min_interval"] = int(it["max_actions"]), float(it["min_interval"])
    return it


def run_policy(n: int, cand: str, state: str, timeout: float, log_path=None) -> tuple[dict | None, str]:
    """(action, error). The policy runs from its cand dir with an empty temp cwd (CLAUDE.md paths contract);
    CCC_PLAY_LOG = this episode's log (its memory)."""
    p = V.cand_dir(n, cand) / "policy.py"
    env = {**V._env(n), **({"CCC_PLAY_LOG": str(log_path)} if log_path else {})}
    with tempfile.TemporaryDirectory(prefix="ccc-play-") as cwd:
        try:
            r = subprocess.run([PY, str(p.resolve())], input=state, capture_output=True, text=True, cwd=cwd,
                               env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None, f"policy.py timed out after {timeout:.0f}s"
    if r.returncode != 0:
        return None, f"policy.py rc={r.returncode}: {r.stderr.strip()[-300:]}"
    out = r.stdout.strip()
    for text in (out, out.splitlines()[-1] if out else ""):
        try:
            act = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(act, dict):
            return act, ""
    return None, f"policy.py printed no JSON object: {out[-200:]!r}"


def cooldown_s(res, j) -> float:
    """Seconds to wait from a 429 (or a success that names the next allowed time): cooldownMs / cooldownSec /
    retryAfter in the body, else the Retry-After header, else 1 s."""
    for k, scale in COOLDOWN_KEYS:
        if isinstance(j, dict) and isinstance(j.get(k), (int, float)):
            return min(MAX_WAIT_S, max(0.0, j[k] * scale))
    try:
        return min(MAX_WAIT_S, float((res.get("headers") or {}).get("retry-after")))
    except (TypeError, ValueError):
        return 1.0


def _short(o, n: int = 200) -> str:
    s = o if isinstance(o, str) else json.dumps(o, ensure_ascii=False, separators=(",", ":"))
    return s if len(s) <= n else s[:n] + "…"


def _scalars(j) -> dict:
    """Top-level scalar fields of a state/response (status, x, y, actionsLeft …) for events and the console."""
    return {k: v for k, v in j.items() if isinstance(v, (str, int, float, bool)) and len(str(v)) < 60} \
        if isinstance(j, dict) else {}


def save_answer(n: int, lv: dict, cand: str, answer) -> list[str]:
    """answer.txt + cand/CAND.play/out/<upload name> (static candidate for pack). Returns the files written."""
    P = level_dir(n) / "play"
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    write_atomic(P / "answer.txt", text.rstrip("\n") + "\n")
    _, ins = V.level_files(n, lv)
    unscored = set(lv.get("unscored_files") or [])
    scored = [i for i in ins if V.file_id(lv, i) not in unscored
              and ((lv.get("upload") or {}).get(i) or {}).get("scored", True) is not False]
    files: dict[str, str] = {}
    if isinstance(answer, dict) and answer and all(isinstance(v, str) for v in answer.values()):
        for i in ins:
            v = answer.get(V.file_id(lv, i)) or answer.get(V.upload_name(lv, i))
            if v is not None:
                files[V.upload_name(lv, i)] = v
    elif len(scored) == 1:
        files[V.upload_name(lv, scored[0])] = text
    O = V.cand_dir(n, f"{cand}.play") / "out"
    for name, v in files.items():
        write_atomic(O / name, v.rstrip("\n") + "\n")
    if files:
        write_atomic(O.parent / "README.md", f"Answer from `./ccc play {n} {cand}` at {now_iso()} "
                                             f"(policy: cand/{cand}/policy.py; log: play/).\n")
    return [rel(O / name) for name in files]


UI_ELEMENTS_JS = """() => {
  const sel = (e) => {
    if (e.id) return '#' + CSS.escape(e.id);
    for (const a of e.getAttributeNames()) if (a.startsWith('data-')) {
      const s = e.tagName.toLowerCase() + '[' + a + '="' + e.getAttribute(a) + '"]';
      if (document.querySelectorAll(s).length === 1) return s;
    }
    const parts = []; let x = e;
    while (x && x.nodeType === 1 && parts.length < 6 && x !== document.body) {
      let i = 1, y = x; while ((y = y.previousElementSibling)) if (y.tagName === x.tagName) i++;
      parts.unshift(x.tagName.toLowerCase() + ':nth-of-type(' + i + ')'); x = x.parentElement;
    }
    return 'body > ' + parts.join(' > ');
  };
  const q = 'button,a[href],input,select,textarea,canvas,[role=button],[role=tab],[onclick],[tabindex]';
  const out = [];
  for (const e of document.querySelectorAll(q)) {
    const r = e.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const st = getComputedStyle(e);
    if (st.visibility === 'hidden' || st.display === 'none') continue;
    out.push({tag: e.tagName.toLowerCase(), text: (e.innerText || e.value || e.getAttribute('aria-label') || e.title || '').trim().slice(0, 60),
              sel: sel(e), x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height),
              disabled: !!e.disabled});
    if (out.length >= 150) break;
  }
  return out;
}"""
UI_TEXT_MAX = 20_000
UI_OPS = ("click", "click_xy", "key", "type", "wait", "reload")


async def _ui_frame(browser):
    """(page, frame): the game frame, else the page itself (a game that is not in an iframe)."""
    from ..bridge import common as BC
    from ..bridge.conn import resolve_frame
    try:
        return await resolve_frame(browser, "game")
    except BC.BridgeError:
        return await resolve_frame(browser, "main")


async def _ui_state(page, fr, step: int, shot) -> dict:
    text = await fr.evaluate("() => document.body ? document.body.innerText : ''")
    els = await fr.evaluate(UI_ELEMENTS_JS)
    path = None
    try:
        if fr is page.main_frame:
            await page.screenshot(path=str(shot), timeout=10_000)
        else:
            await (await fr.frame_element()).screenshot(path=str(shot), timeout=10_000)
        path = str(shot)
    except Exception:  # noqa: BLE001 — the text and elements still describe the screen
        pass
    return {"_mode": "ui", "step": step, "url": fr.url, "text": (text or "")[:UI_TEXT_MAX], "elements": els,
            "screenshot": path}


async def _ui_do(page, fr, ops) -> list[str]:
    """Run the action's UI ops in the game frame; returns errors (empty = all ok)."""
    errs = []
    for op in ops if isinstance(ops, list) else [ops]:
        try:
            if not isinstance(op, dict) or not any(k in op for k in UI_OPS):
                raise ValueError(f"unknown op {str(op)[:80]} (ops: {', '.join(UI_OPS)})")
            if "click" in op:
                await fr.locator(str(op["click"])).first.click(timeout=5_000)
            elif "click_xy" in op:
                x, y = (float(v) for v in op["click_xy"])
                if fr is not page.main_frame:
                    box = await (await fr.frame_element()).bounding_box() or {"x": 0, "y": 0}
                    x, y = x + box["x"], y + box["y"]
                await page.mouse.click(x, y)
            elif "key" in op:
                await fr.locator(str(op.get("on") or "body")).first.press(str(op["key"]), timeout=5_000)
            elif "type" in op:
                await fr.locator(str(op.get("into") or "input")).first.fill(str(op["type"]), timeout=5_000)
            elif "wait" in op:
                await asyncio.sleep(min(10.0, max(0.0, float(op["wait"]))))
            elif op.get("reload"):
                await page.reload(wait_until="domcontentloaded", timeout=30_000)
                await asyncio.sleep(2.0)
                break  # the frame is new: later ops of this action would hit a detached frame
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{str(op)[:80]}: {str(exc).splitlines()[0][:160]}")
    return errs


async def _play(n: int, cand: str, it: dict, dry_run: bool, policy_timeout: float, lock_wait: float,
                port: int | None, say) -> dict:
    from ..bridge import common as BC
    from ..bridge.conn import connect, frame_fetch, resolve_frame

    P = level_dir(n) / "play"
    P.mkdir(parents=True, exist_ok=True)
    logp = P / f"{BC.stamp()}-{BC.sanitize(cand, 40)}.jsonl"
    summary = {"level": n, "cand": cand, "steps": 0, "reason": None, "answer": None, "log": logp, "busy": 0}

    def log(rec: dict) -> None:
        with open(logp, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def logged(j, res):
        o = BC.redact_obj(j) if j is not None else res.body.decode("utf-8", "replace")
        s = json.dumps(o, ensure_ascii=False, default=str)
        return o if len(s) <= LOG_TRUNC else s[:LOG_TRUNC] + "…"

    async with connect(port) as browser:
        fr = None

        async def request(path: str, method: str, body: str | None) -> tuple:
            """(FetchResult, json, tries) with 429 retries; non-GET requests hold the actions lock per attempt."""
            nonlocal fr
            hdrs = {"Content-Type": "application/json"} if body is not None else {}
            for tries in range(1, MAX_BUSY + 2):
                if fr is None or fr.is_detached():
                    _, fr = await resolve_frame(browser, "game")
                if method in ("GET", "HEAD"):
                    res = await frame_fetch(fr, path, method=method, headers=hdrs, body=body)
                else:
                    async with BC.aaction_lock(f"play {method} {path}", wait_s=lock_wait):
                        res = await frame_fetch(fr, path, method=method, headers=hdrs, body=body)
                j = res.json()
                if isinstance(j, dict) and isinstance(j.get("score"), dict):
                    BC.apply_score(j, "play")  # level.passed / level.detected, like `./ccc web fetch`
                if res.status != 429 or tries > MAX_BUSY:
                    return res, j, tries
                summary["busy"] += 1
                await asyncio.sleep(cooldown_s(res, j) + 0.02)
            raise AssertionError("unreachable")

        errors, last_post, gap, seen = 0, 0.0, it["min_interval"], {}
        if it["state_path"] == "ui":
            return await _play_ui(browser, n, cand, it, dry_run, policy_timeout, lock_wait, say, summary, log, logp, P)
        while True:
            res, st, _ = await request(it["state_path"], "GET", None)
            if res.get("error") or (res.status >= 400 and not isinstance(st, dict)):
                errors += 1
                log({"i": summary["steps"], "ts": now_iso(), "error": f"GET state: {res.get('error') or res.status}"})
                say(f"  GET state failed: {res.get('error') or res.status}")
                if errors >= MAX_ERRORS:
                    summary["reason"] = "errors"
                    break
                await asyncio.sleep(1)
                continue
            if res.status >= 400:
                st = {"_http_status": res.status, **st}
            seen = seen or _scalars(st)
            state_text = json.dumps(st, ensure_ascii=False) if st is not None else res.body.decode("utf-8", "replace")
            act, err = await asyncio.to_thread(run_policy, n, cand, state_text, policy_timeout, logp)
            if act is None:
                errors += 1
                log({"i": summary["steps"], "ts": now_iso(), "state": logged(st, res), "error": err})
                say(f"  policy error: {err}")
                if errors >= MAX_ERRORS:
                    summary["reason"] = "errors"
                    break
                continue
            if act.get("done"):
                summary["reason"], summary["answer"] = "done", act.get("answer")
                log({"i": summary["steps"], "ts": now_iso(), "state": logged(st, res), "action": act, "done": True})
                break
            path = str(act.get("_path") or it["action_path"]).replace("{N}", str(n))
            method = str(act.get("_method") or it["method"]).upper()
            body = json.dumps({k: v for k, v in act.items() if not k.startswith("_")}, ensure_ascii=False)
            if dry_run:
                log({"i": 0, "ts": now_iso(), "dry_run": True, "state": logged(st, res), "action": act,
                     "request": {"method": method, "path": path}})
                say(f"  dry run: state {_short(_scalars(st), 160)}\n  would send {method} {path} {body}")
                summary["reason"], summary["action"] = "dry-run", act
                break
            if summary["steps"] >= it["max_actions"]:
                summary["reason"] = "max-actions"
                break
            wait = last_post + gap - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            t0 = time.monotonic()
            res, j, tries = await request(path, method, body)
            last_post = time.monotonic()
            ok = 200 <= res.status < 300 and not res.get("error")
            gap = it["min_interval"]
            if ok and isinstance(j, dict) and any(k in j for k, _ in COOLDOWN_KEYS):  # the game names its pace
                gap = max(gap, cooldown_s(res, j))
            summary["steps"] += 1
            i = summary["steps"]
            log({"i": i, "ts": now_iso(), "state": logged(st, res), "action": act,
                 "request": {"method": method, "path": path}, "status": res.status, "tries": tries,
                 "secs": round(time.monotonic() - t0, 3), "response": logged(j, res),
                 **({"error": res.get("error")} if res.get("error") else {})})
            brief = _scalars(j)
            events.emit("play.step", level=n, cand=cand, i=i, action=_short(act), status=res.status, tries=tries,
                        result=_short(brief, 300))
            changed = {k: v for k, v in brief.items() if k == "status" or seen.get(k) != v}  # console: what moved
            seen.update(brief)
            say(f"  #{i:<3d} {_short(act, 50):30s} → {res.status}" + (f" after {tries - 1}×429" if tries > 1 else "")
                + (f"  {_short(changed, 110)}" if changed else f"  {res.get('error') or ''}"))
            errors = 0 if ok else errors + 1
            if errors >= MAX_ERRORS:
                summary["reason"] = "errors"
                break
    return summary


async def _play_ui(browser, n: int, cand: str, it: dict, dry_run: bool, policy_timeout: float, lock_wait: float,
                   say, summary: dict, log, logp, P) -> dict:
    """UI mode: visible text + clickable elements + screenshot → policy → clicks / keys / typing in the game frame."""
    from ..bridge import common as BC
    shots = P / f"{logp.stem}-ui"
    shots.mkdir(parents=True, exist_ok=True)
    page = fr = None
    errors, last_act = 0, 0.0
    while True:
        try:
            if fr is None or fr.is_detached():
                page, fr = await _ui_frame(browser)
            st = await _ui_state(page, fr, summary["steps"], shots / f"{summary['steps']:03d}.png")
        except Exception as exc:  # noqa: BLE001
            errors += 1
            fr = None
            log({"i": summary["steps"], "ts": now_iso(), "error": f"UI state: {exc!r}"[:300]})
            say(f"  UI state failed: {exc!r}"[:200])
            if errors >= MAX_ERRORS:
                summary["reason"] = "errors"
                return summary
            await asyncio.sleep(1)
            continue
        act, err = await asyncio.to_thread(run_policy, n, cand, json.dumps(st, ensure_ascii=False), policy_timeout, logp)
        lite = {k: (v if k != "text" else v[:2000]) for k, v in st.items() if k != "elements"}
        if act is None:
            errors += 1
            log({"i": summary["steps"], "ts": now_iso(), "state": lite, "error": err})
            say(f"  policy error: {err}")
            if errors >= MAX_ERRORS:
                summary["reason"] = "errors"
                return summary
            continue
        if act.get("done"):
            summary["reason"], summary["answer"] = "done", act.get("answer")
            log({"i": summary["steps"], "ts": now_iso(), "state": lite, "action": act, "done": True})
            return summary
        ops = act.get("_ui")
        if ops is None:
            errors += 1
            log({"i": summary["steps"], "ts": now_iso(), "state": lite, "action": act,
                 "error": "UI mode: the action needs \"_ui\": [ops]"})
            say("  policy error: UI mode needs {\"_ui\": [ops]}")
            if errors >= MAX_ERRORS:
                summary["reason"] = "errors"
                return summary
            continue
        if dry_run:
            log({"i": 0, "ts": now_iso(), "dry_run": True, "state": lite, "action": act})
            say(f"  dry run: screen {_short(st['text'][:160])}\n  would do {_short(ops, 200)}")
            summary["reason"], summary["action"] = "dry-run", act
            return summary
        if summary["steps"] >= it["max_actions"]:
            summary["reason"] = "max-actions"
            return summary
        wait = last_act + it["min_interval"] - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        t0 = time.monotonic()
        async with BC.aaction_lock(f"play ui L{n}", wait_s=lock_wait):
            errs = await _ui_do(page, fr, ops)
        if fr.is_detached() or any(isinstance(o, dict) and o.get("reload") for o in (ops if isinstance(ops, list) else [ops])):
            fr = None
        last_act = time.monotonic()
        await asyncio.sleep(0.3)  # let the page react before the next screen read
        summary["steps"] += 1
        i = summary["steps"]
        log({"i": i, "ts": now_iso(), "state": lite, "action": act, "secs": round(time.monotonic() - t0, 3),
             "status": 200 if not errs else 0, **({"error": "; ".join(errs)} if errs else {})})
        events.emit("play.step", level=n, cand=cand, i=i, action=_short(act), status=200 if not errs else 0, tries=1,
                    result=_short({"errors": errs} if errs else {"ui": "ok"}, 300))
        say(f"  #{i:<3d} {_short(ops, 60):40s} → " + ("ok" if not errs else "; ".join(errs)[:120]))
        errors = 0 if not errs else errors + 1
        if errors >= MAX_ERRORS:
            summary["reason"] = "errors"
            return summary


def play(n: int, cand: str, *, state_path=None, action_path=None, method=None, max_actions=None, min_interval=None,
         dry_run: bool = False, policy_timeout: float = 60, lock_wait: float = 120, port: int | None = None,
         say=print) -> dict:
    lv = load_level(n)
    if not (V.cand_dir(n, cand) / "policy.py").exists():
        raise OrchError(f"no {rel(V.cand_dir(n, cand) / 'policy.py')} (contract: state JSON on stdin → one action "
                        "JSON on stdout, or {\"done\": true, \"answer\": …})")
    it = settings(n, lv, state_path, action_path, method, max_actions, min_interval)
    say(f"{clock_tag(n, lv)} play L{n} {cand}: "
        + ("UI mode: screen → policy.py → clicks/keys" if it["state_path"] == "ui" else
           f"GET {it['state_path']} → policy.py → {it['method']} {it['action_path']}")
        + f" (max {it['max_actions']} actions, ≥{it['min_interval']:g}s apart)"
        + (" — DRY RUN" if dry_run else ""))
    from ..bridge import common as BC
    try:
        s = asyncio.run(_play(n, cand, it, dry_run, policy_timeout, lock_wait, port, say))
    except (BC.BridgeError, BC.ActionsHeld) as exc:
        raise OrchError(str(exc)) from exc
    s["files"] = save_answer(n, lv, cand, s["answer"]) if s["reason"] == "done" and s["answer"] is not None else []
    if not dry_run:
        events.emit("play.done", level=n, cand=cand, steps=s["steps"], reason=s["reason"], busy=s["busy"],
                    answer=_short(s["answer"]) if s["answer"] is not None else None, log=rel(s["log"]),
                    files=s["files"])
    return s


def cmd_play(n: int, cand: str, a) -> int:
    from .level import passed_event
    s = play(n, cand, state_path="ui" if getattr(a, "ui", False) else a.state_path, action_path=a.action_path, method=a.method, max_actions=a.max_actions,
             min_interval=a.min_interval, dry_run=a.dry_run, policy_timeout=a.policy_timeout, lock_wait=a.lock_wait,
             port=a.port)
    if s["reason"] == "dry-run":
        print(f"  nothing sent; log {rel(s['log'])}")
        return 0
    print(f"{clock_tag(n)} play L{n} {cand}: {s['reason']} after {s['steps']} action(s)"
          + (f", {s['busy']}×429 waited out" if s["busy"] else "") + f"; log {rel(s['log'])}")
    if s["answer"] is not None:
        print(f"  answer: {_short(s['answer'], 300)}" + (f" → {', '.join(s['files'])}" if s["files"] else ""))
    pe = passed_event(n)
    if pe:
        print(f"  level.passed L{n} (seq {pe.get('seq')}): nothing to upload; ./ccc final {n} {cand}")
    elif s["files"]:
        print(f"  next: ./ccc pack {n} {cand}.play && ./ccc web submit {n} --manifest")
    return 1 if s["reason"] == "errors" else 0
