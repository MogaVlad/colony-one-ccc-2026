# Real platform facts: live recon, 2026-10-21

Observed by driving the human's logged-in contest browser (CDP :9222) on the **Migratory Birds** training game in Exploration mode. These facts **override** the third-party notes in ARCHITECTURE.md "Known platform facts" wherever they differ. Sanitized samples are in `docs/platform-samples/`. The real level-1 files and a reference solver are in `fixtures/birds-l1/` (gitignored, local only).

## Flow

1. Portal `https://codingcontest.org/challenges/<game-slug>`. Pick a mode card (`.mode-card`, role=button: "Challenge" timed 4 h with sequential levels, or "Exploration" with no timer and all levels open), then click "START GAME".
   - Request: `POST /api/training/<slug>/start?mode=exploration` → `{"contestName": "training-ccc-2025.11-ai-birds-367-4bae8a6c"}`
   - The page navigates to `https://codingcontest.org/contests/<contestName>/game`. On contest day the game page is `/contests/<contest-slug>/game`.
   - A cookie banner (`role=dialog name="Cookie consent"`) can block clicks. Dismiss it with "Block third-party cookies…".
2. The page embeds `<iframe src="https://birds.codingcontest.org/" title="Game Visualizer" sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-downloads allow-top-navigation-by-user-activation" allow="clipboard-read; clipboard-write">`.
   - It is a cross-origin OOPIF. **Playwright `page.on("response")` does capture its traffic** (verified).
   - The game posts `ccc:auth-ready`; the parent answers with `ccc:auth-token`.
   - Scores: the game posts `ccc:team-score-ready`; the parent posts `ccc:team-score` when the team score changes (it triggers a leaderboard refresh).
   - The game shows a "How to Play" modal on first load (PrimeVue `.p-dialog-mask`). Close it with button "Close" before clicking anything.
3. Portal SSE: `GET /api/contests/status/stream`, `GET /api/contests/scores/stream?contestSlug=<contestName>`.

## Game API (origin = game host, headers `Authorization: <token>`, `X-CCC-SLUG: <contestName>`)

Endpoints, from the game engine bundle `assets/index-*.js` (shared engine; the 2026 game will use the same one):

| Method | Path | Notes |
|---|---|---|
| GET | `/game/game-info` | **Level metadata for the whole game**, see below |
| GET | `/api/contestant/contestant-info` | `{score:{gameScore:{timeMs, level}, state:{level1:{kind, passedAt?, submissions:[…], passedFiles:{id:null|…}}}}}` |
| GET | `/api/contestant/level/{n}/files` | JSON `{url}` (signed `files.codingcontest.org` Azure SAS URL, expires in minutes), or a ZIP blob. The UI then does `<a download="level-{n}.zip">`, a **browser download**, not an XHR body |
| GET | `/api/contestant/level/{n}/input/{fileId}` | JSON `{url}` → signed URL of a single input file (`in_level-{n}_{fileId}.txt`). The UI preloads these |
| GET | `/api/contestant/level/{n}/sandbox` | **HTML of a level-specific sandbox app**, only when `levelsInfo.levels[n-1].sandbox` is true |
| POST | `/api/contestant/submit-{n}-{fileId}` | multipart `solution` (file) → see "Verdict" |
| GET | `/api/game-engine/participant/state`, `/api/game-engine/leaderboard?scope=WORLD` | leaderboard (hidden by default in the UI) |
| GET | `/game/hero`, `/game/thumbnail` | images for the game header / card (cosmetic) |
| — | `/api/dev/*` | dev-only, unused |

### `game-info` (sample: `docs/platform-samples/game-info.json`)

```json
{"id":"ccc-2025.11-ai-birds","name":"Migratory Birds","tags":["CCC41","ai","data","levels"],
 "levelsInfo":{"count":6,"levels":[
   {"optimization":false,"sandbox":false,"scoreDirection":"LOWER_IS_BETTER",
    "inputFiles":["0-example","1-a","2-b","3-c","4-d","5-e"],"unscoredFiles":["0-example"]}, …]}}
```

**At T0, read this first.** It tells us, per level:
- `optimization: true` → scored level; the verdict carries `optimizationScore`, and `scoreDirection` says which way is better
- `sandbox: true` → an interactive visualizer or simulator app exists for that level
- the exact `inputFiles` ids, and which are unscored (examples)

### Verdict (`POST submit-{n}-{fileId}` response, HTTP 200)

```json
{"evaluation":{"isCorrect":false,"fileMessage":"Ordering does not match (1/5 positions correct).",
   "cases":[{"isCorrect":false,"caseState":"WRONG_SOLUTION","startLineNumber":0,"endLineNumberExcl":1,
             "caseMessage":"Ordering does not match (1/5 positions correct)."}]},
 "score":{"gameScore":{"timeMs":0,"level":1},"state":{"level1":{"kind":"levels","submissions":[{"fileId":"1-a","submittedAt":1792607818899,"result":{"correct":false,"error":"…"},"submittedBy":"100Xdev"}],"passedFiles":{"1-a":null,…}}}},
 "cooldownSec":4}
```

- Correct: `isCorrect:true`, `fileMessage:"Correct ordering."`.
- Case states seen in the code: `WRONG_SOLUTION`, `PARSING_ERROR`, `NOT_GIVEN`, and others. Per-case `optimizationScore` and `errorLineNumber` exist for optimization levels.
- **Cooldown is per file, 4 s.** A 5-file batch went through back to back.
- **Level passed:** `score.state.level{n}.passedAt` is set and `score.gameScore.level` becomes n+1. `contestant-info` is re-fetched by the UI right after.
- **Feedback is informative**: it says how many positions were correct. Use it.

## UI facts (game frame)

- "Download Level N" button (`span.header-btn-label`) → browser download `level-N.zip`.
- **One `input[type=file][multiple]`** (the drop zone). `set_input_files([...])` with files named `out_level-N_<fileId>.txt` **auto-assigns by filename ("last number in the filename picks the case") and auto-submits each**; no click needed. Per-file "Submit" buttons also exist.
- Per-file status text: "Upload to evaluate", "Incorrect", …; a "COOLDOWN 2S" banner; a team submissions feed ("TEAM SUBMISSIONS · LIVE DURING CONTEST") showing `teamName time fileId message`.
- Level tabs and the visible text "Level N"; the leaderboard is hidden by default ("LEADERBOARD HIDDEN · Show").
- Sandbox levels: the game fetches the sandbox HTML, makes a `blob:` URL, and shows it in an iframe (`.sandbox-frame`, 900 px). It talks to it by postMessage:
  - the sandbox posts `{type:"ccc:sandbox-ready"}`
  - the game posts `{input, solution, feedback:{caseState, message, errorLine, score}}`
  - the sandbox has `data-ccc-input` / `data-ccc-solution` fields
  - it can be opened in a new tab

  **So we can load a level's sandbox HTML locally in headless Chromium, post our own `{input, solution}`, and screenshot it. That is a visual check of our outputs.**

## Level ZIP (Birds L1)

`in_level-1_0-example.txt`, `in_level-1_{1-a,2-b,3-c,4-d,5-e}.txt`, `out_level-1_0-example.txt`, `level-1.pdf` (a PowerPoint export, text extractable with `pdftotext -layout`). Data traps seen: number words (`seventeen`) and a mojibake header `Temperature [Â°C]`, i.e. UTF-8 decoded as Latin-1 upstream. Intake must normalise this.

## Implications

- Submission is easiest and most robust through the **batch file input** (no token handling). Keep the in-frame `fetch` API path as the alternative.
- Downloads must be caught as **browser downloads** (CDP `Browser.setDownloadBehavior` with `eventsEnabled`). The signed-URL fetch can also be done in-frame (`files.codingcontest.org` is in the game's connect-src).
- The bridge should save `game-info` to `run/capture/game-info.json` and to every `levels/lN/raw/`, and emit `game.info` with the per-level flags. Intake and the orchestrator use those flags to set the mode (`optimization` → OPTIMIZE) and whether a sandbox exists.

## Auth and session (checked 2026-10-21)

- Cookies: `SESSION` (httpOnly, **session-only**, no expiry: lost on browser restart) and `XSRF-TOKEN` (readable, session-only; Angular sends it back as the `X-XSRF-TOKEN` header). A server-side idle timeout is likely (Spring Session; length unknown).
- `GET /api/auth/current-user` → 200 + user JSON when logged in. This is the cheap liveness and keepalive check.
- `POST /api/auth/login {"username","password"}` → user JSON. **No captcha on login** (captcha only on registration). The UI is the login page on `/login`, fields `signinUsername` / `signinPassword`.
- The game iframe uses its own token (`POST /api/game-token {contestSlug}` from the portal, delivered by postMessage). After a re-login, **reload the game page** so the portal fetches a fresh token.
