#!/usr/bin/env bash
# Friday-morning platform check (read-only, ~1 min): is the CCC platform still the engine we built for?
#
#   scripts/morning-check.sh [--game-url URL]
#
# Opens a training game in the contest browser (headless is fine), runs every bridge capability probe read-only
# plus the engine diff against docs/PLATFORM.md, checks the real contest record, then returns to the challenges page.
# Anything that is not OK → dispatch the pilot early (or fix it) before 15:20.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
GAME_URL="https://codingcontest.org/contests/training-ccc-2025.11-ai-birds-367-4bae8a6c/game"
[ "${1:-}" = "--game-url" ] && GAME_URL="$2"

echo "== browser + login"
./ccc browser status | head -3 || { echo "browser down → ./ccc browser start"; exit 1; }
./ccc browser login --auto --no-reload | tail -1

echo "== opening a training game: $GAME_URL"
./ccc web goto "$GAME_URL" >/dev/null 2>&1 || true
sleep 8

echo "== capability probes + engine diff (read-only)"
./ccc bridge doctor --web --engine-diff --no-emit
rc=$?

echo "== portal hooks (codingcontest.org bundle: login, game token, postMessage, SSE)"
ph=$(./ccc web eval --frame main "$(cat scripts/portal-hooks.js)" 2>&1)
echo "$ph" | tr -d '\n' | head -c 400; echo
if echo "$ph" | tr -d ' \n' | grep -q '"missing":\[\]'; then echo "portal hooks: OK"
else echo "portal hooks: something MISSING or unreadable (above)"; [ $rc -eq 0 ] && rc=4; fi

echo "== the real contest record"
./ccc contest status || { [ $rc -eq 0 ] && rc=3; }  # unreadable record (wrong slug, API down) is NOT OK
./ccc clock

./ccc web goto "https://codingcontest.org/challenges" >/dev/null 2>&1 || true
echo
if [ $rc -eq 0 ]; then echo "MORNING CHECK: OK"; else echo "MORNING CHECK: something failed (rc=$rc), see above"; fi
exit $rc
