<!-- due: 15 -->
Interactive level: a stronger policy than w2's (search, planning, information gain, learned) in
`{{L}}/cand/w3-model/policy.py`, same contract as w2's (`./ccc play {{N}} w3-model`; endpoints: {{PLAY}}): state JSON on
stdin → ONE action JSON on stdout, `{"done": true, "answer": …}` when finished, `_path` to steer (e.g. reset). Memory only via
`$CCC_PLAY_LOG` (earlier steps of the episode); deterministic, < 2 s per call; UI mode (`state_path` "ui") as in
CLAUDE.md (parse(screen) → state → decide(state)). Score it on w4's simulator `{{L}}/detective/sim/` over many episodes (fewer actions,
more wins than w2) and put `sim <wins>/<runs>, mean <k> actions` in your status. Sandbox level ({{SANDBOX}}): render a
finished episode too. You never act in the browser.
