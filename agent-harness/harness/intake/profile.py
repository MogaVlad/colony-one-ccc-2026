"""Fast per-file profiles of level data: what a worker needs before writing a parser.

profile_file(path) -> dict; render_md(profile) -> markdown. Big files are sampled (head + random
line-aligned chunks + tail) so a 60 MB CSV profiles in a few seconds.
"""
from __future__ import annotations

import csv
import json
import random
import re
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd

FULL_READ_BYTES = 80_000_000      # read whole file with pandas up to this size
SAMPLE_BYTES = 24_000_000         # otherwise this much, spread over the file
IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
MISSING = {"", "nan", "na", "n/a", "none", "null", "missing", "?", "-", "--", "unknown", "nil", "#n/a", "undefined"}
_NUMWORDS = set("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
                "sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred "
                "thousand minus negative and".split())
_NUM_RE = re.compile(r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")
_COMMA_DEC = re.compile(r"^[-+]?\d+,\d+$")
_UNIT_RE = re.compile(r"^[-+]?\d+(?:[.,]\d+)?\s*[^\d\s.,+-][^\d]*$")
# Mojibake: UTF-8 bytes decoded as Latin-1 / cp1252 ("Â°" for "°", "Ã©" for "é", "â€™" for "’").
_MOJIBAKE = re.compile(r"[ÂÃ][\u0080-¿°±²³µ·¹º¼½¾×÷]|â€[\u0080-¿‘-„†-•…‰‹›™œšžŸ]|Ã[\u0080-ÿ]")


# ---------------------------------------------------------------- encoding helpers
def fix_mojibake(s: str) -> str:
    """Undo UTF-8-read-as-Latin-1/cp1252 runs ('Temperature [Â°C]' -> 'Temperature [°C]'). Idempotent."""
    if not _MOJIBAKE.search(s):
        return s
    for enc in ("cp1252", "latin-1"):
        try:
            fixed = s.encode(enc).decode("utf-8")
            if fixed != s:
                return fixed
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
    # mixed text: fix run by run
    def _run(m):
        frag = m.group(0)
        for enc in ("cp1252", "latin-1"):
            try:
                return frag.encode(enc).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
        return frag
    return re.sub(r"(?:[ÂÃâ][\u0080-ÿ‘-›™œšžŸ]{1,2})+", _run, s)


def detect_encoding(data: bytes) -> tuple[str, bool]:
    """(encoding, bom). Tries BOMs, then strict UTF-8 (tolerating a cut multibyte char at the end), else cp1252."""
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig", True
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16", True
    try:
        data.decode("utf-8")
        return "utf-8", False
    except UnicodeDecodeError as e:
        if e.start >= len(data) - 3:
            return "utf-8", False
    try:
        data.decode("cp1252")
        return "cp1252", False
    except UnicodeDecodeError:
        return "latin-1", False


def normalize_text_file(path: Path) -> list[str]:
    """In-place fix of encoding problems in a level input copy. Returns notes ([] if untouched).

    - not UTF-8 (cp1252/latin-1 bytes): the whole file is re-encoded as UTF-8 (lossless)
    - UTF-8 but the header line holds mojibake ("Â°C"): only the first line is repaired
    Line endings and a BOM are preserved. The untouched original stays in raw/.
    """
    p = Path(path)
    if p.stat().st_size > 2_000_000_000:
        return []
    data = p.read_bytes()
    if b"\x00" in data[:4096]:
        return []
    enc, bom = detect_encoding(data)
    notes = []
    if enc in ("cp1252", "latin-1"):
        text = data.decode(enc)
        notes.append(f"file was {enc}, not UTF-8: re-encoded to UTF-8")
    elif enc == "utf-16":
        return []
    else:
        text = data.decode("utf-8-sig" if bom else "utf-8", errors="surrogateescape")
    nl = text.find("\n")
    first = text if nl < 0 else text[:nl]
    fixed = fix_mojibake(first)
    if fixed != first:
        notes.append(f"mojibake header fixed: {first.strip()[:120]!r} -> {fixed.strip()[:120]!r}")
        text = fixed + ("" if nl < 0 else text[nl:])
    if notes:
        out = text.encode("utf-8", errors="surrogateescape")
        p.write_bytes((b"\xef\xbb\xbf" if bom and enc.startswith("utf-8") else b"") + out)
    return notes


# ---------------------------------------------------------------- reading
def _count_lines(path: Path) -> tuple[int, int, bool]:
    """(lines, crlf_count, ends_with_newline) by streaming bytes."""
    n = crlf = 0
    last = b""
    prev_cr = False
    with open(path, "rb") as f:
        while True:
            b = f.read(16 << 20)
            if not b:
                break
            n += b.count(b"\n")
            crlf += b.count(b"\r\n") + (1 if prev_cr and b.startswith(b"\n") else 0)
            prev_cr = b.endswith(b"\r")
            last = b[-1:]
    size = path.stat().st_size
    lines = n + (1 if size and last != b"\n" else 0)
    return lines, crlf, last == b"\n"


def _head_tail(path: Path, enc: str, head_n: int = 5, tail_n: int = 3, width: int = 200) -> tuple[list[str], list[str]]:
    with open(path, "rb") as f:
        hb = f.read(256 << 10)
        size = path.stat().st_size
        f.seek(max(0, size - (256 << 10)))
        tb = f.read()
    dec = (lambda b: b.decode(enc if enc != "utf-8-sig" else "utf-8", errors="replace"))
    head = dec(hb).splitlines()[:head_n]
    tail_lines = dec(tb).splitlines()
    tail = tail_lines[-tail_n:] if size > len(hb) or len(dec(hb).splitlines()) > head_n else []
    cut = (lambda s: s if len(s) <= width else s[:width] + f"… (+{len(s) - width} chars)")
    return [cut(x) for x in head], [cut(x) for x in tail]


def _sample_text(path: Path, enc: str) -> tuple[str, bool]:
    size = path.stat().st_size
    with open(path, "rb") as f:
        if size <= FULL_READ_BYTES:
            data = f.read()
            sampled = False
        else:
            chunk = 1 << 20
            n_mid = max(0, (SAMPLE_BYTES - 6 * chunk) // chunk)
            parts = [f.read(4 * chunk)]
            rng = random.Random(0)
            offs = sorted(rng.randrange(4 * chunk, size - 2 * chunk) for _ in range(n_mid))
            for o in offs:
                f.seek(o)
                b = f.read(chunk)
                i, j = b.find(b"\n"), b.rfind(b"\n")
                if 0 <= i < j:
                    parts.append(b[i + 1:j + 1])
            f.seek(size - 2 * chunk)
            b = f.read()
            parts.append(b[b.find(b"\n") + 1:])
            first = parts[0]
            parts[0] = first[:first.rfind(b"\n") + 1]
            data = b"".join(parts)
            sampled = True
    return data.decode("utf-8" if enc == "utf-8-sig" else enc, errors="replace").lstrip("﻿"), sampled


def sniff_delimiter(lines: list[str]) -> str:
    """Most consistent delimiter over sample lines; '' for single-column / free text."""
    lines = [ln for ln in lines if ln.strip()][:300]
    if not lines:
        return ""
    best, best_score = "", 0.0
    for d in [",", "\t", ";", "|", " "]:
        counts = [ln.count(d) if d != " " else len(ln.split()) - 1 for ln in lines]
        body = counts[1:] or counts
        mode, freq = Counter(body).most_common(1)[0]
        if mode == 0:
            continue
        score = freq / len(body) - (0.15 if d == " " else 0)
        if score > best_score + 1e-9:
            best, best_score = d, score
    return best if best_score >= 0.6 else ""


def _is_num(tok: str) -> bool:
    return bool(_NUM_RE.match(tok.strip()))


def guess_header(rows: list[list[str]]) -> bool:
    if len(rows) < 2:
        return bool(rows) and any(re.search(r"[A-Za-z]", t) for t in rows[0]) and not any(_is_num(t) for t in rows[0])
    first, rest = rows[0], rows[1:50]
    if any(_is_num(t) for t in first):
        return False
    for i, t in enumerate(first):
        col = [r[i] for r in rest if i < len(r)]
        if col and sum(_is_num(c) for c in col) >= 0.6 * len(col):
            return True
    # all-text table: header if first-row tokens never reappear in the column
    return all(t and all(t != (r[i] if i < len(r) else None) for r in rest) for i, t in enumerate(first)) and len(first) > 1


# ---------------------------------------------------------------- columns
def _odd_kind(tok: str) -> str:
    t = tok.strip().lower()
    if t in MISSING:
        return "missing"
    words = re.split(r"[\s\-]+", t)
    if words and all(w in _NUMWORDS for w in words):
        return "number-word"
    if _COMMA_DEC.match(t):
        return "comma-decimal"
    if re.match(r"^\d+(?:\.\d+)?-$", t):
        return "trailing-minus (reversed text?)"
    if _UNIT_RE.match(t):
        return "unit-suffix"
    return "other"


def unit_gap(vals: np.ndarray, name: str = "") -> str | None:
    """Largest gap in sorted values relative to the range: flags unit mixes (°C/°F, m/km) and outliers."""
    v = np.sort(vals[np.isfinite(vals)])
    if len(v) < 8:
        return None
    rng = v[-1] - v[0]
    if rng <= 0:
        return None
    u = np.unique(v)
    if len(u) < 4:
        return None
    du = np.diff(u)
    i = int(du.argmax())
    gap = du[i]
    typical = float(np.median(du))
    if gap < 0.12 * rng or gap < 6 * typical:
        return None
    lo, hi = v[v <= u[i]], v[v >= u[i + 1]]
    small = min(len(lo), len(hi))
    msg = f"GAP {u[i]:.4g} → {u[i + 1]:.4g} ({gap / rng:.0%} of range; {len(lo)} rows below, {len(hi)} above)"
    if small <= 3:
        return msg + "; outlier(s)"
    inside = (lambda x: float(np.mean((x >= lo.min() - 1e-9) & (x <= lo.max() + 1e-9))))
    hints = []
    if inside((hi - 32) / 1.8) >= 0.9:
        hints.append("high side converted (x-32)/1.8 falls inside the low range → °F mixed into °C?")
    elif inside(hi - 273.15) >= 0.9:
        hints.append("high side minus 273.15 falls inside the low range → Kelvin mixed in?")
    else:
        for k in (1000, 100, 10):
            if inside(hi / k) >= 0.9 and hi.min() / k >= 0.5 * max(lo.min(), 1e-9):
                hints.append(f"high side /{k} falls inside the low range → unit scale ×{k}?")
                break
    return msg + "; two clusters → unit mix?" + (" " + "; ".join(hints) if hints else "")


def profile_column(name: str, s: pd.Series) -> dict:
    n = len(s)
    out: dict = {"name": name, "n": n}
    if pd.api.types.is_numeric_dtype(s):
        num = s.astype(float)
        raw_missing, odd = int(num.isna().sum()), {}
        is_int_text = pd.api.types.is_integer_dtype(s)
    else:
        st = s.astype(str).str.strip()
        low = st.str.lower()
        miss_mask = low.isin(MISSING)
        num = pd.to_numeric(st.where(~miss_mask), errors="coerce")
        nonmiss = int((~miss_mask).sum())
        parse_rate = float(num.notna().sum() / nonmiss) if nonmiss else 0.0
        if parse_rate < 0.5:
            return _profile_text(name, st, miss_mask, out)
        bad = st[(~miss_mask) & num.isna()]
        odd = {}
        for tok, c in bad.value_counts().head(12).items():
            odd[tok] = {"count": int(c), "kind": _odd_kind(tok)}
        for tok, c in st[miss_mask].value_counts().head(5).items():
            odd[tok] = {"count": int(c), "kind": "missing"}
        raw_missing = int(miss_mask.sum())
        is_int_text = bool(num.notna().any() and (num.dropna() % 1 == 0).all() and not st[num.notna()].str.contains(r"[.eE]").any())
    v = num.to_numpy(dtype=float)
    fin = v[np.isfinite(v)]
    out.update({
        "dtype": "int" if is_int_text else "float",
        "non_null": int(len(fin)), "nan": int(n - len(fin)), "missing_tokens": raw_missing,
        "min": float(fin.min()) if len(fin) else None, "max": float(fin.max()) if len(fin) else None,
        "mean": float(fin.mean()) if len(fin) else None, "std": float(fin.std()) if len(fin) else None,
        "nunique": int(pd.Series(fin).nunique()), "odd_tokens": odd,
    })
    if len(fin) >= 20 and out["nunique"] == len(fin) == n and is_int_text:
        out["id_like"] = True
        out["sorted"] = bool(np.all(np.diff(fin) > 0))
    if out["nunique"] <= 12 and len(fin) >= 2 * out["nunique"]:
        out["values"] = {str(k if not float(k).is_integer() else int(k)): int(c)
                         for k, c in pd.Series(fin).value_counts().head(12).items()}
    gap = unit_gap(fin, name) if not out.get("id_like") else None
    if gap:
        out["gap"] = gap
    hints = []
    if re.search(r"%", name) and len(fin) and (fin.max() > 100 or fin.min() < 0):
        hints.append("percent column outside 0..100")
    if re.search(r"°\s*C|\[C\]|celsius", name, re.I) and len(fin) and fin.max() > 60:
        hints.append(f"°C column max {fin.max():.4g} (> 60: °F values?)")
    if hints:
        out["unit_hints"] = hints
    return out


def _profile_text(name: str, st: pd.Series, miss_mask: pd.Series, out: dict) -> dict:
    nonmiss = st[~miss_mask]
    out.update({"non_null": int(len(nonmiss)), "nan": int(miss_mask.sum()), "missing_tokens": int(miss_mask.sum())})
    sample = nonmiss.head(5000)
    tokens = sample.str.split()
    lens = tokens.str.len()
    multi = float((lens > 1).mean()) if len(sample) else 0
    if multi > 0.5:
        flat = [t for ts in tokens for t in ts]
        num_share = sum(_is_num(t) for t in flat) / max(len(flat), 1)
        if num_share > 0.9:
            nums = np.array([float(t) for t in flat if _is_num(t)])
            out.update({"dtype": "list[num]", "list_len": {"min": int(lens.min()), "max": int(lens.max()), "mean": round(float(lens.mean()), 2)},
                        "token_min": float(nums.min()), "token_max": float(nums.max()),
                        "sampled_rows": int(len(sample))})
            return out
    vc = nonmiss.value_counts()
    out.update({"dtype": "str", "nunique": int(len(vc)), "top": {str(k)[:60]: int(c) for k, c in vc.head(10).items()},
                "max_len": int(nonmiss.str.len().max()) if len(nonmiss) else 0})
    if len(vc) and len(vc) == len(nonmiss):
        out["unique"] = True
    if len(nonmiss):
        try:
            dt = pd.to_datetime(nonmiss.head(2000), errors="coerce", format="mixed")
            if dt.notna().mean() > 0.9:
                out["dtype"] = "datetime"
                out["min"], out["max"] = str(dt.min()), str(dt.max())
        except (ValueError, TypeError):
            pass
    if miss_mask.any():
        out["odd_tokens"] = {tok: {"count": int(c), "kind": "missing"} for tok, c in st[miss_mask].value_counts().head(5).items()}
    return out


# ---------------------------------------------------------------- files
def _magic(head: bytes) -> str | None:
    sigs = [(b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF8", "gif"), (b"%PDF", "pdf"), (b"PK\x03\x04", "zip"),
            (b"\x93NUMPY", "npy"), (b"PAR1", "parquet"), (b"7z\xbc\xaf\x27\x1c", "7z"), (b"\x1f\x8b", "gzip"),
            (b"BM", "bmp"), (b"RIFF", "riff"), (b"II*\x00", "tiff"), (b"MM\x00*", "tiff")]
    for s, k in sigs:
        if head.startswith(s):
            return k
    return None


def profile_file(path: Path, rel: str | None = None) -> dict:
    p = Path(path)
    rel = rel or str(p)
    size = p.stat().st_size
    prof: dict = {"file": rel, "bytes": size, "warnings": []}
    with open(p, "rb") as f:
        head = f.read(1 << 20)
    kind = _magic(head)
    if kind and kind not in ("bmp",) or (kind == "bmp" and p.suffix.lower() == ".bmp"):
        prof["kind"] = kind
        if kind == "zip":
            prof.update(_zip_summary(p))
        elif kind == "npy":
            try:
                a = np.load(p, mmap_mode="r", allow_pickle=False)
                prof.update({"shape": list(a.shape), "dtype": str(a.dtype)})
            except Exception as e:  # noqa: BLE001
                prof["error"] = str(e)
        elif kind == "parquet":
            try:
                import pyarrow.parquet as pq
                md = pq.ParquetFile(p)
                prof.update({"rows": md.metadata.num_rows, "schema": str(md.schema_arrow)[:2000]})
            except Exception as e:  # noqa: BLE001
                prof["error"] = str(e)
        elif kind in ("png", "jpeg", "gif", "tiff", "bmp"):
            prof.update(_image_stats(p))
        return prof
    if b"\x00" in head[:8192] and not head.startswith((b"\xff\xfe", b"\xfe\xff")):
        prof["kind"] = "binary"
        return prof
    enc, bom = detect_encoding(head)
    lines, crlf, trailing_nl = _count_lines(p)
    prof.update({"kind": "text", "encoding": enc, "bom": bom, "lines": lines,
                 "line_ending": "CRLF" if crlf and crlf >= lines * 0.5 else ("mixed" if crlf else "LF"),
                 "trailing_newline": trailing_nl})
    if bom:
        prof["warnings"].append("UTF-8 BOM at start (use encoding='utf-8-sig')")
    if enc in ("cp1252", "latin-1"):
        prof["warnings"].append(f"not valid UTF-8; looks like {enc}")
    if prof["line_ending"] != "LF":
        prof["warnings"].append(f"line endings: {prof['line_ending']} ({crlf} CRLF)")
    prof["head"], prof["tail"] = _head_tail(p, "utf-8" if enc == "utf-8-sig" else enc)
    if p.suffix.lower() == ".json" or head.lstrip()[:1] in (b"{", b"["):
        j = _json_summary(p, size)
        if j:
            prof.update(j)
            return prof
    text, sampled = _sample_text(p, enc)
    prof["sampled"] = sampled
    raw_lines = text.splitlines()
    first = raw_lines[0] if raw_lines else ""
    fixed = fix_mojibake(first)
    if fixed != first:
        prof["warnings"].append(f"MOJIBAKE in header: {first[:120]!r} -> {fixed[:120]!r} (UTF-8 read as Latin-1 upstream)")
        raw_lines[0] = fixed
    other_moj = sum(1 for ln in raw_lines[1:2000] if _MOJIBAKE.search(ln))
    if other_moj:
        prof["warnings"].append(f"mojibake-looking sequences in {other_moj} data lines (first 2000)")
    delim = sniff_delimiter(raw_lines[:300])
    prof["delimiter"] = delim
    if not raw_lines:
        prof["empty"] = True
        return prof
    _profile_table(prof, raw_lines, delim)
    _check_reversed(prof, raw_lines)
    return prof


def _check_reversed(prof: dict, raw_lines: list[str]) -> None:
    """A header-like last line (letters, no numbers) under a numeric body: the file may be stored bottom-up,
    possibly with every line reversed character by character."""
    lines = [ln for ln in raw_lines if ln.strip()]
    if len(lines) < 3 or prof.get("header"):
        return
    last = lines[-1].strip()
    toks = [t for t in re.split(r"[,;\t|]", last) if t.strip()] if prof.get("delimiter") else last.split()
    if not toks or any(_is_num(t) for t in toks) or not all(re.search(r"[A-Za-z]", t) for t in toks):
        return
    body = [t for ln in lines[:-1][:200] for t in re.split(r"[,;\t| ]", ln) if t.strip()]
    if not body or sum(_is_num(t) or re.match(r"^\d+(?:\.\d+)?-$", t) is not None for t in body) < 0.5 * len(body):
        return
    prof["warnings"].insert(0, f"LAST line looks like a header ({last[:100]!r}); reversed it reads {last[::-1][:100]!r} "
                               "→ file stored bottom-up / reversed?")


def _zip_summary(p: Path) -> dict:
    import zipfile
    try:
        with zipfile.ZipFile(p) as z:
            infos = z.infolist()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    enc = any(i.flag_bits & 0x1 for i in infos)
    d = {"entries": [[i.filename, i.file_size] for i in infos[:40]], "encrypted": enc}
    if enc:
        names = ", ".join(f"{i.filename} ({i.file_size:,} B)" for i in infos[:10])
        d["warnings"] = [f"ENCRYPTED archive, password needed (look for it in the statement or the data): {names}. "
                         f"Unpack: 7z x -p'<password>' {p.name}"]
    return d


def _json_summary(p: Path, size: int) -> dict | None:
    if size > 200_000_000:
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return None
    def shape(o, depth=0):
        if depth > 3:
            return "…"
        if isinstance(o, dict):
            return {k: shape(v, depth + 1) for k, v in list(o.items())[:20]}
        if isinstance(o, list):
            return [f"len={len(o)}", shape(o[0], depth + 1)] if o else []
        return type(o).__name__
    return {"kind": "json", "json_shape": shape(obj)}


def _split(lines: list[str], delim: str) -> list[list[str]]:
    if delim in (",", ";", "|", "\t"):
        return list(csv.reader(lines, delimiter=delim))
    if delim == " ":
        return [ln.split() for ln in lines]
    return [[ln] for ln in lines]


def _profile_table(prof: dict, raw_lines: list[str], delim: str) -> None:
    import io as _io
    if delim == " ":
        toks = [t for ln in raw_lines[1:300] for t in ln.split()]
        if toks and sum(_is_num(t) for t in toks) < 0.3 * len(toks):
            delim = ""  # a list of multi-word names, not a space-separated table
            prof["delimiter"] = ""
    rng = random.Random(1)
    idx = list(range(min(len(raw_lines), 3000)))
    if len(raw_lines) > 3000:
        idx += sorted(rng.sample(range(3000, len(raw_lines)), min(7000, len(raw_lines) - 3000)))
    sample_rows = [r for r in _split([raw_lines[i] for i in idx], delim) if r and any(t.strip() for t in r)]
    if not sample_rows:
        prof["empty"] = True
        return
    widths = Counter(len(r) for r in sample_rows)
    mode_w, mode_c = widths.most_common(1)[0]
    prof["fields_per_line"] = {str(k): v for k, v in sorted(widths.items())[:12]}
    n_rows = sum(1 for ln in raw_lines if ln.strip())
    if n_rows <= 2:
        toks = [t for r in _split(raw_lines, delim) for t in r]
        nums = [float(t) for t in toks if _is_num(t)]
        prof["tiny"] = True
        prof["tokens"] = {"count": len(toks), "numeric_share": round(len(nums) / max(len(toks), 1), 3),
                          "min": min(nums) if nums else None, "max": max(nums) if nums else None,
                          "ints": all(float(x).is_integer() for x in nums) if nums else None}
        return
    if mode_c < 0.9 * len(sample_rows) and len(widths) > 1:
        prof["ragged"] = True
        prof["warnings"].append(f"ragged: field counts vary {dict(widths.most_common(5))} (sample)")
        toks = [t for r in sample_rows for t in r]
        nums = np.array([float(t) for t in toks if _is_num(t)])
        prof["tokens"] = {"count_sampled": len(toks), "numeric_share": round(len(nums) / max(len(toks), 1), 3),
                          "min": float(nums.min()) if len(nums) else None, "max": float(nums.max()) if len(nums) else None}
        first = sample_rows[0]
        if len(first) <= 3 and all(_is_num(t) for t in first):
            prof["first_line_numbers"] = first
        return
    header = guess_header(sample_rows)
    prof["header"] = header
    names = [c.strip() for c in sample_rows[0]] if header else [f"col{i}" for i in range(mode_w)]
    names = (names + [f"col{i}" for i in range(len(names), mode_w)])[:mode_w]
    seen, uniq = Counter(), []
    for nm in names:
        seen[nm] += 1
        uniq.append(nm if seen[nm] == 1 else f"{nm}.{seen[nm] - 1}")
    body_lines = raw_lines[1:] if header else raw_lines
    df = None
    if delim in (",", ";", "|", "\t"):
        try:
            df = pd.read_csv(_io.StringIO("\n".join(body_lines)), sep=delim, header=None, names=uniq, dtype=str,
                             keep_default_na=False, na_filter=False, engine="c", on_bad_lines="skip",
                             skip_blank_lines=True, index_col=False)
        except Exception:  # noqa: BLE001 - fall back to the slow path
            df = None
    if df is None:
        body = [r for r in _split(body_lines, delim) if len(r) == mode_w]
        df = pd.DataFrame(body, columns=uniq, dtype=str)
    prof["rows"] = len(df)
    prof["columns"] = [profile_column(c, _as_numeric_if_clean(df[c])) for c in df.columns]
    for c in prof["columns"]:
        tag = c["name"]
        if c.get("gap"):
            prof["warnings"].append(f"{tag}: {c['gap']}")
        for h in c.get("unit_hints", []):
            prof["warnings"].append(f"{tag}: {h}")
        odd = {k: v for k, v in (c.get("odd_tokens") or {}).items() if v["kind"] != "missing"}
        if odd:
            show = ", ".join(f"{k!r}×{v['count']} ({v['kind']})" for k, v in list(odd.items())[:8])
            prof["warnings"].append(f"{tag}: odd tokens in numeric column: {show}")
        if c.get("missing_tokens"):
            toks = ", ".join(f"{k!r}×{v['count']}" for k, v in (c.get("odd_tokens") or {}).items() if v["kind"] == "missing")
            prof["warnings"].append(f"{tag}: {c['missing_tokens']} missing values ({toks or 'empty'})")


def _as_numeric_if_clean(s: pd.Series) -> pd.Series:
    """Fast path: a column that is entirely numeric text becomes numeric without the per-token analysis."""
    try:
        return pd.to_numeric(s.str.strip(), errors="raise")
    except (ValueError, TypeError):
        return s


def _image_stats(p: Path, exact: bool = True) -> dict:
    from PIL import Image
    try:
        with Image.open(p) as im:
            d = {"size": list(im.size), "mode": im.mode}
            if exact:
                a = np.asarray(im.convert("RGB"))
                flat = a.reshape(-1, 3)
                vals, cnt = np.unique(flat, axis=0, return_counts=True)
                order = np.argsort(-cnt)[:5]
                d["unique_colors"] = int(len(vals))
                d["top_colors"] = [[f"#{int(vals[i][0]):02x}{int(vals[i][1]):02x}{int(vals[i][2]):02x}", round(float(cnt[i] / len(flat)), 4)] for i in order]
            return d
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def profile_image_dir(d: Path, rel: str, max_headers: int = 400) -> dict:
    from PIL import Image
    files = sorted(f for f in Path(d).rglob("*") if f.suffix.lower() in IMG_EXT and f.is_file())
    sizes, modes = Counter(), Counter()
    for f in files[:max_headers]:
        try:
            with Image.open(f) as im:
                sizes[f"{im.size[0]}x{im.size[1]}"] += 1
                modes[im.mode] += 1
        except Exception:  # noqa: BLE001
            modes["unreadable"] += 1
    rng = random.Random(0)
    samples = rng.sample(files, min(3, len(files))) if files else []
    return {"file": rel, "kind": "image-set", "count": len(files),
            "extensions": dict(Counter(f.suffix.lower() for f in files)),
            "sizes": dict(sizes.most_common(8)), "modes": dict(modes),
            "headers_read": min(len(files), max_headers),
            "samples": {str(s.relative_to(d)): _image_stats(s) for s in samples}, "warnings": []}


# ---------------------------------------------------------------- markdown
def _fmt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


def render_md(prof: dict) -> str:
    L = [f"## {prof['file']}", ""]
    k = prof.get("kind")
    if k == "image-set":
        L.append(f"image set · {prof['count']} images · ext {prof['extensions']} · sizes {prof['sizes']} · modes {prof['modes']}")
        for name, st in prof["samples"].items():
            L.append(f"- sample `{name}`: {st}")
        return "\n".join(L) + "\n"
    if k != "text":
        extra = {key: prof[key] for key in ("shape", "dtype", "rows", "size", "mode", "unique_colors", "top_colors", "json_shape",
                                            "entries", "encrypted", "error") if key in prof}
        L.append(f"{k} · {prof['bytes']:,} B · {extra}")
        L += [f"- ⚠ {w}" for w in prof.get("warnings", [])]
        return "\n".join(L) + "\n"
    if prof.get("json_shape") is not None:
        L.append(f"json · {prof['bytes']:,} B · {prof['lines']:,} lines")
        L.append("```")
        L.append(json.dumps(prof["json_shape"], ensure_ascii=False)[:1500])
        L.append("```")
    else:
        meta = [f"{prof['lines']:,} lines", f"{prof['bytes']:,} B", prof["encoding"] + (" +BOM" if prof["bom"] else ""),
                prof["line_ending"], "delimiter " + (repr(prof.get("delimiter")) if prof.get("delimiter") else "none"),
                "header: " + ("yes" if prof.get("header") else "no" if "header" in prof else "n/a"),
                "trailing newline" if prof["trailing_newline"] else "NO trailing newline"]
        if prof.get("rows") is not None:
            meta.append(f"{prof['rows']:,} rows × {len(prof.get('columns', []))} cols")
        if prof.get("sampled"):
            meta.append("**SAMPLED** (stats approximate)")
        L.append(" · ".join(meta))
    if prof["warnings"]:
        L.append("")
        L += [f"- ⚠ {w}" for w in prof["warnings"]]
    cols = prof.get("columns")
    if cols:
        L += ["", "| column | dtype | non-null | NaN | min | max | mean | nunique | notes |", "|---|---|---|---|---|---|---|---|---|"]
        for c in cols:
            notes = []
            if c.get("id_like"):
                notes.append("id-like" + (", sorted" if c.get("sorted") else ""))
            if c.get("values"):
                notes.append("values " + ", ".join(f"{a}:{b}" for a, b in c["values"].items()))
            if c.get("top"):
                notes.append("top " + ", ".join(f"{a!r}:{b}" for a, b in list(c["top"].items())[:5]))
            if c.get("list_len"):
                notes.append(f"list len {c['list_len']['min']}..{c['list_len']['max']} (mean {c['list_len']['mean']})")
            if c.get("gap"):
                notes.append("⚠ " + c["gap"])
            odd = c.get("odd_tokens") or {}
            if odd:
                notes.append("odd: " + ", ".join(f"{a!r}×{b['count']}" for a, b in list(odd.items())[:6]))
            mn = c.get("min", c.get("token_min"))
            mx = c.get("max", c.get("token_max"))
            L.append(f"| {c['name']} | {c.get('dtype', '')} | {c.get('non_null', '')} | {c.get('nan', '')} | {_fmt(mn)} | {_fmt(mx)} | "
                     f"{_fmt(c.get('mean'))} | {_fmt(c.get('nunique'))} | {'; '.join(notes).replace('|', '¦')} |")
    if prof.get("tokens"):
        L.append(f"\ntokens: {prof['tokens']} · fields per line: {prof.get('fields_per_line')}")
    if prof.get("first_line_numbers"):
        L.append(f"first line is numbers only: {prof['first_line_numbers']} (a count / dimensions header?)")
    L += ["", "head:", "```"] + prof.get("head", []) + ["```"]
    if prof.get("tail"):
        L += ["tail:", "```"] + prof["tail"] + ["```"]
    return "\n".join(L) + "\n"
