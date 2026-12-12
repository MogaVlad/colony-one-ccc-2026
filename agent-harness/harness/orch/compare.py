"""Output normalization, comparison and signatures."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path


def read_text(path: Path | str) -> str:
    try:
        return Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""


def norm_lines(text: str) -> list[str]:
    """Strip BOM, CRLF/CR -> LF, right-strip every line, drop trailing empty lines."""
    if text.startswith("﻿"):
        text = text[1:]
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def num(tok: str) -> float | None:
    try:
        v = float(tok)
    except ValueError:
        return None
    return v if not math.isnan(v) else None


def tokens_equal(a: str, b: str, tol: float | None) -> bool:
    if a == b:
        return True
    if tol is None:
        return False
    ta, tb = a.split(), b.split()
    if len(ta) != len(tb):
        return False
    for x, y in zip(ta, tb):
        if x == y:
            continue
        fx, fy = num(x), num(y)
        if fx is None or fy is None or abs(fx - fy) > tol * max(1.0, abs(fy)):
            return False
    return True


def compare(got: str, want: str, float_tol: float | None = None, unordered: bool = False) -> tuple[bool, int | None]:
    """(equal, index of the first differing line or None)."""
    a, b = norm_lines(got), norm_lines(want)
    if unordered:
        a, b = sorted(a), sorted(b)
    for i, (x, y) in enumerate(zip(a, b)):
        if not tokens_equal(x, y, float_tol):
            return False, i
    if len(a) != len(b):
        return False, min(len(a), len(b))
    return True, None


def same_format(got: str, want: str) -> tuple[bool, str]:
    """Shape check for scored outputs: same line count, same token count and token kinds per line."""
    a, b = norm_lines(got), norm_lines(want)
    if len(a) != len(b):
        return False, f"{len(a)} lines, example has {len(b)}"
    for i, (x, y) in enumerate(zip(a, b)):
        tx, ty = x.split(), y.split()
        if len(tx) != len(ty):
            return False, f"line {i + 1}: {len(tx)} tokens, example has {len(ty)}"
        for u, v in zip(tx, ty):
            if (num(u) is None) != (num(v) is None):
                return False, f"line {i + 1}: token {u[:20]!r} vs example {v[:20]!r} (number vs text)"
    return True, "format ok"


def signature(texts: list[str], unordered: bool = False) -> str:
    h = hashlib.sha1()
    for t in texts:
        lines = norm_lines(t)
        if unordered:
            lines = sorted(lines)
        h.update("\n".join(lines).encode())
        h.update(b"\x00\x01")
    return h.hexdigest()[:10]


def context(lines: list[str], i: int, k: int = 3, width: int = 160) -> list[str]:
    lo, hi = max(0, i - k), min(len(lines), i + k + 1)
    return [f"{'>' if j == i else ' '}{j + 1:6d}| {lines[j][:width]}" for j in range(lo, hi)]
