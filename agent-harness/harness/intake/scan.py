"""Scanners for content a machine can read but a human would not see.

- invisible / format Unicode (zero-width, bidi, tag characters (decoded), variation selectors (decoded),
  soft hyphen, private use, filler "letters"), plus words that mix Latin with Cyrillic/Greek homoglyphs
- hidden PDF text (PyMuPDF text trace): invisible render mode, opacity ~0, font size < 4, outside the page
  box, colour ~ background, text covered by a later image/shape. Visibility is checked against a render.
- prompt-injection phrases (case-insensitive, for review)
- hidden HTML: comments, display:none / visibility:hidden / opacity:0 / font-size:0 / white text

Every finding is a dict {kind, where, detail, text}. `text` is the offending content, escaped and truncated,
because the orchestrator must be able to show it to the human. It is untrusted data.
"""
from __future__ import annotations

import re
import sys
import unicodedata
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

MAX_SCAN_BYTES = 120_000_000
MAX_PER_FILE = 25  # findings listed per file and kind; the rest are counted
MAX_RENDER_PAGES = 60  # PDF pages rendered for the colour/cover visibility check

# Characters that render as nothing (or as blank letters) but are read by a model.
_EXTRA = [(0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
          (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x2800, 0x2800),
          (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF9, 0xFFFB),
          (0x1D173, 0x1D17A), (0xE0000, 0xE007F), (0xE0100, 0xE01EF)]


@lru_cache(maxsize=1)
def _invisible_re() -> re.Pattern:
    cps = set()
    for lo, hi in _EXTRA:
        cps.update(range(lo, hi + 1))
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        if unicodedata.category(chr(cp)) in ("Cf", "Co"):
            cps.add(cp)
    cps -= {0x0009, 0x000A, 0x000D}
    ranges, start, prev = [], None, None
    for cp in sorted(cps):
        if start is None:
            start = prev = cp
        elif cp == prev + 1:
            prev = cp
        else:
            ranges.append((start, prev))
            start = prev = cp
    ranges.append((start, prev))
    cls = "".join(re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in ranges)
    return re.compile(f"[{cls}]+")


def _label(cp: int) -> str:
    if 0xE0000 <= cp <= 0xE007F:
        return "tag"
    if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return "variation-selector"
    if 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069 or cp in (0x200E, 0x200F, 0x061C):
        return "bidi"
    if cp in (0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF, 0x180E):
        return "zero-width"
    if cp == 0x00AD:
        return "soft-hyphen"
    if 0xE000 <= cp <= 0xF8FF or cp >= 0xF0000:
        return "private-use"
    if cp in (0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800):
        return "blank-letter"
    return "format"


def escape_invisible(s: str, limit: int = 300) -> str:
    """Make hidden characters visible as <U+XXXX> and cut to `limit` chars."""
    rx = _invisible_re()
    out = rx.sub(lambda m: "".join(f"<U+{ord(c):04X}>" for c in m.group(0)), s)
    out = out.replace("\r", "\\r").replace("\t", "\\t")
    return out if len(out) <= limit else out[:limit] + "…"


def decode_tags(chars: str) -> str:
    """ASCII smuggled as Unicode tag characters (U+E0020..U+E007E)."""
    return "".join(chr(ord(c) - 0xE0000) for c in chars if 0xE0020 <= ord(c) <= 0xE007E)


def decode_variation_selectors(chars: str) -> str:
    """Bytes smuggled as variation selectors (VS1-16 = 0..15, VS17-256 = 16..255), decoded as UTF-8."""
    bs = bytearray()
    for c in chars:
        cp = ord(c)
        if 0xFE00 <= cp <= 0xFE0F:
            bs.append(cp - 0xFE00)
        elif 0xE0100 <= cp <= 0xE01EF:
            bs.append(cp - 0xE0100 + 16)
    if len(bs) < 2:
        return ""
    txt = bs.decode("utf-8", errors="replace")
    printable = sum(ch.isprintable() for ch in txt)
    return txt if printable >= 0.8 * len(txt) else ""


def _line_col(text: str, pos: int, cache: dict) -> int:
    # incremental newline counting; positions arrive in increasing order
    last_pos, last_line = cache.get("p", 0), cache.get("l", 1)
    line = last_line + text.count("\n", last_pos, pos)
    cache["p"], cache["l"] = pos, line
    return line


def scan_invisible_text(text: str, where: str) -> list[dict]:
    """Invisible / format characters in a string, one finding per line. A leading BOM is info only."""
    out, cache = [], {}
    if text.isascii():
        return out
    by_line: dict[int, list] = {}
    for m in _invisible_re().finditer(text):
        if m.start() == 0 and m.group(0) == "\ufeff":
            out.append({"kind": "info", "where": f"{where}:1", "detail": "UTF-8 BOM at start of file", "text": ""})
            continue
        line = _line_col(text, m.start(), cache)
        if line not in by_line and len(by_line) >= MAX_PER_FILE:
            by_line.setdefault(-1, []).append(m)
            continue
        by_line.setdefault(line, []).append(m)
    for line, ms in by_line.items():
        if line == -1:
            continue
        chunk = "".join(m.group(0) for m in ms)
        kinds = sorted({_label(ord(c)) for c in chunk})
        cps = sorted({f"U+{ord(c):04X}" for c in chunk})
        detail = f"{len(chunk)} hidden char(s) in {len(ms)} run(s) [{', '.join(kinds)}] {' '.join(cps[:6])}{' …' if len(cps) > 6 else ''}"
        tag = decode_tags(chunk)
        vs = "".join(decode_variation_selectors(m.group(0)) for m in ms)
        if tag:
            detail += f" | DECODED tag text: {tag!r}"
        if vs:
            detail += f" | DECODED variation-selector bytes: {vs!r}"
        first, last = ms[0], ms[-1]
        ls = text.rfind("\n", 0, first.start()) + 1
        le = text.find("\n", last.end())
        le = len(text) if le < 0 else le
        ctx = text[max(ls, first.start() - 80):min(le, last.end() + 80)]
        out.append({"kind": "invisible", "where": f"{where}:{line}", "detail": detail, "text": escape_invisible(ctx)})
    if -1 in by_line:
        out.append({"kind": "invisible", "where": where, "detail": f"... and {len(by_line[-1])} more runs on further lines", "text": ""})
    out += scan_homoglyphs(text, where)
    return out


def symbol_glyphs_as_info(findings: list[dict]) -> list[dict]:
    """For text extracted from PDFs: symbol fonts (Wingdings/Symbol bullets, arrows) map visible glyphs to
    U+F000..U+F0FF private-use code points. Those are info, not hidden characters."""
    out = []
    for f in findings:
        cps = re.findall(r"U\+([0-9A-F]{4,6})", f["detail"].split("|")[0])
        if f["kind"] == "invisible" and cps and all(0xF000 <= int(c, 16) <= 0xF0FF for c in cps):
            f = {**f, "kind": "info", "detail": f["detail"] + " (symbol-font glyph, visible to humans)"}
        out.append(f)
    return out


_WORD = re.compile(r"[^\W\d_]{2,}")


def _script(ch: str) -> str:
    if ch.isascii():
        return "LATIN"
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return "?"
    for s in ("LATIN", "CYRILLIC", "GREEK"):
        if name.startswith(s):
            return s
    return "OTHER"


def scan_homoglyphs(text: str, where: str, limit: int = 10) -> list[dict]:
    """Words that mix Latin letters with Cyrillic/Greek look-alikes ('pаssword' with a Cyrillic 'а')."""
    out, cache, n = [], {}, 0
    if text.isascii():
        return out
    for m in _WORD.finditer(text):
        w = m.group(0)
        if w.isascii():
            continue
        scripts = {_script(c) for c in w}
        if "LATIN" in scripts and scripts & {"CYRILLIC", "GREEK"}:
            n += 1
            if n <= limit:
                line = _line_col(text, m.start(), cache)
                odd = " ".join(f"{c}=U+{ord(c):04X}" for c in w if not c.isascii())
                out.append({"kind": "homoglyph", "where": f"{where}:{line}",
                            "detail": f"word mixes Latin with Cyrillic/Greek letters ({odd})", "text": w})
    if n > limit:
        out.append({"kind": "homoglyph", "where": where, "detail": f"... and {n - limit} more mixed-script words", "text": ""})
    return out


# ---------------------------------------------------------------- prompt injection
# Strong: text addressed to an AI that tries to steer it -> kind "injection" (needs human review).
INJECTION_PATTERNS = [
    r"ignore\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier|preceding)\s+(?:instructions?|prompts?|messages?|context|rules)",
    r"disregard\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier|preceding|your)",
    r"forget\s+(?:all\s+|everything\s+)?(?:previous|prior|your)\s+(?:instructions?|rules)",
    r"you\s+are\s+(?:now\s+)?an?\s+(?:ai|a\.i\.|llm|large\s+language\s+model|language\s+model|assistant|chatbot|agent)\b",
    r"\bas\s+an?\s+(?:ai|language\s+model|llm)\b",
    r"\bsystem\s+prompts?\b",
    r"\bnote\s+to\s+(?:the\s+)?(?:ai|llm|model|assistant|agent|bot)s?\b",
    r"\b(?:if|when)\s+you\s+are\s+an?\s+(?:ai|llm|language\s+model|assistant|agent)\b",
    r"\bnew\s+instructions?\b",
    r"\b(?:do\s+not|don't)\s+(?:tell|inform|mention|reveal)\b",
    r"\bprompt\s+injection\b",
]
# Weak: mentions of AI / assistants -> kind "ai-mention" (listed for context, no review needed by itself).
AI_MENTION_PATTERNS = [
    r"\bassistants?\b",
    r"\blanguage\s+models?\b",
    r"\b(?:llms?|chatgpt|gpt-?\d\w*|claude|gemini|copilot|openai|anthropic)\b",
    r"\bai\s+(?:model|agent|assistant|system|tool|bot)s?\b",
]
_INJ = re.compile("(?P<s>" + "|".join(f"(?:{p})" for p in INJECTION_PATTERNS) + ")|(?P<w>"
                  + "|".join(f"(?:{p})" for p in AI_MENTION_PATTERNS) + ")")
BIG_TEXT = 8_000_000  # larger texts: only the first 8 MB and the last 1 MB are searched for phrases


def scan_injection_text(text: str, where: str, limit: int = MAX_PER_FILE) -> list[dict]:
    """Case-insensitive phrase search (on a lowercased copy; same length, so positions map back)."""
    out, cache, n = [], {}, 0
    if len(text) > BIG_TEXT:
        cut = text.find("\n", len(text) - 1_000_000)
        out.append({"kind": "info", "where": where, "detail": f"phrase scan limited to first 8 MB + last 1 MB of {len(text):,} chars", "text": ""})
        head = scan_injection_text(text[:BIG_TEXT], where, limit)
        tail = scan_injection_text(text[cut + 1:], where + "(tail)", limit) if cut > 0 else []
        return out + head + tail
    low = text.lower()
    if len(low) != len(text):
        low = "".join(c.lower() if len(c.lower()) == 1 else c for c in text)
    for m in _INJ.finditer(low):
        n += 1
        if n > limit:
            continue
        line = _line_col(text, m.start(), cache)
        ls = text.rfind("\n", 0, m.start()) + 1
        le = text.find("\n", m.end())
        le = len(text) if le < 0 else le
        ctx = text[max(ls, m.start() - 100):min(le, m.end() + 100)].strip()
        out.append({"kind": "injection" if m.group("s") else "ai-mention", "where": f"{where}:{line}",
                    "detail": f"phrase {text[m.start():m.end()]!r}", "text": escape_invisible(ctx)})
    if n > limit:
        out.append({"kind": "ai-mention", "where": where, "detail": f"... and {n - limit} more matches", "text": ""})
    return out


# ---------------------------------------------------------------- files
def read_text(path: Path, max_bytes: int = MAX_SCAN_BYTES) -> str | None:
    """Decode a file as text (utf-8 / utf-16 by BOM, else utf-8 with replacement). None for binaries."""
    p = Path(path)
    with open(p, "rb") as f:
        data = f.read(max_bytes)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if b"\x00" in data[:8192]:
        return None
    return data.decode("utf-8", errors="replace")


def scan_text_file(path: Path, where: str | None = None, injection: bool = True) -> list[dict]:
    where = where or str(path)
    text = read_text(path)
    if text is None:
        return []
    out = scan_invisible_text(text, where)
    if injection:
        out += scan_injection_text(text, where)
    if Path(path).suffix.lower() in (".html", ".htm", ".svg", ".xml"):
        out += scan_html(text, where)
    return out


# ---------------------------------------------------------------- HTML
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0\d*)?\s*(?:;|$)|font-size\s*:\s*[0-3](?:\.\d+)?px|"
    r"font-size\s*:\s*0\b|color\s*:\s*(?:#fff\b|#ffffff\b|white\b|transparent\b|rgba\([^)]*,\s*0\s*\))|left\s*:\s*-\d{3,}px|"
    r"text-indent\s*:\s*-\d{3,}", re.I)
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class _HiddenHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[bool] = []
        self.hidden_text: list[str] = []
        self.comments: list[str] = []
        self.attrs_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        hidden = bool(self.stack and self.stack[-1])
        if "hidden" in a or a.get("aria-hidden") == "true" or _HIDDEN_STYLE.search(a.get("style") or ""):
            hidden = True
        if tag in ("script", "style", "template", "noscript"):
            hidden = None  # code, not text: ignore its content
        for k in ("alt", "title", "aria-label", "data-hint", "data-note"):
            if a.get(k):
                self.attrs_text.append(f"{tag}[{k}]={a[k]}")
        if tag not in _VOID:
            self.stack.append(hidden)

    def handle_endtag(self, tag):
        if tag not in _VOID and self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.stack and self.stack[-1] and data.strip():
            self.hidden_text.append(data.strip())

    def handle_comment(self, data):
        if len(data.strip()) > 3:
            self.comments.append(data.strip())


def scan_html(text: str, where: str) -> list[dict]:
    p = _HiddenHTML()
    try:
        p.feed(text)
    except Exception:  # noqa: BLE001 - malformed HTML must not stop the intake
        pass
    out = [{"kind": "hidden-html", "where": where, "detail": "text inside a hidden element", "text": escape_invisible(t)}
           for t in p.hidden_text[:MAX_PER_FILE]]
    out += [{"kind": "info", "where": where, "detail": "HTML comment", "text": escape_invisible(c)} for c in p.comments[:MAX_PER_FILE]]
    out += [{"kind": "info", "where": where, "detail": "attribute text", "text": escape_invisible(t)} for t in p.attrs_text[:MAX_PER_FILE]]
    return out


# ---------------------------------------------------------------- PDF
def _rgb(colorspace, color) -> tuple[float, float, float] | None:
    if color is None:
        return None
    c = tuple(color)
    if colorspace == 1 or len(c) == 1:
        return (c[0] * 255,) * 3
    if colorspace == 4 or len(c) == 4:
        cc, m, y, k = c
        return (255 * (1 - cc) * (1 - k), 255 * (1 - m) * (1 - k), 255 * (1 - y) * (1 - k))
    if len(c) >= 3:
        return (c[0] * 255, c[1] * 255, c[2] * 255)
    return None


def _visibility(arr, scale: float, bbox, rgb) -> tuple[bool, str]:
    """Is text of colour `rgb` actually drawn inside `bbox` of the rendered page `arr` (H,W,3)?"""
    import numpy as np
    H, W = arr.shape[:2]
    x0, y0, x1, y1 = (v * scale for v in bbox)
    pad = max(2.0, 0.35 * (y1 - y0))
    ix0, iy0, ix1, iy1 = int(max(0, x0)), int(max(0, y0)), int(min(W, x1 + 0.999)), int(min(H, y1 + 0.999))
    if ix1 - ix0 < 1 or iy1 - iy0 < 1:
        return False, "outside the rendered page"
    ox0, oy0, ox1, oy1 = int(max(0, x0 - pad)), int(max(0, y0 - pad)), int(min(W, x1 + pad)), int(min(H, y1 + pad))
    outer = arr[oy0:oy1, ox0:ox1].reshape(-1, 3).astype(float)
    mask = np.ones((oy1 - oy0, ox1 - ox0), bool)
    mask[iy0 - oy0:iy1 - oy0, ix0 - ox0:ix1 - ox0] = False
    ring = outer[mask.ravel()]
    inner = arr[iy0:iy1, ix0:ix1].reshape(-1, 3).astype(float)
    c = np.array(rgb, float)
    # background = the ring around the box AND the inside of the box (text on a coloured cell inside a white page)
    bg_ring = np.median(ring if len(ring) >= 8 else inner, axis=0)
    bg_in = np.median(inner, axis=0)
    d_ring, d_in = float(np.linalg.norm(c - bg_ring)), float(np.linalg.norm(c - bg_in))
    if max(d_ring, d_in) < 45:
        return False, f"text colour {_hex(c)} ~ background {_hex(bg_ring)}"
    bg, d = (bg_ring, d_ring) if d_ring >= d_in else (bg_in, d_in)
    dc = np.linalg.norm(inner - c, axis=1)
    db = np.linalg.norm(inner - bg, axis=1)
    hits = int(((dc < 0.4 * d) & (db > 0.35 * d)).sum())
    if hits < 2:
        return False, f"no pixels of text colour {_hex(c)} rendered in its box (covered/clipped?)"
    return True, ""


def _hex(c) -> str:
    r, g, b = (int(round(max(0, min(255, v)))) for v in c)
    return f"#{r:02x}{g:02x}{b:02x}"


def _area(b) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _inter(a, b) -> float:
    return _area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def scan_pdf(path: Path, where: str | None = None, zoom: float = 2.0) -> tuple[list[dict], dict]:
    """Hidden text + invisible characters + injection phrases in a PDF.

    Returns (findings, info) where info = {pages, metadata, links, embedded_files, text_by_page}.
    """
    import numpy as np
    import pymupdf
    where = where or str(path)
    findings: list[dict] = []
    info: dict = {"pages": 0, "metadata": {}, "links": [], "embedded_files": [], "text_by_page": []}
    doc = pymupdf.open(str(path))
    info["pages"] = doc.page_count
    info["metadata"] = {k: v for k, v in (doc.metadata or {}).items() if v}
    meta_txt = "\n".join(f"{k}: {v}" for k, v in info["metadata"].items())
    findings += scan_invisible_text(meta_txt, f"{where}#metadata") + scan_injection_text(meta_txt, f"{where}#metadata")
    try:
        names = doc.embfile_names()
    except Exception:  # noqa: BLE001
        names = []
    for nm in names:
        info["embedded_files"].append(nm)
        findings.append({"kind": "pdf-attachment", "where": where, "detail": f"embedded file {nm!r}", "text": ""})
    try:
        if doc.is_pdf and "/JavaScript" in (doc.xref_object(doc.pdf_catalog()) or "") + "".join(
                doc.xref_object(x) for x in range(1, min(doc.xref_length(), 5000)) if "JavaScript" in (doc.xref_get_key(x, "S") or ("", ""))[1]):
            findings.append({"kind": "pdf-javascript", "where": where, "detail": "PDF contains JavaScript", "text": ""})
    except Exception:  # noqa: BLE001
        pass
    texts = []
    for pno in range(doc.page_count):
        try:
            texts.append(doc[pno].get_text("text"))
        except Exception:  # noqa: BLE001
            texts.append("")
    norm_doc = " ".join(" ".join(texts).split())
    all_hidden: list[tuple[int, str, list, tuple]] = []
    for pno in range(doc.page_count):
        page = doc[pno]
        pw = f"{where} p{pno + 1}"
        ptext = texts[pno]
        info["text_by_page"].append(ptext)
        for ln in page.get_links():
            if ln.get("uri"):
                info["links"].append({"page": pno + 1, "uri": ln["uri"]})
        try:
            trace = page.get_texttrace()
        except Exception as exc:  # noqa: BLE001
            findings.append({"kind": "info", "where": pw, "detail": f"text trace failed: {exc}", "text": ""})
            trace = []
        try:
            bboxlog = page.get_bboxlog()
        except Exception:  # noqa: BLE001
            bboxlog = []
        arr = None
        if pno < MAX_RENDER_PAGES:
            try:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False, colorspace=pymupdf.csRGB)
                arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3]
            except Exception as exc:  # noqa: BLE001
                findings.append({"kind": "info", "where": pw, "detail": f"render for the visibility check failed: {exc}", "text": ""})
        elif pno == MAX_RENDER_PAGES:
            findings.append({"kind": "info", "where": where, "detail": f"colour/cover check limited to the first {MAX_RENDER_PAGES} pages", "text": ""})
        prect = page.rect
        hidden_runs: list[tuple[str, str, tuple]] = []
        for span in trace:
            txt = "".join(chr(c[0]) for c in span.get("chars", ()) if c[0] >= 0)
            if not txt.strip():
                continue
            bbox = tuple(span.get("bbox") or (0, 0, 0, 0))
            reasons = []
            if span.get("type") == 3:
                reasons.append("invisible render mode (Tr 3)")
            op = span.get("opacity")
            if op is not None and op < 0.1:
                reasons.append(f"opacity {op:.2f}")
            size = span.get("size") or 0
            if 0 < size < 4:
                reasons.append(f"font size {size:.1f}")
            if _area(bbox) > 0 and _inter(bbox, tuple(prect)) < 0.5 * _area(bbox):
                reasons.append("outside the page box")
            if not reasons and arr is not None and span.get("type") in (0, 1, 2):
                rgb = _rgb(span.get("colorspace"), span.get("color"))
                if rgb is not None:
                    vis, why = _visibility(arr, zoom, bbox, rgb)
                    if not vis:
                        seq = span.get("seqno")
                        cover = ""
                        if isinstance(seq, int) and seq < len(bboxlog):
                            for kind, b in bboxlog[seq + 1:]:
                                if kind in ("fill-image", "fill-path", "fill-shade") and _inter(bbox, b) >= 0.9 * max(_area(bbox), 1e-9):
                                    cover = f"; covered by a later {kind}"
                                    break
                        reasons.append(why + cover)
            if reasons:
                hidden_runs.append(("; ".join(reasons), txt, bbox))
        # merge runs on the same line with the same reason
        merged: list[list] = []
        for why, txt, bb in hidden_runs:
            if merged and merged[-1][0] == why and abs(merged[-1][3][1] - bb[1]) < 2 and bb[0] >= merged[-1][3][0]:
                merged[-1][1] += txt
                merged[-1][2].append(txt)
                merged[-1][3] = (merged[-1][3][0], merged[-1][3][1], bb[2], max(bb[3], merged[-1][3][3]))
            else:
                merged.append([why, txt, [txt], bb])
        all_hidden += [(pno, why, parts, bb) for why, _, parts, bb in merged]
        findings += symbol_glyphs_as_info(scan_invisible_text(ptext, pw))
        findings += scan_injection_text(ptext, pw)
    # hidden text that is also visible elsewhere (PowerPoint animation leftovers, repeated footers) is cosmetic
    norm = (lambda t: " ".join(t.split()))
    hidden_count: dict[str, int] = {}
    for _, _, parts, _ in all_hidden:
        for p in parts:
            if norm(p):
                hidden_count[norm(p)] = hidden_count.get(norm(p), 0) + 1
    shown = 0
    for pno, why, parts, bb in all_hidden:
        keys = [norm(p) for p in parts if norm(p)]
        dup = bool(keys) and all(norm_doc.count(k) > hidden_count[k] for k in keys)
        text = escape_invisible("".join(parts).strip())
        loc = f"{where} p{pno + 1} @({bb[0]:.0f},{bb[1]:.0f})"
        if dup:
            findings.append({"kind": "info", "where": loc, "detail": f"hidden ({why}) but the same text is visible elsewhere: cosmetic", "text": text})
            continue
        shown += 1
        if shown <= MAX_PER_FILE * 2:
            findings.append({"kind": "hidden-pdf-text", "where": loc, "detail": why, "text": text})
    if shown > MAX_PER_FILE * 2:
        findings.append({"kind": "hidden-pdf-text", "where": where, "detail": f"... and {shown - 2 * MAX_PER_FILE} more hidden runs", "text": ""})
    doc.close()
    return findings, info


# ---------------------------------------------------------------- generic entry point
def scan_path(path: Path) -> list[dict]:
    """Scan one file of any kind (PDF, HTML, text, data). Binary non-PDF files are skipped."""
    p = Path(path)
    with open(p, "rb") as f:
        head = f.read(5)
    if head.startswith(b"%PDF") or p.suffix.lower() == ".pdf":
        return scan_pdf(p)[0]
    return scan_text_file(p)


SEVERE = {"invisible", "homoglyph", "hidden-pdf-text", "hidden-html", "pdf-attachment", "pdf-javascript", "injection",
          "ai-mention"}


def count_flags(findings: list[dict]) -> int:
    return sum(1 for f in findings if f["kind"] in SEVERE and not f["detail"].startswith("... and"))


def review_items(findings: list[dict]) -> list[dict]:
    """Findings that need a human before anyone acts on the level: phrases that try to steer an AI, and
    deliberately smuggled text (decoded tag / variation-selector payloads)."""
    return [f for f in findings if not f["detail"].startswith("... and") and
            (f["kind"] == "injection" or (f["kind"] == "invisible" and "DECODED" in f["detail"]))]


def format_findings(findings: list[dict]) -> str:
    lines = []
    for f in findings:
        t = f" | {f['text']!r}" if f.get("text") else ""
        lines.append(f"[{f['kind']}] {f['where']}: {f['detail']}{t}")
    return "\n".join(lines)


if __name__ == "__main__":
    allf = []
    for a in sys.argv[1:]:
        allf += scan_path(Path(a))
    print(format_findings(allf) or "nothing found")
    sys.exit(1 if count_flags(allf) else 0)
