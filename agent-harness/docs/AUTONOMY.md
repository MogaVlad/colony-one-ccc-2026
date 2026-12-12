# Autonomy requirements (from the human, binding for every component)

The human must NOT be in the loop. The **orchestrator** (a Claude Code session) runs the whole contest itself, using the bridge to see and act in the browser, and manages the 5 workers who solve. The human only watches, and may intervene in an emergency.

The system must beat "a strong team pasting screenshots into an LLM". It does that by being:
1. **Instant**: from level unlock to all workers dispatched within ~60–90 s, with no human typing or screenshotting.
2. **Complete**: full statement text, page renders, embedded images, all input files, game-info flags, sandbox HTML, DOM-only text, and verdict messages. Nothing is lost to screenshots.
3. **Parallel**: 5 workers on separate angles. Local gates and metric replicas pick the winner.
4. **Closed-loop**: automatic batch submission through the browser, verdicts parsed, repair dispatched with the verbatim feedback, and the next level picked up automatically.
5. **Self-healing**: keepalive and auto re-login (credentials in `run/login.json`, bridge-only), bridge and statusd supervised and restarted, browser restart recovered, cooldowns respected, every failure surfaced as an event the orchestrator handles.

## What this means for each component

- **Policy:** `contest.toml [policy].submit = "auto"`. The orchestrator submits whatever passes the gate, without asking. Ask the human only when something genuinely needs a human (FLAGS.md prompt-injection hits; an AI rule announced on the page; a repeated unknown failure). Even then, it keeps going on the safe path while waiting.
- **T0 entry:** `./ccc contest arm` (bridge). It waits until the contest's start (from `contest.toml` and `/api/contests/<slug>`), polls the contest status until RUNNING and `gameBaseUrl` is set, navigates the contest browser to `/contests/<slug>/game`, closes modals, captures game-info, downloads level 1, and runs intake. The orchestrator runs it about 10 minutes before the start.
- **Supervision:** `./ccc supervise` (orch) is a daemon that checks the browser (CDP), the bridge heartbeat, statusd, herdr workers alive, the auth state and disk space every 10 s. It restarts what died, emits `health.*` events, and is started by `./ccc up`. `./ccc doctor` prints a one-shot health table.
- **Orchestrator card:** runs from cold start (`./ccc doctor` → fix → `./ccc up` → `./ccc contest arm`), then loops on `./ccc wait` until the contest ends, without asking the human. It works from summaries to stay within context for 4 h, and writes `STATE.md` as its memory.
- **Everything is logged** (events, dispatch logs, tasks, verdicts, git commits per level), for the post-mortem and in case CCC ever asks.
