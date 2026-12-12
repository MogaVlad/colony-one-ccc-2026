#!/usr/bin/env bash
# CCC 2026 harness bootstrap for a fresh Linux machine (or a check on an existing one). Idempotent, never uses sudo:
# missing system packages are reported with the apt command to run.
#
#   scripts/setup.sh              install/check everything, then run ./ccc --help, intake selftest, ccckit smoke tests
#   scripts/setup.sh --no-tests   skip the test runs (about 1 minute)
#   scripts/setup.sh --offline    never download anything; only check what is there
#   scripts/setup.sh --no-dl      skip the CPU deep-learning stack (torch, timm, sentence-transformers, open_clip, HF models)
#
# Prints a green/red checklist. Exit code 1 if any required item is red (yellow = optional / needs a manual step).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

TESTS=1
OFFLINE=0
DL=1
for a in "$@"; do
  case "$a" in
    --no-tests) TESTS=0 ;;
    --offline) OFFLINE=1 ;;
    --no-dl) DL=0 ;;
    -h | --help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "unknown option $a" >&2; exit 2 ;;
  esac
done

PW_MCP="@playwright/mcp@0.0.83"
LOG="$ROOT/run/setup"
mkdir -p "$LOG"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if [ -t 1 ]; then G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; B=$'\e[1m'; N=$'\e[0m'; else G=; R=; Y=; B=; N=; fi
RESULTS=()
FAILS=0
ok()   { RESULTS+=("${G}✔${N} $1"); }
bad()  { RESULTS+=("${R}✘${N} $1"); FAILS=$((FAILS + 1)); }
warn() { RESULTS+=("${Y}!${N} $1"); }
step() { printf '\n%s== %s%s\n' "$B" "$1" "$N"; }
# run "label" logfile timeout cmd...: output goes to run/setup/<logfile>.log, last lines shown on failure
run() {
  local logf="$LOG/$1.log" t="$2"; shift 2
  if timeout "$t" "$@" >"$logf" 2>&1; then return 0; fi
  local rc=$?
  echo "   failed (exit $rc), last lines of $logf:"; tail -n 8 "$logf" | sed 's/^/   | /'
  return $rc
}
APT=()

# ------------------------------------------------------------------ uv
step "uv"
if ! command -v uv >/dev/null 2>&1; then
  if [ "$OFFLINE" = 1 ]; then
    bad "uv missing (offline: install it from https://astral.sh/uv)"
  else
    echo "   installing uv into ~/.local/bin (no sudo)"
    if curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh >"$LOG/uv-install.log" 2>&1; then :; else tail -5 "$LOG/uv-install.log"; fi
  fi
fi
if command -v uv >/dev/null 2>&1; then ok "uv $(uv --version | awk '{print $2}')"; else bad "uv not installed"; fi

# ------------------------------------------------------------------ Python 3.12 venv + deps
step "Python 3.12 venv (.venv) + pyproject dependencies"
venv_ver() { .venv/bin/python -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null; }
if [ -x .venv/bin/python ] && [ "$(venv_ver)" = "3.12" ]; then
  echo "   .venv exists (Python $(venv_ver))"
elif [ -e .venv ]; then
  bad ".venv exists but is Python $(venv_ver || echo '?'), need 3.12: move it away (mv .venv .venv.old) and rerun"
elif command -v uv >/dev/null 2>&1; then
  if [ "$OFFLINE" = 1 ]; then
    run venv 300 uv venv --offline --python 3.12 .venv || true
  else
    run venv 600 uv venv --python 3.12 .venv || true
  fi
fi
if [ -x .venv/bin/python ] && [ "$(venv_ver)" = "3.12" ]; then
  ok "venv Python $(.venv/bin/python -V 2>&1 | awk '{print $2}')"
  offl=(); [ "$OFFLINE" = 1 ] && offl=(--offline)
  if run deps 1200 uv pip install "${offl[@]}" --python .venv/bin/python -r pyproject.toml; then
    if grep -qE "Installed|Uninstalled" "$LOG/deps.log"; then echo "   $(grep -E 'Installed|Uninstalled' "$LOG/deps.log" | tr '\n' ' ')"; else echo "   $(tail -1 "$LOG/deps.log")"; fi
  fi
  if .venv/bin/python -c "import playwright, pymupdf, numpy, pandas, scipy, sklearn, lightgbm, xgboost, PIL, cv2, skimage, networkx, ortools" 2>"$LOG/imports.log"; then
    ok "pyproject dependencies import"
  else
    bad "dependency import failed: $(tail -1 "$LOG/imports.log")"
  fi
else
  bad "no Python 3.12 venv"
fi

# ------------------------------------------------------------------ CPU deep-learning stack + cached HF models
step "Deep learning: CPU torch, timm, sentence-transformers, open_clip + cached HF models"
DL_IMPORTS="import torch, torchvision, timm, sentence_transformers, open_clip, huggingface_hub, transformers"
if [ "$DL" = 0 ]; then
  warn "deep-learning stack skipped (--no-dl)"
elif [ -x .venv/bin/python ]; then
  if .venv/bin/python -c "$DL_IMPORTS" 2>/dev/null; then
    echo "   already installed"
  elif [ "$OFFLINE" = 1 ]; then
    echo "   offline: not installing"
  else
    # CPU wheels first (the default PyPI torch pulls ~3 GB of CUDA libraries), then the rest against that torch
    run torch-install 1800 uv pip install --python .venv/bin/python torch torchvision --index-url https://download.pytorch.org/whl/cpu &&
      run dl-install 1200 uv pip install --python .venv/bin/python timm sentence-transformers open_clip_torch huggingface_hub || true
  fi
  if .venv/bin/python -c "$DL_IMPORTS; print(torch.__version__, 'cuda' if torch.cuda.is_available() else 'cpu', 'timm', timm.__version__)" >"$LOG/dl-imports.log" 2>&1; then
    ok "torch $(tail -1 "$LOG/dl-imports.log") + sentence-transformers/open_clip"
    fetch=(); [ "$OFFLINE" = 0 ] && fetch=(--fetch)
    # downloads only what does not load offline, then loads every model with HF_HUB_OFFLINE=1 (one forward pass each)
    if run dl-models 1800 .venv/bin/python scripts/dl_models.py "${fetch[@]}"; then
      ok "HF models load offline: $(tail -1 "$LOG/dl-models.log" | cut -d' ' -f1) (scripts/dl_models.py)"
    else
      bad "HF models missing offline: $(grep '^FAIL' "$LOG/dl-models.log" | awk '{print $3}' | tr '\n' ' ')(scripts/dl_models.py --fetch)"
    fi
  else
    bad "deep-learning stack does not import: $(tail -1 "$LOG/dl-imports.log") (rerun online, or --no-dl)"
  fi
fi

# ------------------------------------------------------------------ Playwright Chromium
step "Playwright Chromium"
if [ -x .venv/bin/python ]; then
  if [ "$OFFLINE" = 0 ]; then run playwright-install 900 .venv/bin/python -m playwright install chromium || true; fi
  cat >"$LOG/pw_check.py" <<'PY'
import tempfile
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)          # throwaway, never the contest profile
    pg = b.new_page()
    pg.set_content("<p id=x>ok</p>")
    assert pg.inner_text("#x") == "ok"
    print(p.chromium.executable_path)
    b.close()
PY
  if run playwright-launch 120 .venv/bin/python "$LOG/pw_check.py"; then
    ok "headless Chromium launches ($(tail -1 "$LOG/playwright-launch.log" | sed "s|$HOME|~|"))"
  else
    bad "Chromium does not launch: install system libs: sudo $ROOT/.venv/bin/python -m playwright install-deps chromium"
  fi
fi

# ------------------------------------------------------------------ system tools (no sudo: print the apt command)
step "System tools"
for t in pdftotext pdftoppm; do
  if command -v $t >/dev/null 2>&1; then ok "$t"; else bad "$t missing"; APT+=(poppler-utils); fi
done
if command -v 7z >/dev/null 2>&1 || command -v 7za >/dev/null 2>&1; then ok "7z"; else bad "7z missing"; APT+=(p7zip-full); fi
if command -v git >/dev/null 2>&1; then ok "git"; else bad "git missing"; APT+=(git); fi
if command -v curl >/dev/null 2>&1; then ok "curl"; else warn "curl missing (needed to install uv)"; APT+=(curl); fi
# C++ fast path (ccckit.native): g++ with C++20 (std::jthread, requires-clauses)
if command -v g++ >/dev/null 2>&1 && echo 'int main(){std::jthread t([]{});}' | g++ -std=c++20 -include thread -x c++ -o /dev/null - 2>/dev/null; then
  ok "g++ C++20 ($(g++ -dumpfullversion 2>/dev/null || g++ -dumpversion))"
else
  bad "g++ with -std=c++20 missing (ccckit.native)"; APT+=(build-essential)
fi
if [ -f /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf ] || [ -f /usr/share/fonts/truetype/noto/NotoSans-Regular.ttf ]; then
  ok "DejaVu/Noto font (selftest synthetic PDF)"
else
  warn "DejaVu/Noto fonts missing (one selftest check is skipped)"; APT+=(fonts-dejavu-core)
fi

# ------------------------------------------------------------------ Node / npx + Playwright MCP
step "Node / npx + $PW_MCP"
if command -v npx >/dev/null 2>&1; then
  ok "node $(node --version 2>/dev/null)"
  offl=(); [ "$OFFLINE" = 1 ] && offl=(--offline)
  if run playwright-mcp 300 npx "${offl[@]}" -y "$PW_MCP" --help; then
    ok "$PW_MCP cached (npx)"
  else
    bad "$PW_MCP could not be fetched/run (see $LOG/playwright-mcp.log)"
  fi
else
  bad "node/npx missing: curl -fsSL https://fnm.vercel.app/install | bash && fnm install --lts   (or: sudo apt-get install -y nodejs npm)"
fi

# ------------------------------------------------------------------ Claude Code, herdr
step "Claude Code, herdr"
if command -v claude >/dev/null 2>&1; then
  ok "claude $(claude --version 2>/dev/null | awk '{print $1}')"
else
  bad "claude CLI missing: curl -fsSL https://claude.ai/install.sh | bash"
fi
if command -v herdr >/dev/null 2>&1; then ok "herdr $(herdr --version 2>/dev/null | awk '{print $NF}')"; else bad "herdr missing (worker panes need it)"; fi

# ------------------------------------------------------------------ harness checks
step "Harness: ./ccc --help, intake selftest, ccckit smoke tests"
if [ -x .venv/bin/python ] && run ccc-help 60 ./ccc --help; then
  missing=""
  for c in intake profile scan wait emit; do grep -qw "$c" "$LOG/ccc-help.log" || missing="$missing $c"; done
  if [ -z "$missing" ]; then ok "./ccc --help ($(grep -o '{[^}]*}' "$LOG/ccc-help.log" | head -1 | tr ',' '\n' | wc -l) commands)"; else bad "./ccc lacks:$missing"; fi
else
  bad "./ccc --help failed"
fi
if [ "$TESTS" = 1 ] && [ -x .venv/bin/python ]; then
  if run intake-selftest 900 .venv/bin/python -m harness.intake.selftest; then
    ok "intake selftest: $(grep -E 'passed, [0-9]+ failed' "$LOG/intake-selftest.log" | tail -1)"
  else
    bad "intake selftest: $(grep -E 'passed, [0-9]+ failed' "$LOG/intake-selftest.log" | tail -1) (see $LOG/intake-selftest.log)"
  fi
  if run ccckit-smoke 600 .venv/bin/python ccckit/tests/smoke.py && grep -q "SMOKE OK" "$LOG/ccckit-smoke.log"; then
    ok "ccckit smoke"
  else
    bad "ccckit smoke (see $LOG/ccckit-smoke.log)"
  fi
  if run ccckit-smoke-dl 600 .venv/bin/python ccckit/tests/smoke_dl.py && grep -q "SMOKE_DL OK" "$LOG/ccckit-smoke-dl.log"; then
    ok "ccckit smoke_dl ($(grep -c '^SKIP' "$LOG/ccckit-smoke-dl.log") torch parts skipped)"
  else
    bad "ccckit smoke_dl (see $LOG/ccckit-smoke-dl.log)"
  fi
  if run ccckit-smoke-fast 600 .venv/bin/python ccckit/tests/smoke_fast.py && grep -q "SMOKE_FAST OK" "$LOG/ccckit-smoke-fast.log"; then
    ok "ccckit smoke_fast (C++ via ./ccc run, par.map_cases on 500 cases, search)$(grep -q '^SKIP native' "$LOG/ccckit-smoke-fast.log" && echo ': native SKIPPED')"
  else
    bad "ccckit smoke_fast (see $LOG/ccckit-smoke-fast.log)"
  fi
elif [ "$TESTS" = 0 ]; then
  warn "tests skipped (--no-tests)"
fi

# ------------------------------------------------------------------ checklist
printf '\n%s== Checklist%s\n' "$B" "$N"
for r in "${RESULTS[@]}"; do echo "  $r"; done
if [ ${#APT[@]} -gt 0 ]; then
  printf '\n%sMissing system packages:%s sudo apt-get install -y %s\n' "$Y" "$N" "$(printf '%s\n' "${APT[@]}" | sort -u | tr '\n' ' ')"
fi
echo "  logs: ${LOG#"$ROOT"/}/"
if [ "$FAILS" -gt 0 ]; then
  printf '%s%d required item(s) missing%s\n' "$R" "$FAILS" "$N"
  exit 1
fi
printf '%sall required items OK%s\n' "$G" "$N"
