<!-- due: 10 -->
Simplest plausible pass by {{DUE}}: a given column, a rule, or a linear/logistic model on the obvious features, in
`{{L}}/cand/w2-fast/`. Valid predictions file first (format = example). Score with tests/eval.py once it exists
(`./ccc gate {{N}} w2-fast`), else your own fixed 80/20 split (seed 0). Mark candidate as soon as the metric beats
{{THRESHOLD}} with margin; then improve only if the margin is thin.
