"""Prompt lint: every `./ccc <cmd> [sub] … --flag` that CLAUDE.md and prompts/** tell an agent to run
exists (`./ccc <cmd> [sub] --help` succeeds) and every flag it uses appears in that help. Stale commands in a card cost
an agent a failed call and a guess at the worst moment.

    .venv/bin/python -m harness.orch.tests.test_prompt_cmds      (also a step of ./ccc selftest --offline)
"""
from __future__ import annotations

import functools
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FILES = [ROOT / "CLAUDE.md"] + sorted((ROOT / "prompts").rglob("*.md"))
SUBS = {"web", "bridge", "browser", "contest", "mock"}  # commands whose next word is a subcommand
CMD_RE = re.compile(r"\./ccc ([a-z][a-z-]*)((?: [^`|;&]*)?)")


@functools.lru_cache(None)
def helptext(*path: str) -> tuple[int, str]:
    r = subprocess.run([str(ROOT / "ccc"), *path, "--help"], capture_output=True, text=True, cwd=ROOT, timeout=60)
    return r.returncode, r.stdout + r.stderr


def main() -> int:
    bad = []
    for f in FILES:
        for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            for chunk in re.split(r" {2,}", line):  # two commands on one line (CLAUDE.md's command table)
                for m in CMD_RE.finditer(chunk):
                    cmd, rest = m.group(1), m.group(2)
                    words = rest.split()
                    path = [cmd] + ([words[0]] if cmd in SUBS and words and re.fullmatch(r"[a-z][a-z-]*", words[0]) else [])
                    rc, h = helptext(*path)
                    where = f"{f.relative_to(ROOT)}:{i}"
                    if rc != 0 or "invalid choice" in h:
                        bad.append(f"{where}: unknown command ./ccc {' '.join(path)}")
                        continue
                    for fl in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", rest):
                        if fl not in h:
                            bad.append(f"{where}: ./ccc {' '.join(path)}: flag {fl} not in its --help")
    for b in bad:
        print("FAIL  " + b)
    print(f"prompt cmds: {'all PASS' if not bad else f'{len(bad)} FAIL'} ({len(FILES)} files, {helptext.cache_info().currsize} commands)")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
