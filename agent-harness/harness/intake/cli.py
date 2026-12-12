"""CLI: `./ccc intake N [--force] [--from DIR]`, `./ccc profile FILE...`, `./ccc scan FILE...`."""
from __future__ import annotations

import fnmatch
import json
import shutil
import sys
from pathlib import Path


def _cmd_intake(a) -> int:
    from ..config import level_dir
    from .api import intake
    raw = level_dir(a.level) / "raw"
    if a.from_dir:
        src = Path(a.from_dir).expanduser()
        if not src.is_dir():
            print(f"--from: {src} is not a directory", file=sys.stderr)
            return 2
        raw.mkdir(parents=True, exist_ok=True)
        n = 0
        for p in sorted(src.iterdir()):
            if p.name.startswith(".") or not fnmatch.fnmatch(p.name, a.glob):
                continue
            dst = raw / p.name
            if p.is_dir():
                shutil.copytree(p, dst, dirs_exist_ok=True)
            elif not dst.exists() or dst.stat().st_size != p.stat().st_size or a.force:
                shutil.copy2(p, dst)
            else:
                continue
            n += 1
            print(f"copied {p} -> {dst}")
        print(f"{n} item(s) copied into {raw}")
    try:
        res = intake(a.level, force=a.force, emit=not a.no_emit, log=(lambda *x: print(*x, file=sys.stderr)))
    except Exception as exc:  # noqa: BLE001 - surface every failure as an event; never leave the orchestrator waiting
        import traceback
        traceback.print_exc()
        if not a.no_emit:
            from .. import events
            events.emit("note", text=f"intake l{a.level} FAILED: {type(exc).__name__}: {exc}. "
                                     f"Retry: ./ccc intake {a.level} --force; inspect levels/l{a.level}/raw/",
                        level=a.level, source="intake", error=f"{type(exc).__name__}: {exc}")
        print(f"intake l{a.level} FAILED: {exc}")
        return 3
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return 0 if res.get("ok") else 2
    if not res.get("ok"):
        print(f"intake l{a.level}: {res.get('reason')}")
        return 2
    _print_summary(res)
    return 0


def _print_summary(r: dict) -> None:
    d = r["dir"]
    print(f"intake l{r['level']}  ({r['elapsed_s']}s)  {d}")
    if r["copied"] or r["updated"]:
        print(f"  placed: {len(r['copied'])} new, {len(r['updated'])} updated")
    print(f"  mode hint: {r['mode_hint']}  metric: {r['metric']}  threshold: {r['threshold']}"
          + (f"  per-file: {r['thresholds']}" if r["thresholds"] else ""))
    for why in r["mode_reasons"][:4]:
        print(f"    - {why}")
    if r.get("game_info"):
        print(f"  game-info: {r['game_info']}  sandbox: {r['sandbox']}")
    print(f"  statement: {', '.join(r['statement'][:3]) or 'NONE YET (no PDF / DOM text in raw/)'}"
          + (f" (+{len(r['statement']) - 3})" if len(r["statement"]) > 3 else ""))
    print(f"  inputs ({len(r['inputs'])}): {', '.join(r['inputs'])}")
    for i, o in r["examples"]:
        print(f"  example: {i} -> {o}")
    if r["expected_unpaired"]:
        print(f"  expected (unpaired): {', '.join(r['expected_unpaired'])}")
    if r["aux"]:
        print(f"  aux: {', '.join(r['aux'])}")
    for k, v in r["upload"].items():
        print(f"  upload: {k} -> {v['name']} (file_id {v['file_id']}{'' if v.get('scored', True) else ', unscored'})")
    print(f"  FLAGS: {r['flags']} finding(s), {r['review']} need review -> {d}/FLAGS.md")
    for e in r.get("errors") or []:
        print(f"  ERROR (stage skipped, rest done): {e}")
    for w in r["warnings"][:15]:
        if "line endings" not in w:
            print(f"  ⚠ {w}")
    for n in r["notes"][-8:]:
        print(f"  note: {n}")
    print(f"  event: {'level.ready #' + str(r['emitted']) if r['emitted'] else 'not emitted (nothing changed)'}")


def _cmd_profile(a) -> int:
    from .profile import IMG_EXT, profile_file, profile_image_dir, render_md
    rc = 0
    for f in a.files:
        p = Path(f)
        try:
            if p.is_dir():
                prof = profile_image_dir(p, str(p)) if any(x.suffix.lower() in IMG_EXT for x in p.rglob("*")) else None
                if prof is None:
                    for x in sorted(p.iterdir()):
                        if x.is_file():
                            print(render_md(profile_file(x)) if not a.json else json.dumps(profile_file(x), ensure_ascii=False))
                    continue
            else:
                prof = profile_file(p)
        except Exception as exc:  # noqa: BLE001
            print(f"{f}: {exc}", file=sys.stderr)
            rc = 1
            continue
        print(json.dumps(prof, indent=1, ensure_ascii=False) if a.json else render_md(prof))
    return rc


def _cmd_scan(a) -> int:
    from .scan import count_flags, format_findings, scan_path
    findings = []
    for f in a.files:
        p = Path(f)
        paths = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p]
        for x in paths:
            try:
                findings += scan_path(x)
            except Exception as exc:  # noqa: BLE001
                print(f"{x}: scan failed: {exc}", file=sys.stderr)
    n = count_flags(findings)
    if not a.all:
        findings = [f for f in findings if f["kind"] != "info"]
    print(format_findings(findings) if findings else "nothing found")
    print(f"-- {n} finding(s)")
    return 1 if n else 0


def register(sub) -> None:
    p = sub.add_parser("intake", help="raw level files -> statement/in/expected/FLAGS/PROFILE/level.json; emits level.ready")
    p.add_argument("level", type=int)
    p.add_argument("--force", action="store_true", help="redo everything (re-unpack, re-render, re-profile); never deletes")
    p.add_argument("--from", dest="from_dir", help="first copy files from DIR (e.g. inbox/ or ~/Downloads) into raw/")
    p.add_argument("--glob", default="*", help="with --from: only copy names matching this pattern (default *)")
    p.add_argument("--no-emit", action="store_true", help="do not emit level.ready")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.set_defaults(func=_cmd_intake)

    p = sub.add_parser("profile", help="profile data files (size, encoding, delimiter, columns, ranges, odd tokens, gaps)")
    p.add_argument("files", nargs="+")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_profile)

    p = sub.add_parser("scan", help="invisible Unicode / hidden PDF+HTML text / injection phrases; exit 1 if found")
    p.add_argument("files", nargs="+")
    p.add_argument("--all", action="store_true", help="also print informational items")
    p.set_defaults(func=_cmd_scan)
