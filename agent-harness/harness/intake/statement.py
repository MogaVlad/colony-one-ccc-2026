"""Statement extraction: PDF -> text (pdftotext -layout), page PNGs (200 dpi), per-page text with markers,
embedded images, links, attachments; or the newest DOM text the bridge captured in raw/snaps/."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path


def _run(cmd: list[str], timeout: int = 180) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def pdf_to_text(pdf: Path, out_txt: Path) -> str:
    """pdftotext -layout; falls back to PyMuPDF. Returns a note ('' if pdftotext worked)."""
    if shutil.which("pdftotext"):
        rc, err = _run(["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), str(out_txt)], timeout=60)
        if rc == 0 and out_txt.exists():
            return ""
        note = f"pdftotext failed ({err[:200]}); used PyMuPDF"
    else:
        note = "pdftotext missing; used PyMuPDF"
    import pymupdf
    with pymupdf.open(str(pdf)) as doc:
        out_txt.write_text("\f".join(p.get_text("text", sort=True) for p in doc), encoding="utf-8")
    return note


MAX_PAGES = 60  # pages rendered to PNG; a longer PDF gets a note (render more with pdftoppm -f/-l by hand)


def render_pages(pdf: Path, pages_dir: Path, prefix: str = "page", dpi: int = 200) -> tuple[list[str], str]:
    """pdftoppm -r dpi -png -> pages_dir/<prefix>-K.png (K unpadded). Falls back to PyMuPDF."""
    pages_dir.mkdir(parents=True, exist_ok=True)
    tmp = pages_dir / f".tmp-{prefix}"
    note = ""
    try:
        import pymupdf
        with pymupdf.open(str(pdf)) as d:
            n_pages = d.page_count
    except Exception:  # noqa: BLE001
        n_pages = 0
    if n_pages > MAX_PAGES:
        note = f"{pdf.name}: {n_pages} pages, rendered the first {MAX_PAGES}"
    if shutil.which("pdftoppm"):
        rc, err = _run(["pdftoppm", "-r", str(dpi), "-l", str(MAX_PAGES), "-png", str(pdf), str(tmp)], timeout=180)
        made = sorted(pages_dir.glob(f".tmp-{prefix}-*.png"))
        if rc == 0 and made:
            out = []
            for f in made:
                k = int(re.search(r"-(\d+)\.png$", f.name).group(1))
                dst = pages_dir / f"{prefix}-{k}.png"
                f.replace(dst)
                out.append(dst.name)
            return sorted(out, key=lambda n: int(re.search(r"-(\d+)\.png$", n).group(1))), note
        note = f"pdftoppm failed ({err[:200]}); used PyMuPDF"
    import pymupdf
    out = []
    with pymupdf.open(str(pdf)) as doc:
        for i, page in enumerate(doc, 1):
            if i > MAX_PAGES:
                break
            pix = page.get_pixmap(dpi=dpi)
            dst = pages_dir / f"{prefix}-{i}.png"
            pix.save(str(dst))
            out.append(dst.name)
    return out, note or "pdftoppm missing; used PyMuPDF"


def extract_extras(pdf: Path, sdir: Path, tag: str, text_by_page: list[str], links: list[dict]) -> dict:
    """Embedded images -> images/, per-page text with markers -> <tag>.pages.txt, links -> links.txt,
    attachments -> attachments/. Returns a summary dict."""
    import pymupdf
    imgs_dir = sdir / "images"
    summary = {"images": [], "attachments": []}
    with pymupdf.open(str(pdf)) as doc:
        seen = set()
        for pno, page in enumerate(doc, 1):
            for img in page.get_images(full=True):
                xref = img[0]
                if xref in seen:
                    continue
                seen.add(xref)
                try:
                    d = doc.extract_image(xref)
                except Exception:  # noqa: BLE001
                    continue
                if not d or d.get("width", 0) * d.get("height", 0) < 64:
                    continue
                imgs_dir.mkdir(parents=True, exist_ok=True)
                name = f"{tag}-p{pno}-x{xref}.{d.get('ext', 'png')}"
                (imgs_dir / name).write_bytes(d["image"])
                summary["images"].append(f"images/{name}")
        try:
            names = doc.embfile_names()
        except Exception:  # noqa: BLE001
            names = []
        for nm in names:
            try:
                data = doc.embfile_get(nm)
            except Exception:  # noqa: BLE001
                continue
            adir = sdir / "attachments"
            adir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^\w.\-]+", "_", nm) or "attachment"
            (adir / safe).write_bytes(data)
            summary["attachments"].append(f"attachments/{safe}")
    with open(sdir / f"{tag}.pages.txt", "w", encoding="utf-8") as f:
        for i, t in enumerate(text_by_page, 1):
            f.write(f"===== page {i} =====\n{t.rstrip()}\n\n")
    if links:
        with open(sdir / "links.txt", "a", encoding="utf-8") as f:
            for ln in links:
                f.write(f"{tag} page {ln['page']}: {ln['uri']}\n")
    return summary


def pick_primary(pdfs: list[Path], level: int) -> Path:
    def score(p: Path):
        n = p.name.lower()
        s = 0
        if re.search(rf"level[\s_\-]*{level}\b", n) or re.search(rf"\b{level}\b", n):
            s += 10
        if "level" in n or "statement" in n or "task" in n:
            s += 3
        return (-s, -p.stat().st_size, n)
    return sorted(pdfs, key=score)[0]


# ---------------------------------------------------------------- DOM text from bridge snapshots
_DOM_PATTERNS = ["*game*inner*.txt", "*game*text*.txt", "game*.txt", "*frame*text*.txt", "*innertext*.txt",
                 "*text*.txt", "*.txt"]


def newest_snap(raw: Path) -> Path | None:
    snaps = raw / "snaps"
    if not snaps.is_dir():
        return None
    dirs = [d for d in snaps.iterdir() if d.is_dir()]
    if not dirs:
        return None
    return max(dirs, key=lambda d: (d.stat().st_mtime, d.name))


def dom_text_from_snaps(raw: Path) -> tuple[Path | None, list[Path]]:
    """(best game-text file in the newest snapshot, hidden-text files in it)."""
    d = newest_snap(raw)
    if d is None:
        return None, []
    files = [f for f in d.rglob("*") if f.is_file()]
    hidden = [f for f in files if "hidden" in f.name.lower() or "comment" in f.name.lower()]
    # the bridge writes <frame>_hidden.txt and .json: prefer .txt, and the game frame over the portal page
    hidden = [f for f in hidden if not (f.suffix == ".json" and f.with_suffix(".txt").exists())]
    game_hidden = [f for f in hidden if not f.name.lower().startswith("main")]
    hidden = game_hidden or hidden
    best = None
    for pat in _DOM_PATTERNS:
        cands = [f for f in d.rglob(pat) if f.is_file() and f not in hidden and "main" not in f.name.lower()
                 and "aria" not in f.name.lower()]
        if cands:
            best = max(cands, key=lambda f: f.stat().st_size)
            break
    if best is None:
        cands = [f for f in files if f.suffix.lower() in (".txt", ".md") and f not in hidden]
        best = max(cands, key=lambda f: f.stat().st_size) if cands else None
    return best, hidden


def write_meta(sdir: Path, meta: dict) -> None:
    (sdir / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
