"""Standalone entry: `.venv/bin/python -m harness.intake intake N [...]` (also `profile`, `scan`).

Same commands as `./ccc intake|profile|scan`, but without importing the other subsystems, so a broken
bridge/orch module can never stop the intake. The bridge can fall back to this entry point."""
import argparse
import sys

from ..config import ensure_dirs
from .cli import register


def main(argv=None) -> int:
    ensure_dirs()
    p = argparse.ArgumentParser(prog="python -m harness.intake", description="CCC intake (standalone)")
    sub = p.add_subparsers(dest="cmd", required=True)
    register(sub)
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0].isdigit():  # `python -m harness.intake 3 --force` == `intake 3 --force`
        args = ["intake", *args]
    a = p.parse_args(args)
    return int(a.func(a) or 0)


if __name__ == "__main__":
    sys.exit(main())
