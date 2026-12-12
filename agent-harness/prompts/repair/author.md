<!-- due: 6 -->
You wrote (part of) the rejected upload. The example passed, so the bug lives in what the example does not exercise.
Compare the example with the failing file(s): size, ties, ordering, duplicates, empty/NaN fields, number words, units,
precision/rounding, line endings. Re-read every ⚠ item in traps.md and FINDINGS.md. Use the verdict counts as a signal
("1/5 correct" ⇒ the main rule is wrong, "4/5" ⇒ an edge case). Fix, `./ccc run {{N}} {{WORKER}} --all`, gate, and mark candidate
with summary "repair{{K}}: <cause>". 6 minutes; if you cannot find it, report your top 2 suspects.
