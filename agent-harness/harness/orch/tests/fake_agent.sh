#!/usr/bin/env bash
# Stand-in for claude in herdr tests (no real usage): `./ccc up --launcher harness/orch/tests/fake_agent.sh`.
# Registers its pane as agent "claude", quits on a "/exit" line; SIGTERM = a crash (the pane drops back to its shell).
# Test hook: a line "!hog <MB>" allocates that much in a child process (inside this agent's scope) and appends
# "hog <MB> rc=<exit code>" to $CCC_FAKE_LOG (default /dev/null): the memory-cap test.
# Like claude: clears the screen at start (a TUI); a line "!limit" prints the usage-limit message.
pane="$HERDR_PANE_ID"
release() { herdr pane release-agent "$pane" --source ccc-test --agent claude >/dev/null 2>&1; }
trap 'release; exit 143' TERM
herdr pane report-agent --source ccc-test --agent claude --state idle "$pane" >/dev/null
printf '\033[2J\033[H'
sid="fake-$$"
prev=""
for a in "$@"; do [ "$prev" = "--resume" ] && sid="$a"; prev="$a"; done
limit_msg() { echo "You've hit your limit · resets 5pm"; echo "  /usage-credits to keep going"; }
echo "fake agent in $pane (pid $$, session $sid): $*"
while IFS= read -r line; do
  [ "$line" = "/exit" ] && break
  echo "got: $line"
  case "$line" in
    "!limit") limit_msg ;;
    "!hog "*)
      mb="${line#!hog }"
      python3 -c "import time; s = b'x' * ($mb * 2**20); time.sleep(2)"
      echo "hog $mb rc=$?" | tee -a "${CCC_FAKE_LOG:-/dev/null}"
      ;;
  esac
done
release
