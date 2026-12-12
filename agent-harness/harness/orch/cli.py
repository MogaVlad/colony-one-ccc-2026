"""Orchestration commands: up, down, statusd, supervise, doctor, say, dispatch, dispatch-pilot, status, mark, level, gameinfo, export,
run, verify, gate, diff, gen, pack, probes, pool, board, news, play, burst, final, orch-cmd, orch-register,
autopilot, selftest."""
from __future__ import annotations

import argparse
import functools
import sys

from .common import OrchError, parse_only


def _lvl(s: str) -> int:
    s = str(s).lower().lstrip("l")
    if not s.isdigit():
        raise argparse.ArgumentTypeError(f"level must be a number (got {s!r})")
    return int(s)


def _safe(fn):
    @functools.wraps(fn)
    def wrap(a):
        try:
            return fn(a)
        except OrchError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            return 130
    return wrap


@_safe
def _up(a):
    from . import team
    return team.up(parse_only(a.only), a.dry_run, a.launcher, a.warmup, pilot=not a.no_pilot)


@_safe
def _down(a):
    from . import team
    return team.down(parse_only(a.only))


@_safe
def _statusd(a):
    from . import team
    return team.cmd_statusd(a.foreground, a.stop, a.status)


@_safe
def _say(a):
    from . import team
    return team.say(parse_only(a.only), " ".join(a.text))


@_safe
def _dispatch(a):
    from . import level
    return level.cmd_dispatch(a)


@_safe
def _dispatch_pilot(a):
    from . import level
    return level.cmd_dispatch_pilot(" ".join(a.goal), a.level, a.cap, a.no_send)


@_safe
def _status(a):
    from . import level
    return level.cmd_status(a.N)


@_safe
def _mark(a):
    from . import level
    return level.cmd_mark(a.N, a.worker, a.state, " ".join(a.summary))


@_safe
def _level(a):
    from . import level
    return level.cmd_level(a.N, a.set or [], a.sync)


@_safe
def _gameinfo(a):
    from . import level
    return level.cmd_gameinfo()


@_safe
def _export(a):
    from . import level
    return level.cmd_export(a.N, a.grep, a.last)


@_safe
def _run(a):
    from . import verify
    which = "example" if a.example else ("tests" if a.tests else "all")
    return verify.cmd_run(a.N, a.cand, which, a.j)


@_safe
def _verify(a):
    from . import verify
    return verify.cmd_verify(a.N, a.cand, a.json, a.no_run, a.j)


@_safe
def _gate(a):
    from . import verify
    return verify.cmd_gate(a.N, a.cand, a.no_run, a.j)


@_safe
def _diff(a):
    from . import verify
    return verify.cmd_diff(a.N, a.a, a.b, a.input, a.first)


@_safe
def _gen(a):
    from . import verify
    return verify.cmd_gen(a.N, a.count, a.size, a.start)


@_safe
def _pack(a):
    from . import pack
    return pack.cmd_pack(a.N, a.cand, a.force, a.only, a.all_files, a.pick)


@_safe
def _final(a):
    from . import pack
    return pack.cmd_final(a.N, a.cand, a.no_commit, a.no_smoke)


@_safe
@_safe
def _policy(a):
    from . import policy
    return policy.cmd_policy(a.args)


@_safe
def _relaunch(a):
    from . import team
    print(team.relaunch(a.worker, a.model, a.effort, a.fresh))
    return 0


@_safe
def _autopilot(a):
    from . import autopilot
    return autopilot.cmd_autopilot(a)


@_safe
def _orch_register(a):
    from . import team
    return team.cmd_orch_register(a.launcher, a.dry_run)


@_safe
def _orch_cmd(a):
    from . import sysd, team
    scoped = sysd.scope_ok() and not a.no_scope
    if not scoped:
        print("WARN: no systemd --user scope: the orchestrator runs WITHOUT a memory cap", file=sys.stderr)
    print(team.orchestrator_cmd(a.launcher, a.name, a.prompt, scoped=scoped, resume=a.resume))
    return 0


@_safe
def _play(a):
    from . import play
    return play.cmd_play(a.N, a.cand, a)


@_safe
def _burst(a):
    from . import burst
    return burst.cmd_burst(a)


@_safe
def _probes(a):
    from . import probes
    return probes.cmd_probes(a.N, a.k)


@_safe
def _pool(a):
    from . import final
    return final.cmd_pool(a.N, a.scan)


@_safe
def _board(a):
    from . import final
    return final.cmd_board(a.N, a.json)


@_safe
def _news(a):
    from . import final
    return final.cmd_news(a.N, " ".join(a.text))


def _supervise(a):
    from . import health
    return health.cmd_supervise(a)


@_safe
def _doctor(a):
    from . import health
    return health.cmd_doctor(a)


@_safe
def _selftest(a):
    from . import selftest
    return selftest.main(a)


def register(sub) -> None:
    p = sub.add_parser("up", help="start the 5 worker panes in herdr (+ statusd)")
    p.add_argument("--only", help="comma list of workers (w2,w5 or full names)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--launcher", help="override [workers].launcher (default claude)")
    p.add_argument("--warmup", action="store_true", help="after start: 'Read CLAUDE.md and STATE.md, reply READY <name>'")
    p.add_argument("--no-pilot", action="store_true", help="do not launch the pilot (6th pane)")
    p.set_defaults(func=_up)

    p = sub.add_parser("down", help="/exit the workers and close only the panes in run/panes.json")
    p.add_argument("--only")
    p.set_defaults(func=_down)

    p = sub.add_parser("statusd", help="worker status daemon (emits worker.status events)")
    p.add_argument("--foreground", action="store_true")
    p.add_argument("--stop", action="store_true")
    p.add_argument("--status", action="store_true")
    p.set_defaults(func=_statusd)

    p = sub.add_parser("say", help="send a one-line prompt to workers (no level needed)")
    p.add_argument("--only")
    p.add_argument("text", nargs="+")
    p.set_defaults(func=_say)

    p = sub.add_parser("dispatch", help="render levels/lN/tasks/*.md and nudge workers through herdr")
    p.add_argument("N", type=_lvl)
    p.add_argument("--only", help="comma list of workers")
    p.add_argument("--repair", metavar="FEEDBACK", help="repair round; pass the judge feedback verbatim")
    p.add_argument("--flip", nargs=2, metavar=("W", "READING"), help="interpretation flip for worker W")
    p.add_argument("--adjudicate", nargs=2, metavar=("A", "B"), help="ask the detective to decide between 2 candidates")
    p.add_argument("--by", help="adjudicator (default w4-detective)")
    p.add_argument("--wrapup", action="store_true")
    p.add_argument("--clear", metavar="W", help="send /clear to W (comma list) first and wait until idle")
    p.add_argument("--msg", help="send a free one-liner to --only workers (default all)")
    p.add_argument("--no-send", action="store_true", help="write task files only")
    p.add_argument("--force", action="store_true", help="dispatch tasks even though the level already passed")
    p.add_argument("--pre", action="store_true", help="autopilot on level.ready: the generic task for intake's mode "
                                                      "before brief.md (once per level)")
    p.set_defaults(func=_dispatch)

    p = sub.add_parser("dispatch-pilot", help="give the pilot (browser agent) a precise goal, e.g. after capability.fail")
    p.add_argument("goal", nargs="+")
    p.add_argument("--level", type=_lvl)
    p.add_argument("--cap", help="capability (download, submit, game_info, …); adds its latest capability.fail as context")
    p.add_argument("--no-send", action="store_true")
    p.set_defaults(func=_dispatch_pilot)

    p = sub.add_parser("status", help="worker table: herdr status, state, age, summary; candidates; verdicts")
    p.add_argument("N", type=_lvl, nargs="?")
    p.set_defaults(func=_status)

    p = sub.add_parser("mark", help="write levels/lN/status/<worker>.json (workers use this)")
    p.add_argument("N", type=_lvl)
    p.add_argument("worker")
    p.add_argument("state", choices=["working", "candidate", "done", "blocked", "idle"])
    p.add_argument("summary", nargs="*", default=[])
    p.set_defaults(func=_mark)

    p = sub.add_parser("level", help="print level.json (+ game-info flags); --set key=value; --sync from brief.md")
    p.add_argument("N", type=_lvl, nargs="?")
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p.add_argument("--sync", action="store_true", help="apply game-info + brief.md fields to level.json")
    p.set_defaults(func=_level)

    p = sub.add_parser("gameinfo", help="per-level flags from the game's /game/game-info (game.info event)")
    p.set_defaults(func=_gameinfo)

    p = sub.add_parser("export", help="copy sanitized network capture into levels/lN/protocol/ for workers")
    p.add_argument("N", type=_lvl)
    p.add_argument("--grep", help="only requests whose JSON matches this regex")
    p.add_argument("--last", type=int, default=300)
    p.set_defaults(func=_export)

    p = sub.add_parser("run", help="run cand/CAND/solve.py on the level inputs → out/CAND/")
    p.add_argument("N", type=_lvl)
    p.add_argument("cand")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--example", action="store_true", help="examples only")
    g.add_argument("--all", action="store_true", help="examples + all inputs (default)")
    g.add_argument("--tests", action="store_true", help="tests/cases/*.in vs brute answers")
    p.add_argument("-j", type=int, help="parallel jobs")
    p.set_defaults(func=_run)

    p = sub.add_parser("verify", help="gate every candidate, cluster outputs, print the level verdict")
    p.add_argument("N", type=_lvl)
    p.add_argument("--cand")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-run", action="store_true", help="do not re-run stale candidates")
    p.add_argument("-j", type=int)
    p.set_defaults(func=_verify)

    p = sub.add_parser("gate", help="gate one candidate → verify/gate-CAND.json")
    p.add_argument("N", type=_lvl)
    p.add_argument("cand")
    p.add_argument("--no-run", action="store_true")
    p.add_argument("-j", type=int)
    p.set_defaults(func=_gate)

    p = sub.add_parser("diff", help="where two candidates' outputs differ")
    p.add_argument("N", type=_lvl)
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--input", help="restrict to one input (substring of its name)")
    p.add_argument("--first", action="store_true", help="show only the first differing file")
    p.set_defaults(func=_diff)

    p = sub.add_parser("gen", help="tests/gen.py SEED → tests/cases/*.in (+ validate.py, brute.py answers)")
    p.add_argument("N", type=_lvl)
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--size")
    p.add_argument("--start", type=int, default=1)
    p.set_defaults(func=_gen)

    p = sub.add_parser("pack", help="copy outputs to levels/lN/submit/ + MANIFEST.json for ./ccc web submit --manifest")
    p.add_argument("N", type=_lvl)
    p.add_argument("cand", help="candidate dir name, or 'best' (per-file best metric/score)")
    p.add_argument("--force", action="store_true", help="pack even if the gate fails (manifest marked forced)")
    p.add_argument("--only", help="comma list of file ids to include")
    p.add_argument("--all-files", action="store_true", help="include files that already have a correct verdict")
    p.add_argument("--pick", help="best only: FILE_ID=SOURCE,… take that file from SOURCE (cand or pool:<agent>; "
                                  "autopilot's probe uploads)")
    p.set_defaults(func=_pack)

    p = sub.add_parser("policy", help="effective submit policy; `policy penalty <s>` sets the wrong-upload penalty "
                                      "at runtime (run/policy.json)")
    p.add_argument("args", nargs="*")
    p.set_defaults(func=_policy)

    p = sub.add_parser("relaunch", help="same pane, same session (--resume), new model/effort, task re-sent "
                                        "(hard mode: --model fable --effort max)")
    p.add_argument("worker")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--fresh", action="store_true", help="a new session instead of --resume")
    p.set_defaults(func=_relaunch)

    p = sub.add_parser("autopilot", help="service: pre-dispatch on level.ready; verify + pack + submit SUBMIT-READY "
                                         "candidates (EXACT/THRESHOLD, policy auto)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--foreground", action="store_true")
    g.add_argument("--stop", action="store_true", help="stop it and keep it off (supervise will not restart it)")
    g.add_argument("--status", action="store_true")
    p.set_defaults(func=_autopilot)

    p = sub.add_parser("orch-register", help="orchestrator, cold start step 0: record its pane + session in run/orch.json "
                                             "(supervise repairs a bare restore)")
    p.add_argument("--launcher", help="default claude")
    p.add_argument("--dry-run", action="store_true", help="print what would be recorded")
    p.set_defaults(func=_orch_register)

    p = sub.add_parser("orch-cmd", help="print the orchestrator's launch line: claude in its own memory-capped scope")
    p.add_argument("--launcher", help="default contest.toml [orchestrator] launcher")
    p.add_argument("--name", default="ccc-orch", help="session name (-n)")
    p.add_argument("--prompt", help="first message (default: cold start; with --resume: catch up and re-wait)")
    p.add_argument("--resume", metavar="SESSION_ID", help="resume this session (after herdr restored it bare)")
    p.add_argument("--no-scope", action="store_true", help="plain launch (no systemd-run)")
    p.set_defaults(func=_orch_cmd)

    p = sub.add_parser("play", help="INTERACTIVE: GET state → cand/CAND/policy.py → POST action in the game frame, loop")
    p.add_argument("N", type=_lvl)
    p.add_argument("cand")
    p.add_argument("--state-path", help="default level.json interactive.state_path ({N} = level); \"ui\" = UI mode")
    p.add_argument("--ui", action="store_true", help="UI mode (no JSON API): screen text + elements + screenshot → "
                   "policy → {\"_ui\": [click / click_xy / key / type / wait]}")
    p.add_argument("--action-path", help="default level.json interactive.action_path")
    p.add_argument("--method", help="action method (default interactive.method, else POST)")
    p.add_argument("--max-actions", type=int, help="stop after K actions (default interactive.max_actions, else 200)")
    p.add_argument("--min-interval", type=float, help="seconds between actions (default 0.25; a cooldown the game "
                                                       "names is honoured on top)")
    p.add_argument("--dry-run", action="store_true", help="GET state, run the policy once, print the action, send nothing")
    p.add_argument("--policy-timeout", type=float, default=60, help="seconds per policy.py call (default 60)")
    p.add_argument("--lock-wait", type=float, default=120, help="seconds to wait for run/actions.lock / a pilot hold")
    p.add_argument("--port", type=int, help="CDP port of the contest browser (default CCC_CDP_PORT / contest.toml)")
    p.set_defaults(func=_play)

    p = sub.add_parser("burst", help="hard levels: headless Fable EXPLORERS x1..x6, one approach each, in capped scopes "
                                     "(--status, --stop [k], --relaunch k --approach X)")
    p.add_argument("N", type=_lvl)
    p.add_argument("--approaches", help='"A|B|C": one explorer per approach (max 6)')
    p.add_argument("--default", action="store_true", help="the default approach matrix ([burst] explorers_last_levels)")
    p.add_argument("--count", type=int, help="how many explorers (max 6): --default takes that many; with --approaches, "
                                             "top up to it with default approaches not yet covered")
    p.add_argument("--exact-count", action="store_true", help="no top-up: exactly the given approaches (non-last levels; "
                                                             "the last levels always reach [burst] explorers_last_levels)")
    p.add_argument("--model", help="default contest.toml [burst] model (fable)")
    p.add_argument("--effort", help="default [burst] effort (high)")
    p.add_argument("--minutes", type=int, help="time cap per explorer (default [burst] minutes)")
    p.add_argument("--status", action="store_true")
    p.add_argument("--stop", nargs="?", const="all", metavar="K", help="stop all explorers, or only x<K>")
    p.add_argument("--relaunch", metavar="K", help="stop x<K> and restart it with --approach")
    p.add_argument("--approach", help="with --relaunch: the new approach")
    p.add_argument("--queue", metavar='"X|Y"', help="last levels: approaches for explorers that end before the level "
                                                    "passes (taken before the default pool)")
    p.add_argument("--run-one", type=int, metavar="K", help=argparse.SUPPRESS)
    p.set_defaults(func=_burst)

    p = sub.add_parser("probes", help="scored levels: platform vs local score per upload → verify/probes.md; next probes")
    p.add_argument("N", type=_lvl)
    p.add_argument("-k", type=int, default=3, help="how many next probes to suggest (default 3)")
    p.set_defaults(func=_probes)

    p = sub.add_parser("pool", help="OPTIMIZE: the pool levels/lN/pool/<agent>/<upload name> (check.py-validated files the "
                                    "upload queue sends); --scan validates new files now")
    p.add_argument("N", type=_lvl)
    p.add_argument("--scan", action="store_true", help="validate new / changed pool files now (autopilot does it every 3 s)")
    p.set_defaults(func=_pool)

    p = sub.add_parser("board", help="FINAL level: write + print levels/lN/board.md (per file accepted / best / limit / gap, "
                                     "leaderboard, per agent contribution, stall + herding lines)")
    p.add_argument("N", type=_lvl)
    p.add_argument("--json", action="store_true", help="print board.json instead")
    p.set_defaults(func=_board)

    p = sub.add_parser("news", help='share a finding with the whole team: levels/lN/news.md + a message to the herdr workers')
    p.add_argument("N", type=_lvl)
    p.add_argument("text", nargs="+", help="the finding (one line)")
    p.set_defaults(func=_news)

    p = sub.add_parser("final", help="accept a level: final/ (+ smoke run), level.json accepted_*, STATE.md stub, git commit")
    p.add_argument("N", type=_lvl)
    p.add_argument("cand", nargs="?", help="default: the cand in submit/MANIFEST.json")
    p.add_argument("--no-commit", action="store_true")
    p.add_argument("--no-smoke", action="store_true", help="skip running final/solve.py from final/ on the example")
    p.set_defaults(func=_final)

    p = sub.add_parser("supervise", help="daemon: every 10 s check browser/bridge/auth/statusd/workers/disk, restart, emit health.*")
    p.add_argument("--foreground", action="store_true")
    p.add_argument("--once", action="store_true", help="one check pass, then exit")
    p.add_argument("--stop", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--interval", type=float, default=10.0)
    p.add_argument("--no-browser", action="store_true", help="never restart the browser")
    p.add_argument("--no-workers", action="store_true", help="never relaunch workers")
    p.set_defaults(func=_supervise)

    p = sub.add_parser("doctor", help="one-shot health table with the fix for each problem; --web: live capability probes")
    p.add_argument("--web", action="store_true", help="read-only contract probes of every capability on the live page (bridge)")
    p.add_argument("--cap", action="append", help="probe only this capability (repeatable; implies --web)")
    p.add_argument("--level", type=_lvl)
    p.add_argument("--engine-diff", action="store_true", help="compare the game engine bundle with docs/PLATFORM.md (bridge)")
    p.add_argument("--all", action="store_true", help="health table + web probes")
    p.add_argument("--port", type=int, help="CDP port (default $CCC_CDP_PORT or contest.toml)")
    p.set_defaults(func=_doctor)

    p = sub.add_parser("selftest", help="end-to-end test against the mock platform in temp dirs")
    p.add_argument("--keep", action="store_true", help="keep the temp dir")
    p.add_argument("--levels", type=int, default=1, help="how many mock levels to solve (default 1)")
    p.add_argument("--offline", action="store_true", help="skip browser/bridge/mock; test the local pipeline only")
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=_selftest)
