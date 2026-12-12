<!-- due: 12 -->
Independent route: solve it your own way, without looking at other workers' cand/ code until your first candidate is marked.
Interactive level: the orchestrator plays the live game with your policy (`./ccc play {{N}} w6-codex`; endpoints: {{PLAY}}).
Write `{{L}}/cand/w6-codex/policy.py`, the simplest policy that reaches the goal. Contract:
- stdin: the game's state JSON, exactly as its state endpoint returns it (an HTTP error arrives as `{"_http_status": 409, …}`);
- stdout: ONE JSON object: the action body (e.g. `{"move": "N"}`); `{"done": true, "answer": "<upload text>"}` once the goal
  is reached or the answer is proven; keys starting with `_` steer the request (`{"_path": "/api/…/reset"}` = new episode).
- No hidden state: each call gets the state plus `$CCC_PLAY_LOG` (this episode's earlier steps, JSON lines);
  files next to policy.py via `Path(__file__).parent`; deterministic,
  < 2 s per call, no network, paths per CLAUDE.md.
- UI mode (level.json `interactive.state_path` = "ui": the game has no JSON API): stdin is {"_mode": "ui", "text",
  "elements", "screenshot"} and stdout {"_ui": [click / click_xy / key / type / wait / reload]} (CLAUDE.md, INTERACTIVE);
  write it as parse(screen) → state → decide(state) and wait while controls are `disabled`.
Test it against w4's simulator `{{L}}/detective/sim/` (`python {{L}}/detective/sim/sim.py --policy {{L}}/cand/w6-codex/policy.py`);
until that exists, write a minimal `cand/w6-codex/sim.py` yourself from `{{L}}/protocol/` and the statement. Many
episodes/seeds; status: `sim <wins>/<runs>, mean <k> actions`. Sandbox level ({{SANDBOX}}): also render a finished
episode's answer and look at the PNG. Then mark candidate. You never act in the browser; the orchestrator runs `./ccc play`.
