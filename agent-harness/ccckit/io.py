"""Robust loading + submission writing for CCC-style level files (.in/.csv)."""
import csv
import io
import re
from pathlib import Path

import numpy as np
import pandas as pd

from .paths import current_level, level_dir, level_file, levels_dir, repo_root  # noqa: F401  (ccckit/paths.py)

MISSING = {"missing", "nan", "na", "n/a", "none", "null", "?", "", "-"}
_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_WORDS.update({w: 10 * (i + 2) for i, w in enumerate(
    "twenty thirty forty fifty sixty seventy eighty ninety".split())})


def words_to_number(s):
    """'seventeen' -> 17, 'forty-two' -> 42, 'minus five' -> -5; None if not a number word."""
    toks = re.split(r"[\s\-]+", str(s).strip().lower())
    sign, total, seen = 1, 0, False
    for t in toks:
        if t in ("minus", "negative"):
            sign = -1
        elif t == "hundred" and seen:
            total *= 100
        elif t in _WORDS:
            total += _WORDS[t]
            seen = True
        elif t != "and":
            return None
    return sign * total if seen else None


def to_num(series):
    """Coerce a column to float: handles comma decimals, units, number words, MISSING tokens."""
    def conv(v):
        if v is None or (isinstance(v, float) and np.isnan(v)):
            return np.nan
        s = str(v).strip()
        if s.lower() in MISSING:
            return np.nan
        try:
            return float(s)
        except ValueError:
            pass
        w = words_to_number(s)
        if w is not None:
            return float(w)
        m = re.match(r"^\s*([-+]?\d+(?:[.,]\d+)?)", s)  # "24.5C", "3,2"
        return float(m.group(1).replace(",", ".")) if m else np.nan
    return series.map(conv).astype(float)


def sniff(path, n=4096):
    head = Path(path).read_text(errors="replace")[:n]
    try:
        dialect = csv.Sniffer().sniff(head, delimiters=",;\t |")
        sep = dialect.delimiter
    except csv.Error:
        sep = ","
    first = head.splitlines()[0] if head else ""
    has_header = bool(re.search(r"[A-Za-z]", first)) and not first.replace(sep, "").replace(".", "").replace("-", "").strip().isdigit()
    return sep, has_header


# values that START with a number but are not one: ISO dates, d/m/y and d.m.y dates, clock times, zero-padded ids /
# codes ("007", "0040…"). to_num would turn them into 2024.0 / 12.0 / 7, silently.
_KEEP_STR = re.compile(r"^(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}|\d{1,2}:\d{2}|0\d+)(?:[^\d]|$)")


def load(path, numeric="auto", keep=()):
    """Load a level file as a DataFrame. Keeps raw strings; adds numeric coercion where >80% parse. Columns whose
    values look like dates, times or zero-padded ids stay strings (parse dates with pd.to_datetime yourself), as do
    the names in `keep`."""
    sep, has_header = sniff(path)
    df = pd.read_csv(path, sep=sep, header=0 if has_header else None, dtype=str,
                     skipinitialspace=True, keep_default_na=False, engine="python")
    df.columns = [str(c).strip() for c in df.columns]
    if numeric == "auto":
        for c in df.columns:
            if c in keep:
                continue
            raw = df[c][~df[c].str.strip().str.lower().isin(MISSING)]
            if len(raw) and raw.str.strip().str.match(_KEEP_STR).mean() > 0.5:
                continue
            num = to_num(df[c])
            if num.notna().mean() > 0.8 or (df[c].str.lower().isin(MISSING).any() and num.notna().mean() > 0.5):
                # int64 only for ID-like columns (all whole, unique); everything else float so fixes can be assigned
                df[c] = num.astype("int64") if num.notna().all() and (num % 1 == 0).all() and num.is_unique else num
    return df


def write_lines(path, rows, sep=" "):
    """rows: iterable of scalars or sequences -> one line each, no trailing whitespace."""
    with open(path, "w", newline="\n") as f:
        for r in rows:
            f.write((sep.join(map(fmt, r)) if isinstance(r, (list, tuple, np.ndarray)) else fmt(r)) + "\n")


def fmt(v, nd=None):
    if isinstance(v, (float, np.floating)):
        if nd is not None:
            return f"{v:.{nd}f}"
        return str(int(v)) if float(v).is_integer() else repr(float(v))
    return str(v)


def compare_format(candidate, sample):
    """Cheap structural diff against the sample .out: header, separators, columns per line."""
    a = Path(candidate).read_text().splitlines()
    b = Path(sample).read_text().splitlines()
    issues = []
    if not a:
        return ["candidate is empty"]
    if b and (b[0] == a[0]) is False and re.search(r"[A-Za-z]", b[0]) and not re.search(r"[A-Za-z]", a[0]):
        issues.append(f"sample has header {b[0]!r}, candidate does not")
    for name, lines in (("cand", a), ("sample", b)):
        if lines and lines[-1].strip() == "":
            issues.append(f"{name} ends with blank line")
    sep_b = "," if "," in (b[1] if len(b) > 1 else b[0] if b else "") else " "
    sep_a = "," if "," in (a[1] if len(a) > 1 else a[0]) else " "
    if b and sep_a != sep_b:
        issues.append(f"separator differs: cand {sep_a!r} vs sample {sep_b!r}")
    return issues or ["format looks consistent with sample"]
