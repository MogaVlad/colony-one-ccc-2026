<!-- due: 5 -->
`{{L}}/spec.md` + `{{L}}/tests/check.py` by {{DUE}}; `tests/brute.py` by +10 min; then `tests/gen.py` + `tests/validate.py`,
`./ccc gen {{N}} --count 100`, `./ccc verify {{N}}`. Report oracle mismatches (case file names) in your status.
Many valid outputs ("output any route that …", "if several solutions exist, print any")? Then `tests/check.py` must be an
exact VALIDATOR: exit 0 if and only if the output is valid for that input (print `SCORE=<x>` when solutions are ranked),
because verify then accepts any check.py-valid output instead of an exact match, and `brute.py` is only one valid answer.
Say `answers: many` in your status summary so the orchestrator sets it in level.json.
