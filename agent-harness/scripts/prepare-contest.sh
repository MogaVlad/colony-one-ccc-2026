#!/usr/bin/env bash
# Prepare the main repo for the real contest: archive practice state, keep the login, check health.
#
#   scripts/prepare-contest.sh            archive levels/, STATE.md, run/ (except login.json), then ./ccc doctor
#   scripts/prepare-contest.sh --dry-run  show what would happen
#
# Safe to run more than once. The contest browser (ccc-browser.service) keeps running: it lives outside run/.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
STAMP="$(date +%m%d-%H%M)"
ARCH="$ROOT/archive/practice-$STAMP"
do_() { if [ "$DRY" = 1 ]; then echo "would: $*"; else eval "$@"; fi; }

[ -f run/login.json ] || { echo "run/login.json missing: create it before archiving" >&2; exit 1; }

echo "== stopping daemons that write into run/ (browser stays up)"
for u in ccc-supervise ccc-statusd ccc-autopilot ccc-view-8765; do systemctl --user is-active --quiet "$u" && do_ "systemctl --user stop $u"; done  # a stale autopilot keeps its old event cursor
do_ "./ccc bridge stop >/dev/null 2>&1 || true"

echo "== archiving practice state to $ARCH"
do_ "mkdir -p '$ARCH'"
if [ -n "$(ls -A levels 2>/dev/null)" ]; then do_ "mv levels '$ARCH/levels' && mkdir levels"; fi
do_ "cp STATE.md '$ARCH/STATE.md' && git checkout -- STATE.md 2>/dev/null || true"
do_ "install -m 600 run/login.json '$ARCH/login.json.bak'"
do_ "mv run '$ARCH/run' && mkdir -p run && install -m 600 '$ARCH/login.json.bak' run/login.json"

echo "== contest browser: close every tab except one, park it on the dashboard (no stale training games)"
if [ "$DRY" = 0 ]; then
  "$ROOT/.venv/bin/python" -I - <<'PYX' || echo "WARN: could not tidy browser tabs"
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.connect_over_cdp("http://127.0.0.1:9222")
    ctx = b.contexts[0]
    pages = ctx.pages
    keep = pages[0] if pages else ctx.new_page()
    for pg in pages[1:]:
        pg.close()
    keep.goto("https://codingcontest.org/dashboard", wait_until="domcontentloaded")
    print("tabs now:", [x.url for x in ctx.pages])
PYX
else
  echo "would: close extra tabs, park the remaining one on /dashboard"
fi

echo "== health"
if [ "$DRY" = 0 ]; then
  ./ccc browser status | head -3 || true
  ./ccc doctor || true
  free -h | sed -n 1,2p
fi
echo "done. Next: launch the orchestrator (eval \"\$(./ccc orch-cmd)\")"
