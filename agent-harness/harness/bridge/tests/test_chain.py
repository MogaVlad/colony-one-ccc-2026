"""Adapter chain filters, no browser: contest.toml [bridge] disable_adapters (live_* never disabled,
re-read on change) and CCC_BRIDGE_ADAPTERS ('a,b' only / '!a' exclude).

  .venv/bin/python -m harness.bridge.tests.test_chain
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
LIVE = '''
from harness.bridge.adapters.base import Adapter
class Live(Adapter):
    name = "live_x"
    async def download(self, ctx, n):
        return []
ADAPTER = Live()
'''
PROBE = r'''
import json, os, sys, time
from pathlib import Path
from harness.bridge import adapters
names = lambda: [a.name for a in adapters.chain()]
out = {"chain": names(), "status": {x["file"]: x.get("excluded") for x in adapters.status()}}
if os.environ.get("REWRITE"):  # change contest.toml while "running": picked up without a restart
    p = Path(os.environ["CCC_CONTEST_TOML"]); time.sleep(1.1)
    p.write_text(os.environ["REWRITE"])
    out["after_rewrite"] = names()
print(json.dumps(out))
'''


def run(tmp: Path, toml: str, env_filter: str = "", rewrite: str = "") -> dict:
    import json
    (tmp / "contest.toml").write_text(toml)
    env = dict(os.environ, CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"),
               CCC_BRIDGE_LIVE_DIR=str(tmp / "live"), CCC_CONTEST_TOML=str(tmp / "contest.toml"),
               CCC_BRIDGE_ADAPTERS=env_filter, REWRITE=rewrite)
    r = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode:
        print(r.stderr)
    return json.loads(r.stdout.strip().splitlines()[-1])


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-chain-"))
    (tmp / "live").mkdir()
    ok_all = True

    def check(name, cond, detail=""):
        nonlocal ok_all
        ok_all &= bool(cond)
        print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))

    base = "[bridge]\ndisable_adapters = []\n"
    r = run(tmp, base)
    check("default chain = engine2026, generic", r["chain"] == ["engine2026", "generic"], r["chain"])
    r = run(tmp, "[bridge]\n")
    check("missing key = nothing disabled", r["chain"] == ["engine2026", "generic"], r["chain"])
    r = run(tmp, '[bridge]\ndisable_adapters = ["generic"]\n')
    check("disable_adapters=['generic'] → engine2026 only", r["chain"] == ["engine2026"], r["chain"])
    check("status marks generic as disabled in contest.toml", "contest.toml" in (r["status"].get("generic.py") or ""))
    (tmp / "live" / "live_x.py").write_text(LIVE)
    r = run(tmp, '[bridge]\ndisable_adapters = ["generic", "live_x", "engine2026"]\n')
    check("live_* adapters are never disabled by contest.toml", r["chain"] == ["live_x"], r["chain"])
    r = run(tmp, base, env_filter="!generic")
    check("CCC_BRIDGE_ADAPTERS='!generic' excludes generic", r["chain"] == ["live_x", "engine2026"], r["chain"])
    r = run(tmp, base, env_filter="!live_x,!engine2026")
    check("'!' exclusions combine (and may exclude a live adapter explicitly)", r["chain"] == ["generic"], r["chain"])
    r = run(tmp, base, env_filter="generic,engine2026,!engine2026")
    check("allow-list + exclusion", r["chain"] == ["generic"], r["chain"])
    r = run(tmp, base, rewrite='[bridge]\ndisable_adapters = ["generic"]\n')
    check("contest.toml change is picked up without a restart", r["chain"] == ["live_x", "engine2026", "generic"]
          and r["after_rewrite"] == ["live_x", "engine2026"], f"{r['chain']} → {r['after_rewrite']}")
    print("ALL PASS" if ok_all else "SOME FAILED")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
