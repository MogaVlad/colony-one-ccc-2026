# Surviving website or game changes: layered bridge + pilot agent

Nothing about the 2026 game is known until T0, and the platform may change before then. So every browser capability has **three layers**, tried in order, plus contract probes that find breakage before it costs time.

| Layer | What | Speed | Breaks when |
|---|---|---|---|
| 1. Engine adapter | Scripted calls for the known engine (PLATFORM.md): game-info, download, batch file input, verdict JSON | seconds | the engine API or UI changes |
| 2. Generic heuristics | Game-agnostic: any iframe on `*.codingcontest.org`, any `input[type=file]`, buttons by text (/download\|zip\|submit/i), any browser download, any JSON with `isCorrect`/`evaluation`, DOM text for verdicts | seconds | the UI is unusual (canvas-only, drag-only, multi-step) |
| 3. **Pilot agent** | A Claude session with Playwright MCP attached to the same browser. It reads accessibility snapshots and screenshots, clicks, types, uploads, reads network traffic, then **writes or patches an adapter** so layers 1–2 work again | 1–5 min the first time, seconds afterwards | almost never |

## Capabilities (each one is probed and has a fallback)

`enter` (reach the game page at T0), `game_frame`, `game_info`, `download(n)`, `inputs(n)`, `statement(n)`, `submit(n, files)`, `verdict`, `level_state`, `sandbox(n)`, `auth`.

## Mechanics

- **Adapters** live in `harness/bridge/adapters/`: `engine2026.py` (known API), `generic.py` (heuristics) and `live_<game>.py` (written by the pilot during the contest). They share one interface (one method per capability above). The bridge picks the first adapter whose `matches(game_info, url)` is true, falls back down the list per capability, and **hot-reloads** adapter files on change (or on `./ccc bridge reload`).
- **Failure surfacing:** when every scripted layer fails for a capability, the bridge emits `capability.fail {capability, level, detail, tried:[…]}` and keeps recording.
- **Contract probes:** `./ccc doctor --web` runs each capability read-only against the live page. Run it on Friday morning against a training game, and at T0 against the contest game. Every failure is a `capability.fail`.
- **Action lock:** browser *actions* (clicks, uploads, navigation) take `run/actions.lock`. When the pilot is working, the bridge keeps recording but makes no actions. Recording never stops.
- **Pilot:** launched by `./ccc up` in the workers tab with `--mcp-config` (Playwright MCP `--cdp-endpoint http://127.0.0.1:9222`) and `--strict-mcp-config`. It is the only agent with browser control; workers never get it.
  - **The orchestrator dispatches it on `capability.fail`**, with a precise goal: "deliver level 3's files into levels/l3/raw/", "submit levels/l3/submit/* and report the verdicts", or "make `download` work again".
  - It does the job by hand first (speed matters), then encodes what it learned as `live_<game>.py` and verifies it with `./ccc doctor --web --cap <capability>`.
  - It reports with `./ccc emit pilot.done '{…}'`.
  - It never reads `run/login.json` and never touches worker folders.
- **Engine-change check:** `./ccc doctor --engine-diff` fetches the game engine bundle from a training game and compares its API paths and level flags with `docs/PLATFORM.md`. Run it Friday morning.
