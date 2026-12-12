"""`pack` (submit/ + MANIFEST.json for `./ccc web submit N --manifest`) and `final` (accept a level)."""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import events
from . import compare as C
from . import final as FIN
from . import verify as V
from .common import (PY, ROOT, OrchError, author_of, clock_tag, fmt_dur, level_dir, level_elapsed, level_lock,
                     level_mode, levels_in_repo, load_level, now_iso, read_json, rel, state_file, update_level,
                     write_atomic, write_json)

MAX_COPY_BYTES = 200_000_000    # final/: skip bigger files (caches); final/solve.py must still run without them
GIT_IGNORE_BYTES = 50_000_000   # final: keep bigger level files out of git via levels/lN/.gitignore


def passed_files(n: int) -> set[str]:
    """File ids / names that already got a correct verdict on this level (from submit.result events)."""
    out = set()
    for ev in events.read(types=["submit.result"]):
        if str(ev.get("level")) == str(n) and ev.get("correct"):
            for f in (ev.get("file_id"), ev.get("file")):
                if f:
                    out.add(Path(str(f)).name)
                    out.add(str(f))
    return out


def _already_passed(lv: dict, in_rel: str, done: set[str]) -> bool:
    fid, name = V.file_id(lv, in_rel), V.upload_name(lv, in_rel)
    return any(x == fid or x == name or x.endswith(f"_{fid}.txt") or x.endswith(f"-{fid}") for x in done)


def _fresh_gate(n: int, cand: str) -> dict | None:
    """verify/gate-CAND.json if it was written for the candidate's current code, else None."""
    g = read_json(level_dir(n) / "verify" / f"gate-{cand}.json")
    return g if g and g.get("code_mtime") == V.code_mtime(V.cand_dir(n, cand)) else None


def _gate(n: int, lv: dict, cand: str) -> dict:
    g = _fresh_gate(n, cand)
    if g:
        return g
    r = V.evaluate(n, lv, cand)
    V.write_gate(n, r)
    return read_json(level_dir(n) / "verify" / f"gate-{cand}.json")


def _pick_valid(n: int, lv: dict, ins: list[str], gates: dict,
                pool: dict | None = None) -> dict[str, tuple[str, float | None]]:
    """answers: many — per input, any candidate whose output tests/check.py accepted (gate per_file valid), even if
    the candidate fails elsewhere, or a check.py-valid pool file; best SCORE first (score_dir, default max), then the
    fastest."""
    sign = -1 if str(lv.get("score_dir") or "max") == "min" else 1
    pick = {}
    for i in ins:
        name = V.upload_name(lv, i)
        best = None
        for c, g in gates.items():
            pf = ((g or {}).get("per_file") or {}).get(name, {})
            if pf.get("valid") is not True or not (V.out_dir(n, c) / name).exists():
                continue
            sc = pf.get("score")
            rank = (sc is None, -sign * (sc or 0), pf.get("secs") or 0)
            if best is None or rank < best[0]:
                best = (rank, c, sc)
        pr = (pool or {}).get(name)
        if pr:  # a tie keeps the candidate
            rank = (False, -sign * float(pr["score"]), float("inf"))
            if best is None or rank < best[0]:
                best = (rank, f"pool:{pr['agent']}", float(pr["score"]))
        if best:
            pick[i] = (best[1], best[2])
    if not pick:
        raise OrchError("answers: many — no check.py-valid output for any input yet (needs tests/check.py; ./ccc verify)")
    return pick


def _pick_best(n: int, lv: dict, ins: list[str]) -> dict[str, tuple[str, float | None]]:
    """Per input: (candidate, value) with the best per-file metric/score among gate-passing candidates. Only gates
    fresh for the candidate's current code count: `best` runs no solver (on the scored final level 11 agents keep
    editing; re-running each stale dir here outran autopilot's 300 s pack timeout, and a dir being edited is
    mid-run anyway). Only when no candidate has a fresh gate (a hand-run `pack best` before any verify) are they
    gated now."""
    mode = level_mode(lv)
    cands = V.list_cands(n)
    gates = {c: g for c in cands if (g := _fresh_gate(n, c))}
    # OPTIMIZE with a pool: never re-gate here (a queue / pool pass would run every editing agent's solver inside
    # autopilot's 300 s pack timeout); a stale candidate's own `candidate` mark refreshes its gate
    pool_has = mode == "OPTIMIZE" and bool(FIN.pool_entries(n))
    if not gates and not pool_has:
        for c in cands:
            try:
                gates[c] = _gate(n, lv, c)
            except OrchError:
                continue
    # OPTIMIZE: the pool's check.py-valid files (levels/lN/pool/<agent>/, harness/orch/final.py) compete per file
    pool = {}
    if mode == "OPTIMIZE":
        try:
            from .autopilot import wrong_files
            wrong = wrong_files(n)
        except Exception:  # noqa: BLE001
            wrong = set()
        pool = FIN.pool_best(n, lv, wrong)
    if V.answers_many(lv):
        return _pick_valid(n, lv, ins, gates, pool)
    ok = {c: g for c, g in gates.items() if g and g.get("pass")}
    if not ok and not pool:
        raise OrchError("no gate-passing candidate for `best` (run ./ccc verify first, or pack a CAND with --force)")
    has_score = bool(pool) or any(pf.get("score") is not None for g in ok.values()
                                  for pf in (g.get("per_file") or {}).values())
    if mode == "OPTIMIZE" and has_score:
        lower = str(lv.get("score_dir") or "max") == "min"
        key = "score"
    else:
        lower = (V.metric_direction(lv) or "max") == "min"
        key = "metric"
    pick = {}
    for i in ins:
        name = V.upload_name(lv, i)
        best = None
        for c, g in ok.items():
            pf = (g.get("per_file") or {}).get(name, {})
            v = pf.get(key)
            if v is None:
                v = g.get("metric") if key == "metric" else None
            if not (V.out_dir(n, c) / name).exists():
                continue
            rank = (v is None, (v if lower else -v) if v is not None else 0)
            if best is None or rank < best[0]:
                best = (rank, c, v)
        pr = pool.get(name) if key == "score" else None
        if pr:  # a tie keeps the candidate (its gate also checked the example)
            v = float(pr["score"])
            rank = (False, v if lower else -v)
            if best is None or rank < best[0]:
                best = (rank, f"pool:{pr['agent']}", v)
        if best:
            pick[i] = (best[1], best[2])
    return pick


def pack(n: int, cand: str, force: bool = False, only: list[str] | None = None, all_files: bool = False,
         picks: dict[str, str] | None = None) -> dict:
    with level_lock(n, "pack"):
        return _pack(n, cand, force, only, all_files, picks)


def _probe_value(n: int, lv: dict, source: str, name: str):
    """A probe's local estimate: the fresh gate's per-file metric of a candidate source (a pool file has none)."""
    g = None if source.startswith("pool:") else _fresh_gate(n, source)
    v = (((g or {}).get("per_file") or {}).get(name) or {}).get("metric")
    return v if isinstance(v, (int, float)) else None


def _pack(n: int, cand: str, force: bool, only: list[str] | None, all_files: bool,
          picks: dict[str, str] | None = None) -> dict:
    lv = load_level(n)
    mode = level_mode(lv)
    _, ins = V.level_files(n, lv)
    unscored = set(lv.get("unscored_files") or [])
    ins = [i for i in ins if V.file_id(lv, i) not in unscored
           and ((lv.get("upload") or {}).get(i) or {}).get("scored", True) is not False]
    if only:
        ins = [i for i in ins if V.file_id(lv, i) in only or V.upload_name(lv, i) in only]
    if not ins:
        raise OrchError("no input files to pack (check level.json inputs / --only)")
    skipped = []
    if not all_files and mode != "OPTIMIZE":
        done = passed_files(n)
        skipped = [i for i in ins if _already_passed(lv, i, done)]
        ins = [i for i in ins if i not in skipped]
        if not ins:
            raise OrchError(f"every file already has a correct verdict ({', '.join(V.file_id(lv, i) for i in skipped)}); "
                            "use --all-files to pack anyway")

    reasons: list[str] = []
    missing: list[str] = []
    if cand == "best":
        try:
            pick = _pick_best(n, lv, ins)
        except OrchError:
            if not picks:
                raise
            pick = {}
        # --pick FILE_ID=SOURCE (autopilot's probe uploads, OPTIMIZE): that file comes from SOURCE (cand | pool:<agent>)
        for i in ins:
            src = (picks or {}).get(V.file_id(lv, i))
            if src:
                pick[i] = (src, _probe_value(n, lv, src, V.upload_name(lv, i)))
        missing = [i for i in ins if i not in pick]
        if missing and (mode != "OPTIMIZE" or len(missing) == len(ins)):
            raise OrchError(f"no gate-passing output for {', '.join(V.upload_name(lv, i) for i in missing)}")
        # OPTIMIZE scores every file on its own (the platform keeps each file's best): pack what has a valid output
        ins = [i for i in ins if i in pick]
        sources = {i: pick[i] for i in ins}
        gate_pass = True
    else:
        if not V.cand_dir(n, cand).is_dir():
            raise OrchError(f"no candidate {rel(V.cand_dir(n, cand))}")
        g = _gate(n, lv, cand)
        gate_pass = bool(g.get("pass"))
        reasons = g.get("reasons") or []
        sources = {i: (cand, (g.get("per_file") or {}).get(V.upload_name(lv, i), {}).get("metric")) for i in ins}

    S = level_dir(n) / "submit"
    S.mkdir(parents=True, exist_ok=True)
    for p in S.iterdir():
        if p.is_file():
            p.unlink()
    le = lv.get("line_ending") or "\n"
    files = []
    for i in ins:
        c, val = sources[i]
        name = V.upload_name(lv, i)
        src = FIN.source_path(n, c, name)
        if not src.exists() or not C.norm_lines(C.read_text(src)):
            raise OrchError(f"{rel(src)} missing or empty; run ./ccc run {n} {c}")
        data = src.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        if le != "\n":
            data = data.replace("\n", le)
        if c.startswith("pool:") and not FIN.pool_fresh(n, c, name, data):
            missing.append(i)  # replaced after check.py judged it: the next scan validates the new bytes first
            continue
        dst = S / name
        dst.write_bytes(data.encode("utf-8"))
        files.append({"path": rel(dst), "file_id": V.file_id(lv, i), "name": name, "input": i, "source_cand": c,
                      "metric": val, "lines": len(C.norm_lines(data)), "bytes": dst.stat().st_size,
                      "sha1": hashlib.sha1(dst.read_bytes()).hexdigest()[:10],
                      **({"probe": True} if (picks or {}).get(V.file_id(lv, i)) == c else {})})
    forced = force and not gate_pass
    manifest = {"level": n, "cand": cand, "gate_pass": gate_pass or force, "forced": forced, "mode": mode,
                "gate_reasons": reasons, "packed_at": now_iso(), "packed_epoch": time.time(), "files": files,
                "skipped_already_correct": [V.file_id(lv, i) for i in skipped],
                **({"missing": [V.file_id(lv, i) for i in missing]} if missing else {})}
    write_json(S / "MANIFEST.json", manifest)
    hist = S / "history"
    hist.mkdir(exist_ok=True)
    write_json(hist / f"{now_iso().replace(':', '')}-{cand}.json", manifest)
    lines = [f"L{n} upload set — cand {cand} — gate {'PASS' if gate_pass else ('FORCED' if forced else 'FAIL')} — {manifest['packed_at']}"]
    for f in files:
        lines.append(f"  {f['name']:34s} id={f['file_id']:12s} {f['lines']:>7d} lines {f['bytes']:>10,d} B  from {f['source_cand']}"
                     + (f"  metric={f['metric']:.4g}" if isinstance(f['metric'], (int, float)) else "")
                     + ("  PROBE" if f.get("probe") else ""))
    if skipped:
        lines.append(f"  skipped (already correct): {', '.join(manifest['skipped_already_correct'])}")
    if missing:
        lines.append(f"  no valid output yet (not in this batch): {', '.join(manifest['missing'])}")
    for why in reasons if not gate_pass else []:
        lines.append(f"  gate: {why}")
    write_atomic(S / "UPLOAD.txt", "\n".join(lines) + "\n")
    return manifest


def cmd_pack(n: int, cand: str, force: bool, only: str | None, all_files: bool, pick: str | None = None) -> int:
    picks = dict(x.strip().split("=", 1) for x in pick.split(",") if "=" in x) if pick else None
    m = pack(n, cand, force, [x.strip() for x in only.split(",")] if only else None, all_files, picks)
    lv = load_level(n)
    print(f"{clock_tag(n, lv)} " + (level_dir(n) / "submit" / "UPLOAD.txt").read_text().rstrip())
    if m["gate_pass"]:
        print(f"next: ./ccc web submit {n} --manifest" + (" --force" if m["forced"] else ""))
        return 0
    print("gate FAILED: manifest written with gate_pass=false (bridge refuses it). Fix, or re-pack with --force.")
    return 1


# ---------------------------------------------------------------- final

def _copy_code(src: Path, dst: Path) -> list[str]:
    """Copy a cand dir into final/; returns the files left out for size."""
    skipped = []

    def ignore(d, names):
        out = []
        for nm in names:
            p = Path(d) / nm
            if nm in ("__pycache__", "out", ".ipynb_checkpoints") or nm.endswith(".pyc"):
                out.append(nm)
            elif p.is_file() and p.stat().st_size > MAX_COPY_BYTES:
                out.append(nm)
                skipped.append(str(p.relative_to(src)))
        return out
    shutil.copytree(src, dst, ignore=ignore, dirs_exist_ok=True)
    return skipped


def smoke_final(n: int, lv: dict, F: Path, primary: str) -> dict:
    """Run final/solve.py from final/ (cwd final/) on the examples, or the smallest input when there are none, and
    compare with what the candidate produced under ./ccc run. Catches code that only ran inside cand/<x>/."""
    solve = F / "solve.py"
    if not solve.exists():
        return {"ok": True, "skipped": "static candidate (no solve.py)"}
    L, O = level_dir(n), V.out_dir(n, primary)
    ex, ins = V.level_files(n, lv)
    if ex:
        items = [(L / i, O / "examples" / Path(e).name, L / e) for i, e in ex]
    else:
        have = [i for i in ins if (L / i).exists()]
        small = min(have, key=lambda i: (L / i).stat().st_size, default=None)
        items = [(L / small, O / V.upload_name(lv, small), None)] if small else []
    if not items:
        return {"ok": True, "skipped": "no example or input to run"}
    mode, env = level_mode(lv), V._env(n)
    timeout = V.run_timeout(n, lv, F)[0]  # final/ carries the candidate's timeout.txt / '# timeout:' line
    tol, unord = lv.get("float_tol"), bool(lv.get("unordered_lines"))
    scored = mode in ("THRESHOLD", "OPTIMIZE")
    problems, warnings, stderr = [], [], ""
    with tempfile.TemporaryDirectory(prefix="ccc-final-") as tmp:
        T = Path(tmp)
        if lv.get("batch"):
            (T / "in").mkdir()
            (T / "out").mkdir()
            for src, _, _ in items:
                shutil.copyfile(src, T / "in" / src.name)
            res = V._exec([PY, str(solve.resolve()), "--batch", str(T / "in"), str(T / "out")], F, None,
                          timeout * len(items), env)
            runs = []
            for src, own, _ in items:
                hit = next((T / "out" / x for x in (own.name, src.name, src.stem + ".out") if (T / "out" / x).exists()),
                           T / "out" / own.name)
                runs.append((res, hit))
        else:
            def one(k_item):
                k, (src, _, _) = k_item
                dst = T / f"{k}.out"
                return V._exec([PY, str(solve.resolve()), str(src.resolve())], F, dst, timeout, env), dst
            with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
                runs = list(pool.map(one, enumerate(items)))
        for (src, own, expected), (res, dst) in zip(items, runs):
            name = src.name
            got = C.read_text(dst) if dst.exists() else ""
            if res["timeout"]:
                problems.append(f"{name}: timeout after {timeout:.0f}s")
            elif res.get("oom"):
                problems.append(f"{name}: {V.killed_msg(res)}")
            elif res["rc"] != 0:
                last = (res["stderr"].strip().splitlines() or ["(no stderr)"])[-1]
                problems.append(f"{name}: rc={res['rc']}: {last[:200]}")
            elif not C.norm_lines(got):
                problems.append(f"{name}: empty output")
            elif own.exists():
                same, idx = C.compare(got, C.read_text(own), tol, unord)
                if not same:
                    msg = f"{name}: output differs from {primary}'s ./ccc run output at line {idx + 1}"
                    (warnings if scored else problems).append(msg + (" (nondeterministic?)" if scored else ""))
            elif expected is not None and expected.exists():
                same, idx = C.compare(got, C.read_text(expected), tol, unord)
                if not same and not scored:
                    problems.append(f"{name}: differs from the expected example output at line {idx + 1}")
                elif not same and not C.same_format(got, C.read_text(expected))[0]:
                    problems.append(f"{name}: {C.same_format(got, C.read_text(expected))[1]}")
            if res["rc"] != 0 and not stderr:
                stderr = res["stderr"].strip()[-1500:]
    return {"ok": not problems, "at": now_iso(), "checked": [src.name for src, _, _ in items],
            "problems": problems, "warnings": warnings, "stderr": stderr}


def final(n: int, cand: str | None, commit: bool = True, smoke: bool = True) -> dict:
    lv = load_level(n)
    L = level_dir(n)
    man = read_json(L / "submit" / "MANIFEST.json", {}) or {}
    cand = cand or man.get("cand")
    if not cand:
        raise OrchError("no CAND given and no submit/MANIFEST.json")
    F = L / "final"
    extras: list[str] = []
    if cand == "best":
        # a pool source ("pool:x3") stands for the agent's cand dir (its code, when it has one)
        srcs = [FIN.source_cand(f["source_cand"]) for f in man.get("files", [])]
        srcs = [c for c in srcs if V.cand_dir(n, c).is_dir()] or srcs
        if not srcs:
            raise OrchError("MANIFEST cand=best has no files")
        primary = max(set(srcs), key=srcs.count)
        extras = sorted(set(srcs) - {primary})
    else:
        primary = cand
    if not V.cand_dir(n, primary).is_dir():
        raise OrchError(f"no candidate {rel(V.cand_dir(n, primary))}")
    shutil.rmtree(F, ignore_errors=True)  # fully derived; no leftovers from an earlier final of another cand
    F.mkdir(parents=True)
    for c in extras:
        _copy_code(V.cand_dir(n, c), F / "extra" / c)
    skipped = _copy_code(V.cand_dir(n, primary), F)
    (F / "out").mkdir(exist_ok=True)
    if man.get("files") and man.get("cand") == cand:
        for f in man["files"]:
            p = Path(f["path"]) if Path(f["path"]).is_absolute() else ROOT / f["path"]
            if p.exists():
                shutil.copyfile(p, F / "out" / p.name)
    else:
        _, ins = V.level_files(n, lv)
        for i in ins:
            p = V.out_dir(n, primary) / V.upload_name(lv, i)
            if p.exists():
                shutil.copyfile(p, F / "out" / p.name)
    el = level_elapsed(lv)
    if not smoke:
        sm = {"ok": True, "skipped": "--no-smoke"}
    elif level_mode(lv) == "INTERACTIVE":  # the policy plays the live game: there is no example run to repeat
        sm = {"ok": True, "skipped": "INTERACTIVE level (policy.py plays the game; ./ccc play is the test)"}
    else:
        sm = smoke_final(n, lv, F, primary)
    if skipped and not sm["ok"]:
        sm["problems"].append(f"left out of final/ (> {MAX_COPY_BYTES // 1_000_000} MB): {', '.join(skipped)}")
    lv = update_level(n, accepted_cand=cand, accepted_at=now_iso(),
                      final_smoke={k: v for k, v in sm.items() if k != "stderr"})
    nxt = level_dir(n + 1)
    base_written = False
    if nxt.is_dir() and (F / "solve.py").exists():  # only final and intake write base.py; refresh it on a re-run
        b = nxt / "base.py"
        if not b.exists() or b.read_bytes() != (F / "solve.py").read_bytes():
            shutil.copyfile(F / "solve.py", b)
            base_written = True
    big = sorted(rel_l for rel_l in (str(p.relative_to(L)) for p in L.rglob("*") if p.is_file()
                                     and p.stat().st_size > GIT_IGNORE_BYTES))
    if big:
        write_atomic(L / ".gitignore", "# files over 50 MB, kept out of git by ./ccc final\n" + "\n".join(big) + "\n")
    sf = state_file()
    head = f"## L{n} — accepted {cand} at {lv['accepted_at']} ({fmt_dur(el)} after detection)"
    if not sf.exists():
        write_atomic(sf, "# STATE — cross-level memory (orchestrator is the only writer)\n")
    text = sf.read_text(encoding="utf-8")
    old_head = re.compile(rf"^## L{n} — accepted .*$", re.M)
    if old_head.search(text):  # a re-run: refresh the heading, keep the entry the orchestrator filled in
        write_atomic(sf, old_head.sub(lambda _: head, text, count=1))
        state_entry = "entry kept, heading updated"
    else:
        with open(sf, "a", encoding="utf-8") as f:
            f.write(f"\n{head}\n- task: TODO (one line)\n- decisions: TODO\n- traps: TODO\n- data: TODO\n"
                    f"- winner: {cand} ({author_of(primary)}) — approach TODO\n")
        state_entry = "stub appended"
    committed = None
    if commit and levels_in_repo() and (ROOT / ".git").exists():
        targets = [rel(L)] + ([rel(sf)] if str(sf.resolve()).startswith(str(ROOT.resolve())) else [])
        a = subprocess.run(["git", "add", "-A", *targets], cwd=ROOT, capture_output=True, text=True)
        msg = f"l{n} accepted ({cand})" + ("" if sm["ok"] else " [final smoke FAILED]")
        c = subprocess.run(["git", "commit", "-m", msg, "--", *targets], cwd=ROOT, capture_output=True, text=True)
        committed = (a.returncode == 0 and c.returncode == 0, (c.stdout + c.stderr).strip().splitlines()[:1])
    return {"cand": cand, "primary": primary, "final": rel(F), "state": rel(sf), "state_entry": state_entry,
            "committed": committed, "gitignored": big, "smoke": sm, "skipped": skipped,
            "base": rel(nxt / "base.py") if base_written else None}


def cmd_final(n: int, cand: str | None, no_commit: bool, no_smoke: bool = False) -> int:
    r = final(n, cand, commit=not no_commit, smoke=not no_smoke)
    print(f"{clock_tag(n)} final: {r['cand']} → {r['final']}; level.json accepted_*; STATE.md {r['state_entry']} ({r['state']})")
    sm = r["smoke"]
    if sm.get("skipped"):
        print(f"  smoke: skipped ({sm['skipped']})")
    elif sm["ok"]:
        print(f"  smoke: ok — {r['final']}/solve.py run from {r['final']}/ on {', '.join(sm['checked'])}")
    for w in sm.get("warnings", []):
        print(f"  smoke warning: {w}")
    if r["skipped"]:
        print(f"  left out of final/ (> {MAX_COPY_BYTES // 1_000_000} MB): {', '.join(r['skipped'])}")
    if r["base"]:
        print(f"  {r['base']} ← {r['final']}/solve.py")
    if r["gitignored"]:
        print(f"  kept out of git (>50 MB): {', '.join(r['gitignored'])}")
    if r["committed"] is None:
        print("  git: skipped" + (" (--no-commit)" if no_commit else " (levels dir outside the repo)"))
    else:
        print(f"  git commit: {'ok' if r['committed'][0] else 'FAILED'} {' '.join(r['committed'][1])}")
    if not sm["ok"]:
        author = author_of(r["primary"])
        print(f"\n!!! FINAL SMOKE FAILED: {r['final']}/solve.py does not run outside {rel(V.cand_dir(n, r['primary']))}/")
        for pr in sm["problems"]:
            print(f"  - {pr}")
        if sm.get("stderr"):
            print("  stderr:\n    " + sm["stderr"].replace("\n", "\n    "))
        print(f"  {V.PATH_HINT}")
        print(f"  fix: ./ccc dispatch {n} --only {author} --msg \"levels/l{n}/final/solve.py breaks outside your cand dir "
              f"({sm['problems'][0][:120]}). Replace '../' and cwd paths with ccckit.paths / Path(__file__).parent in "
              f"levels/l{n}/cand/{r['primary']}/solve.py, check with ./ccc gate {n} {r['primary']}, then mark done. "
              f"Your current level inherits the bug via base.py.\"")
        print(f"  then: ./ccc final {n} {r['cand']} again (re-copies, re-smokes, refreshes the next base.py, commits)")
        return 3
    print(f"next: fill the STATE.md entry for L{n} (≤10 lines), then ./ccc dispatch {n} --wrapup")
    return 0
