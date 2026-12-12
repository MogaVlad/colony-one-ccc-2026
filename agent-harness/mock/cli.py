"""`./ccc mock ...`: run and drive the local mock platform (mock/server.py).

  mock serve [--seed S] [--portal-port 8700] [--game-port 8701] [--files-port 8702]
             [--files-mode url|zip] [--cooldown 4] [--slug SLUG] [--mode challenge|exploration] [--daemon]
  mock stop | mock status | mock reset [--seed S] [--mode M] | mock unlock N [--mode challenge|exploration]

--daemon runs the server as the systemd --user service ccc-mock-<portal_port> (systemd-run --collect), outside
herdr's cgroup, so an OOM kill of herdr does not take it down. Fallback (no user manager, or CCC_NO_SYSTEMD=1):
a detached process. run/mock.pid = "<pid> <portal> <game> <files> [<unit>]"; stop/status go through systemctl
when a unit is recorded.
  mock expire-session              kill every portal session (game API -> 401 until re-login + reload)
  mock schedule (--in S | --at ISO | --now) [--duration MIN]   move the contest start (works while running)
  mock variant v1|v2|v3            switch the game variant (v2 breaks the engine adapter on purpose; v3 has an
                                   interactive level 3, played through the game API)
  mock solve N FILE [--truth]      reference answer for an input file (v3 level 3: plays the running mock live)
  mock export N DIR                write level N's ZIP contents to DIR (no browser needed)
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOLUTIONS = Path(__file__).resolve().parent / "solutions"


def _paths():
    from harness.config import RUN
    return RUN / "mock.pid", RUN / "mock.log", RUN / "mock-state.json"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _pid_info() -> tuple[int | None, list[str], str | None]:
    """(pid, [portal, game, files] ports, systemd unit or None) from run/mock.pid."""
    try:
        parts = _paths()[0].read_text().split()
        pid = int(parts[0])
    except (OSError, ValueError, IndexError):
        return None, [], None
    unit = parts[4] if len(parts) > 4 and parts[4].startswith("ccc-mock-") else None
    return pid, parts[1:4], unit


def _running() -> int | None:
    pid, _, unit = _pid_info()
    if unit and _systemd():
        return (_unit_pid(unit) or pid) if _unit_active(unit) else None
    return pid if pid and _alive(pid) else None


# ---------------------------------------------------------------- systemd --user (same conventions as the bridge)
def _ctl(*args: str, timeout: float = 15) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=timeout)


def _systemd() -> bool:
    """A user manager we can start units in (CCC_NO_SYSTEMD=1 forces the plain detach)."""
    import shutil
    if os.environ.get("CCC_NO_SYSTEMD", "") in ("1", "true", "yes"):
        return False
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        return False
    try:
        return _ctl("show-environment", timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _unit_active(unit: str) -> bool:
    try:
        return _ctl("is-active", unit).stdout.strip() in ("active", "activating", "reloading")
    except (OSError, subprocess.TimeoutExpired):
        return False


def _unit_show(unit: str, *props: str) -> dict:
    try:
        out = _ctl("show", unit, *[f"-p{p}" for p in props]).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.partition("=")[::2] for line in out.splitlines() if "=" in line)


def _unit_pid(unit: str) -> int | None:
    try:
        return int(_unit_show(unit, "MainPID").get("MainPID") or 0) or None
    except ValueError:
        return None


def _mem_limit() -> str:
    try:
        from harness.config import cfg
        return str(cfg().get("limits", {}).get("mock_mem") or "1G")
    except Exception:  # noqa: BLE001
        return "1G"


def _start_unit(unit: str, argv: list[str], log: Path) -> tuple[bool, str]:
    """systemd-run --user --unit=<unit> --collect: a service in app.slice that gets the caller's environment
    (CCC_RUN_DIR / CCC_LEVELS_DIR / venv), its own MemoryMax and the log file for stdout/stderr."""
    _ctl("reset-failed", unit)  # a failed leftover with this name would block the start
    cmd = ["systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet", "-p", f"MemoryMax={_mem_limit()}",
           "-p", f"StandardOutput=append:{log}", "-p", f"StandardError=append:{log}", "-p", "TimeoutStopSec=10",
           f"--working-directory={ROOT}"]
    for k, v in os.environ.items():
        if k in ("_", "PWD", "OLDPWD", "SHLVL") or k.startswith("BASH_FUNC_") or "\n" in v or len(v) > 8000:
            continue
        cmd.append(f"--setenv={k}={v}")
    try:
        r = subprocess.run([*cmd, "--", *argv], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def _answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1) as r:
            return r.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except OSError:
        return False


def _server_args(a) -> list[str]:
    args = ["--portal-port", str(a.portal_port), "--game-port", str(a.game_port), "--files-port", str(a.files_port),
            "--files-mode", a.files_mode, "--cooldown", str(a.cooldown), "--session-idle", str(a.session_idle)]
    if a.auto_login:
        args.append("--auto-login")
    start_in = _start_in(a)
    if start_in is not None:
        args += ["--start-in", str(start_in)]
    if a.duration is not None:
        args += ["--duration", str(a.duration)]
    if a.variant:
        args += ["--variant", a.variant]
    if a.action_cooldown is not None:
        args += ["--action-cooldown", str(a.action_cooldown)]
    if a.mode:
        args += ["--mode", a.mode]
    if a.seed is not None:
        args += ["--seed", str(a.seed)]
    if a.slug:
        args += ["--slug", a.slug]
    return args


def _serve(a) -> int:
    pid_file, log_file, _ = _paths()
    pid = _running()
    if pid:
        print(f"mock already running (pid {pid}); `./ccc mock stop` first")
        return 1
    portal = f"http://127.0.0.1:{a.portal_port}/"
    if a.daemon:
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        log_file = log_file.resolve()
        argv = [sys.executable, "-m", "mock.server", *_server_args(a)]
        ports = f"{a.portal_port} {a.game_port} {a.files_port}"
        unit, p = None, None
        if _systemd():
            unit = f"ccc-mock-{a.portal_port}"
            if _unit_active(unit):
                print(f"unit {unit} is already active (a mock on port {a.portal_port} from another run dir?); "
                      f"systemctl --user stop {unit}")
                return 1
            ok, msg = _start_unit(unit, argv, log_file)
            if not ok:
                print(f"systemd-run failed ({msg[:200]}); starting it directly instead")
                unit = None
        pid_file.unlink(missing_ok=True)
        if unit is None:
            log = open(log_file, "ab")
            p = subprocess.Popen(argv, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True, env=os.environ.copy())
            pid_file.write_text(f"{p.pid} {ports}\n")
        pid = p.pid if p else None
        for _ in range(150):
            if unit and not pid:
                pid = _unit_pid(unit)
                if pid:
                    pid_file.write_text(f"{pid} {ports} {unit}\n")
            if pid and _answers(portal + "api/contests/scores"):
                break
            if (p is not None and p.poll() is not None) or (unit and not _unit_active(unit)):
                code = p.returncode if p is not None else _unit_show(unit, "ExecMainStatus").get("ExecMainStatus")
                print(f"mock server exited ({code}); see {log_file}")
                pid_file.unlink(missing_ok=True)
                return 1
            time.sleep(0.1)
        else:
            print(f"mock did not answer on {portal} within 15 s; see {log_file}")
        how = f"systemd unit {unit}" if unit else "detached"
        print(f"mock running (pid {pid}, {how}), log {log_file}")
        _print_urls(a.portal_port, a.game_port, a.files_port)
        return 0
    from . import server
    pid_file.write_text(f"{os.getpid()} {a.portal_port} {a.game_port} {a.files_port}\n")
    try:
        server.serve(a.seed, a.portal_port, a.game_port, a.files_port, a.files_mode, a.cooldown, a.slug,
                     session_idle=a.session_idle, auto_login=a.auto_login, start_in=_start_in(a),
                     duration_min=a.duration, variant=a.variant, mode=a.mode,
                     **({"action_cooldown": a.action_cooldown} if a.action_cooldown is not None else {}))
    finally:
        if pid_file.exists() and pid_file.read_text().split()[0] == str(os.getpid()):
            pid_file.unlink()
    return 0


def _start_in(a) -> float | None:
    """Seconds until the contest start from --start-in / --start-at (ISO, UTC if no offset), or None."""
    if getattr(a, "start_in", None) is not None:
        return a.start_in
    if getattr(a, "start_at", None):
        from datetime import datetime, timezone
        t = datetime.fromisoformat(a.start_at.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return (t - datetime.now(timezone.utc)).total_seconds()
    return None


def _schedule(a) -> int:
    st = _state()
    if not st:
        print("no mock state yet; run `./ccc mock serve` once")
        return 1
    start_in = 0.0 if a.now else _start_in(a)
    if start_in is None and a.duration is None and a.frozen_min is None:
        print("give --in S, --at ISO, --now, --duration MIN and/or --frozen-min M")
        return 1
    if a.frozen_min is not None:
        st["frozen_min"] = a.frozen_min
    if start_in is not None:
        st["contest_start_ms"] = int(time.time() * 1000 + start_in * 1000)
    if a.duration is not None:
        st["duration_min"] = a.duration
    _write(st)
    start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st["contest_start_ms"] / 1000))
    print(f"mock contest starts {start} (in {st['contest_start_ms'] / 1000 - time.time():.0f}s), "
          f"duration {st.get('duration_min') or 240} min")
    return 0


def _variant(a) -> int:
    st = _state()
    if not st:
        print("no mock state yet; run `./ccc mock serve` once")
        return 1
    from .levels import set_name
    old = st.get("variant") or "v1"
    st["variant"] = a.name
    _write(st)
    print(f"mock variant {a.name}; reload the game page to see it"
          + (" (v3 plays another level set than v1/v2: `./ccc mock reset` for clean progress)"
             if set_name(old) != set_name(a.name) else ""))
    return 0


def _print_urls(pp: int, gp: int, fp: int) -> None:
    st = _state()
    slug = st["slug"] if st else "<slug>"
    print(f"  portal  http://127.0.0.1:{pp}/contests/{slug}/game   (training page /challenges/weather-watch)")
    print(f"  game    http://localhost:{gp}/")
    print(f"  files   http://127.0.0.1:{fp}/")


def _stop(a) -> int:
    pid_file = _paths()[0]
    pid = _running()
    _, _, unit = _pid_info()
    if not pid:
        print("mock not running")
        pid_file.unlink(missing_ok=True)
        return 0
    if unit and _systemd():
        try:
            _ctl("stop", unit, timeout=30)  # SIGTERM, SIGKILL after TimeoutStopSec=10
        except (OSError, subprocess.TimeoutExpired):
            pass
        if not _unit_active(unit):
            pid_file.unlink(missing_ok=True)
            print(f"mock stopped (pid {pid}, unit {unit})")
            return 0
        print(f"systemctl --user stop {unit} did not stop it; killing pid {pid}")
    os.kill(pid, signal.SIGTERM)
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    else:
        os.kill(pid, signal.SIGKILL)
    pid_file.unlink(missing_ok=True)
    print(f"mock stopped (pid {pid})")
    return 0


def _state() -> dict | None:
    from .server import load_state
    return load_state(_paths()[2])


def _write(st: dict) -> None:
    from .server import write_state
    write_state(_paths()[2], st)


def _reset(a) -> int:
    from .server import DEFAULT_SEED, new_state
    old = _state()
    seed = a.seed if a.seed is not None else (old or {}).get("seed", DEFAULT_SEED)
    if old and "slug" in old:
        slug = old["slug"]
    else:
        from harness.config import cfg
        slug = cfg()["contest"]["slug"]
    st = new_state(seed, slug)
    start_in = _start_in(a)
    if start_in is not None:
        st["contest_start_ms"] = int(time.time() * 1000 + start_in * 1000)
    if old:  # keep sessions/tokens so an open browser stays logged in, and the UI variant
        st["sessions"], st["tokens"] = old.get("sessions", {}), old.get("tokens", {})
        if old.get("variant"):
            st["variant"] = old["variant"]
        st["mode"] = old.get("mode", st["mode"])
    if a.mode:
        st["mode"] = a.mode
    _write(st)
    print(f"mock state reset: level 1, seed {seed}, slug {slug}, mode {st['mode']}")
    return 0


def _unlock(a) -> int:
    from . import levels as lv
    st = _state()
    if not st:
        print("no mock state yet; run `./ccc mock serve` once")
        return 1
    g = lv.game(st.get("variant"))
    n = max(1, min(a.level, g.count))
    now = int(time.time() * 1000)
    for k in range(1, n):  # mark earlier levels passed
        L = st["levels"].setdefault(str(k), {"passedAt": None, "passedFiles": {}, "submissions": []})
        for f in g.scored(k):
            L["passedFiles"][f] = L["passedFiles"].get(f) or now
        L["passedAt"] = L["passedAt"] or now
    st["highest"] = n
    if a.mode:
        st["mode"] = a.mode
    _write(st)
    print(f"mock: level {n} unlocked (mode {st.get('mode')})")
    return 0


def _expire(a) -> int:
    st = _state()
    if not st:
        print("no mock state yet; run `./ccc mock serve` once")
        return 1
    n = len(st.get("sessions") or {})
    st["sessions"] = {}
    _write(st)
    print(f"mock: {n} portal session(s) invalidated; current-user and game API now 401 until re-login + reload")
    return 0


def _status(a) -> int:
    pid = _running()
    st = _state()
    _, parts, unit = _pid_info()
    ports = [int(x) for x in parts] if pid and len(parts) == 3 else None
    if pid and unit:
        s = _unit_show(unit, "ActiveState", "MemoryCurrent", "MemoryMax")
        mem = lambda v: f"{int(v) / 2**20:.0f}M" if (v or "").isdigit() else (v or "?")
        print(f"server: running pid {pid} (systemd unit {unit}, {s.get('ActiveState')}, memory "
              f"{mem(s.get('MemoryCurrent'))} of max {mem(s.get('MemoryMax'))})")
    elif pid:
        print(f"server: running pid {pid} (detached)")
    else:
        print("server: stopped" + (f" (unit {unit} inactive; see {_paths()[1]})" if unit else ""))
    if ports:
        _print_urls(*ports)
    if st:
        now = time.time() * 1000
        start, dur = st["contest_start_ms"], (st.get("duration_min") or 240) * 60000
        status = "OPEN_REGISTRATION" if now < start else "FINISHED" if now >= start + dur else "RUNNING"
        print(f"contest {status}  start {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(start / 1000))}  "
              f"({(start - now) / 1000:+.0f}s from now)  duration {dur / 60000:g} min")
        print(f"variant {st.get('variant') or 'v1'}  seed {st['seed']}  slug {st['slug']}  mode {st.get('mode')}  "
              f"gameScore.level {st['highest']}  "
              f"sessions {len(st.get('sessions') or {})}  game tokens {len(st.get('tokens') or {})}")
        d = st.get("danger") or {}
        print(f"danger: 'Reset level' clicked {d.get('resetLevelClicks', 0)} time(s)"
              + (f", levels {[c['level'] for c in d.get('clicks', [])]}" if d.get("clicks") else ""))
        for n, L in sorted(st["levels"].items(), key=lambda kv: int(kv[0])):
            passed = [f for f, v in L["passedFiles"].items() if v]
            print(f"  level {n}: passedAt={L['passedAt']} passedFiles={passed} submissions={len(L['submissions'])}")
    return 0


def _solve(a) -> int:
    from . import levels as lv
    text = Path(a.file).read_text(encoding="utf-8")
    st = _state()
    g = lv.game((st or {}).get("variant"))
    if not 1 <= a.level <= g.count:
        print(f"no level {a.level} in variant {g.name}", file=sys.stderr)
        return 1
    cid = g.cid(a.level)
    if a.truth:
        from .server import DEFAULT_SEED
        seed = st["seed"] if st else DEFAULT_SEED
        hit = lv.find_input(seed, text)
        if not hit or hit[0] != cid:
            print(f"input is not a generated level {a.level} file for seed {seed} ({g.name})", file=sys.stderr)
            return 1
        if cid == "hunt" and hit[1] != "0-example":  # the logger of the current episode
            ep = ((st or {}).get("hunt") or {}).get("episode", 1)
            x, y = lv.hunt_treasure(seed, ep)
            sys.stdout.write(f"{x} {y}\n")
            return 0
        sys.stdout.write(lv.level(seed, hit[0]).expected[hit[1]])
        return 0
    sol = SOLUTIONS / g.solver(a.level)
    if not sol.exists():
        print(f"no reference solution {sol}", file=sys.stderr)
        return 1
    extra = []
    seed = st["seed"] if st else None
    hit = lv.find_input(seed, text) if seed is not None else None
    if cid == "hunt" and not (hit and hit[1] == "0-example"):
        pid = _running()  # the world file hides the logger: play the running mock live
        parts = _paths()[0].read_text().split() if pid else []
        if len(parts) < 2:
            print("level 3 (v3) is interactive: start the mock first (`./ccc mock serve --daemon --variant v3`)",
                  file=sys.stderr)
            return 1
        extra = ["--portal", f"http://127.0.0.1:{parts[1]}", "--level", str(a.level)]
    return subprocess.run([sys.executable, str(sol), a.file, *extra]).returncode


def _export(a) -> int:
    import io
    import zipfile

    from . import pdfs
    from .server import DEFAULT_SEED
    st = _state()
    seed = a.seed if a.seed is not None else (st["seed"] if st else DEFAULT_SEED)
    variant = a.variant or (st or {}).get("variant")
    out = Path(a.dir)
    out.mkdir(parents=True, exist_ok=True)
    data = pdfs.build_zip(seed, a.level, variant)
    if a.zip:
        (out / f"level-{a.level}.zip").write_bytes(data)
    else:
        zipfile.ZipFile(io.BytesIO(data)).extractall(out)
    print(f"level {a.level} (seed {seed}) -> {out}: " + ", ".join(sorted(p.name for p in out.iterdir())))
    return 0


def register(sub) -> None:
    p = sub.add_parser("mock", help="local mock of codingcontest.org + game, for tests and rehearsals")
    ms = p.add_subparsers(dest="mock_cmd", required=True)

    s = ms.add_parser("serve", help="run the mock portal + game + files servers")
    s.add_argument("--seed", type=int, default=None, help="level content seed (default: keep state's, else 2026)")
    s.add_argument("--portal-port", type=int, default=8700)
    s.add_argument("--game-port", type=int, default=8701)
    s.add_argument("--files-port", type=int, default=8702)
    s.add_argument("--files-mode", choices=["url", "zip"], default="url",
                   help="level/{n}/files answers JSON {url} (real, default) or the ZIP itself")
    s.add_argument("--cooldown", type=float, default=4.0, help="per-file resubmit cooldown, seconds")
    s.add_argument("--slug", default=None, help="contest slug (default: contest.toml contest.slug)")
    s.add_argument("--session-idle", type=float, default=0,
                   help="portal session idle timeout in seconds (0 = never; only portal requests keep it alive)")
    s.add_argument("--auto-login", action="store_true",
                   help="skip /login: a logged-out browser opening the game page gets a session (not like the real site)")
    s.add_argument("--start-in", type=float, default=None,
                   help="scheduled start: contest is OPEN_REGISTRATION for S seconds, then RUNNING (default: running now)")
    s.add_argument("--start-at", default=None, help="scheduled start as ISO time (UTC unless an offset is given)")
    s.add_argument("--duration", type=float, default=None, help="contest length in minutes (default 240)")
    s.add_argument("--variant", choices=["v1", "v2", "v3"], default=None,
                   help="v2: renamed buttons, per-file inputs in a closed <details>, verdict only as HTML in the DOM, "
                        "files at /api/v2/stages/{n}/bundle. v3: level 3 is interactive (grid world played through "
                        "POST /api/contestant/level/3/action), level 4 is v1's level 3 (default: keep state's, else v1)")
    s.add_argument("--action-cooldown", type=float, default=None,
                   help="v3 interactive level: seconds between two game actions (default 0.3)")
    s.add_argument("--mode", choices=["challenge", "exploration"], default=None,
                   help="exploration: every level open, all levels shown as tabs (default: keep state's, else challenge)")
    s.add_argument("--daemon", action="store_true", help="run in the background (pid in run/mock.pid)")
    s.set_defaults(func=_serve)

    ms.add_parser("stop", help="stop the background mock").set_defaults(func=_stop)
    ms.add_parser("status", help="server and progress state").set_defaults(func=_status)

    r = ms.add_parser("reset", help="progress back to level 1 (works while running); contest starts now")
    r.add_argument("--seed", type=int, default=None)
    r.add_argument("--start-in", type=float, default=None, help="schedule the start S seconds from now instead")
    r.add_argument("--start-at", default=None, help="schedule the start at this ISO time instead")
    r.add_argument("--mode", choices=["challenge", "exploration"], default=None,
                   help="contest mode after the reset (default: keep the current one)")
    r.set_defaults(func=_reset)

    ms.add_parser("expire-session", help="invalidate all portal sessions (tests the bridge's re-login)"
                  ).set_defaults(func=_expire)

    va = ms.add_parser("variant", help="switch the game variant while running (reload the game page)")
    va.add_argument("name", choices=["v1", "v2", "v3"])
    va.set_defaults(func=_variant)

    sc = ms.add_parser("schedule", help="move the contest start/duration (tests `contest arm`)")
    sc.add_argument("--in", dest="start_in", type=float, default=None, help="start S seconds from now")
    sc.add_argument("--at", dest="start_at", default=None, help="start at this ISO time (UTC unless offset)")
    sc.add_argument("--now", action="store_true", help="start now")
    sc.add_argument("--duration", type=float, default=None, help="contest length in minutes")
    sc.add_argument("--frozen-min", type=float, default=None,
                    help="the last M minutes report STATS_FROZEN (the real platform's scoreboard freeze); 0 = none")
    sc.set_defaults(func=_schedule)

    u = ms.add_parser("unlock", help="jump to level N (earlier levels marked passed)")
    u.add_argument("level", type=int)
    u.add_argument("--mode", choices=["challenge", "exploration"], default=None)
    u.set_defaults(func=_unlock)

    v = ms.add_parser("solve", help="print the reference answer for an input file")
    v.add_argument("level", type=int)
    v.add_argument("file")
    v.add_argument("--truth", action="store_true", help="print the hidden truth instead of running mock/solutions")
    v.set_defaults(func=_solve)

    e = ms.add_parser("export", help="write level N's files (unzipped) to DIR without a browser")
    e.add_argument("level", type=int)
    e.add_argument("dir")
    e.add_argument("--seed", type=int, default=None)
    e.add_argument("--zip", action="store_true", help="write level-N.zip instead of its contents")
    e.add_argument("--variant", choices=["v1", "v2", "v3"], default=None, help="level set (default: state's)")
    e.set_defaults(func=_export)
