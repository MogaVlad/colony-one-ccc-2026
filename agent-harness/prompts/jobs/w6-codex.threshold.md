<!-- due: 10 -->
Independent route: solve it your own way, without looking at other workers' cand/ code until your first candidate is marked.
Simplest plausible pass by {{DUE}}: a given column, a rule, or a linear/logistic model on the obvious features, in
`{{L}}/cand/w6-codex/`. Valid predictions file first (format = example). Score with tests/eval.py once it exists
(`./ccc gate {{N}} w6-codex`), else your own fixed 80/20 split (seed 0). Mark candidate as soon as the metric beats
{{THRESHOLD}} with margin; then improve only if the margin is thin.
