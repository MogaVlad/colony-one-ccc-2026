<!-- due: 10 -->
Interactive level: you own the protocol. From `{{L}}/protocol/` (sanitized traffic), `{{L}}/raw/snaps/*/` (text, hidden text,
ARIA, canvases) and the statement, write `{{L}}/detective/PROTOCOL.md` by {{DUE}}. First line, for the orchestrator's
level.json: `play: state_path=/api/…/state action_path=/api/…/action method=POST` (`{N}` for the level number). Then the
state fields, the actions and their bodies, request/response shapes, cooldowns/429s, scoring, end conditions, reset.
Then `{{L}}/detective/sim/sim.py`: a local simulator that returns states shaped exactly like the live state JSON, and
`python sim.py --policy <cand>/policy.py [--episodes 50] [--seed S]` runs a policy with the play contract (state JSON on
stdin → one action JSON on stdout, `{"done": true, "answer": …}`, `_path` steering) and prints
`episodes=<n> wins=<w> mean_actions=<k>`. Replay captured states to check the sim matches. List open questions the
orchestrator must answer by poking the live game (`./ccc play {{N}} <cand> --dry-run` shows a policy's first action).
