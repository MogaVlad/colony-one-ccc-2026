#!/usr/bin/env bash
# Fake `claude -p ... "<prompt>"` for test_burst.py: records its argv, writes a candidate for the level in
# the prompt, gates it, marks it, then sleeps (CCC_FAKE_SLEEP) like a working explorer. CCC_FAKE_LIMIT=1:
# answer with a usage-limit result instead.
prompt="${*: -1}"
task="$(sed -E 's/^Read (.*) and do it\.$/\1/' <<<"$prompt")"
k="$(basename "$task" .md)"; k="${k#x}"
n="$(sed -nE 's/^# Level ([0-9]+) .*/\1/p' "$task" | head -1)"
L="$(dirname "$(dirname "$task")")"
printf '%s\n' "$@" > "$L/burst/x$k.argv"
if [ -n "${CCC_FAKE_LIMIT:-}" ]; then
  echo '{"type":"result","subtype":"error","is_error":true,"result":"You'"'"'ve hit your limit · resets 5pm"}'
  exit 1
fi
if [ -n "${CCC_FAKE_API_ERROR:-}" ]; then  # a network blip: the CLI dies at once with an API error
  echo '{"type":"result","subtype":"error","is_error":true,"result":"API Error: Connection error."}'
  exit 1
fi
mkdir -p "$L/cand/x$k"
cat > "$L/cand/x$k/solve.py" <<'PY'
import sys
print(sum(int(x) for x in open(sys.argv[1]).read().split()))
PY
./ccc mark "$n" "x$k" working "fake: started" >/dev/null
if [ -z "${CCC_FAKE_QUICK:-}" ]; then
  ./ccc run "$n" "x$k" >/dev/null 2>&1
  ./ccc gate "$n" "x$k" >/dev/null 2>&1
fi
./ccc mark "$n" "x$k" candidate "fake x$k: sum, gate run" >/dev/null
echo '{"type":"system","subtype":"init"}'
sleep "${CCC_FAKE_SLEEP:-1}"
echo '{"type":"result","subtype":"success","is_error":false,"result":"STATUS x'"$k"' l'"$n"' candidate — fake"}'
