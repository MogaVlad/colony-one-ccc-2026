"""raw/ -> classified files: unpack archives (nested too), classify, pair examples, find upload targets.

Nothing here deletes anything. Archives unpack into raw/unpacked/<archive name>/ with path-traversal
protection; a marker file records the archive's hash so re-runs skip unchanged archives.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

SKIP_DIRS = {"snaps", "verdicts", "unpacked", "__MACOSX", ".git", "tour", "net-statement"}  # tour/net-statement: bridge
# bridge / platform metadata that can sit in raw/ next to the level files
META_NAMES = {"game-info.json", "contestant-info.json", "level.json", "files.json", "meta.json", "manifest.json",
              "headers.json", ".ds_store", "thumbs.db", "desktop.ini"}
META_SUFFIXES = (".meta.json", ".headers.json", ".har", ".log", ".part", ".crdownload", ".tmp")
IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
OTHER_EXT = {".html", ".htm", ".js", ".mjs", ".css", ".svg", ".wasm", ".map", ".ico", ".woff", ".woff2", ".ttf"}
DOC_EXT = {".md", ".docx", ".pptx", ".doc", ".ppt", ".rtf", ".odt"}
MAX_UNPACK_BYTES = 8 << 30
AUX_WORDS = ("all_data_from", "species", "train", "labels", "readme", "dictionary", "meta", "mapping", "lookup",
             "description", "vocab", "classes", "categories", "legend", "history", "historic", "reference", "schema")


@dataclass
class Item:
    src: Path            # absolute path of the source file (raw/ or raw/unpacked/...)
    rel: str             # path inside its archive / raw (posix), used for the destination
    kind: str = ""       # input | expected | statement | other | skip
    dest: str = ""       # level-relative destination, e.g. "in/level_1_a.in"
    origin: str = ""     # raw-relative path of the archive it came from (or of itself)
    sha1: str = ""
    notes: list = field(default_factory=list)


def sha1(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(8 << 20), b""):
            h.update(b)
    return h.hexdigest()


def magic(path: Path) -> str | None:
    try:
        with open(path, "rb") as f:
            head = f.read(300)
    except OSError:
        return None
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        return "zip"
    if head.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"BZh"):
        return "bzip2"
    if head.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if head.startswith(b"Rar!"):
        return "rar"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    return None


def is_archive(path: Path) -> bool:
    m = magic(path)
    if m in ("zip", "7z", "tar", "rar"):
        # .docx/.pptx/.xlsx/.jar are zips too; only office files are kept as files
        return path.suffix.lower() not in (".docx", ".pptx", ".xlsx", ".odt", ".ods", ".jar", ".npz", ".whl")
    if m in ("gzip", "bzip2", "xz"):
        return True
    return False


def archive_encrypted(path: Path) -> bool:
    """True for a password-protected zip/7z (it cannot be unpacked without the password from the statement)."""
    m = magic(path)
    try:
        if m == "zip":
            with zipfile.ZipFile(path) as z:
                return any(i.flag_bits & 0x1 for i in z.infolist())
        if m in ("7z", "rar"):
            exe = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
            if exe:
                r = subprocess.run([exe, "l", "-slt", "-p", str(path)], capture_output=True, text=True, timeout=60)
                return "Encrypted = +" in r.stdout or "Wrong password" in (r.stdout + r.stderr) or "Can not open encrypted" in (r.stdout + r.stderr)
    except Exception:  # noqa: BLE001
        return False
    return False


def _safe_name(s: str) -> str:
    s = re.sub(r"[^\w.\-+=@ ]+", "_", s).strip(" .")
    return s or "file"


def _within(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _extract(archive: Path, dest: Path) -> list[str]:
    """Extract one archive into dest. Returns notes. Raises on failure."""
    notes = []
    dest.mkdir(parents=True, exist_ok=True)
    m = magic(archive)
    if m == "zip":
        with zipfile.ZipFile(archive) as z:
            total = sum(i.file_size for i in z.infolist())
            if total > MAX_UNPACK_BYTES:
                raise RuntimeError(f"zip expands to {total} bytes, refusing")
            for info in z.infolist():
                name = info.filename
                if info.flag_bits & 0x800 == 0:
                    # legacy (cp437) names: zipfile decoded them as cp437; try to recover UTF-8 names
                    try:
                        name = name.encode("cp437").decode("utf-8")
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        pass
                norm = name.replace("\\", "/")
                raw_parts = PurePosixPath(norm).parts
                if norm.startswith("/") or ".." in raw_parts or re.match(r"^[A-Za-z]:", norm):
                    notes.append(f"skipped unsafe path {name!r}")
                    continue
                parts = [p for p in raw_parts if p not in ("", ".")]
                if not parts:
                    continue
                target = dest.joinpath(*parts)
                if not _within(dest, target):
                    notes.append(f"skipped unsafe path {name!r}")
                    continue
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out, 8 << 20)
    elif m in ("tar", "gzip", "bzip2", "xz"):
        if m != "tar" and not tarfile.is_tarfile(archive):
            # single compressed file (x.csv.gz)
            import bz2
            import gzip
            import lzma
            opener = {"gzip": gzip.open, "bzip2": bz2.open, "xz": lzma.open}[m]
            stem = archive.name
            for ext in (".gz", ".bz2", ".xz", ".tgz"):
                if stem.lower().endswith(ext):
                    stem = stem[: -len(ext)]
                    break
            with opener(archive, "rb") as src, open(dest / (_safe_name(stem) or "file"), "wb") as out:
                shutil.copyfileobj(src, out, 8 << 20)
        else:
            with tarfile.open(archive) as t:
                t.extractall(dest, filter="data")
    elif m in ("7z", "rar"):
        exe = shutil.which("7z") or shutil.which("7za") or shutil.which("7zz")
        if not exe:
            raise RuntimeError("7z binary not found")
        r = subprocess.run([exe, "x", "-y", "-bd", f"-o{dest}", str(archive)], capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise RuntimeError(f"7z failed: {r.stderr.strip()[:300] or r.stdout.strip()[-300:]}")
        for p in dest.rglob("*"):
            if p.is_symlink() or not _within(dest, p):
                p.unlink(missing_ok=True)
                notes.append(f"removed unsafe entry {p.name!r}")
    else:
        raise RuntimeError(f"unknown archive type {m}")
    return notes


def unpack_all(raw: Path, force: bool = False, max_rounds: int = 4) -> tuple[list[str], list[str]]:
    """Unpack every archive under raw/ (outside snaps/verdicts) into raw/unpacked/, nested ones too.

    Returns (changed archive rel-paths, notes).
    """
    unpacked = raw / "unpacked"
    changed, notes = [], []
    done: set[Path] = set()
    for _ in range(max_rounds):
        found = False
        for arch in _walk(raw, include_unpacked=True):
            if arch in done or not is_archive(arch):
                continue
            done.add(arch)
            found = True
            rel = arch.relative_to(raw).as_posix()
            if archive_encrypted(arch):
                notes.append(f"{rel}: ENCRYPTED archive (password needed): placed in in/ unchanged")
                continue
            if rel.startswith("unpacked/"):
                # nested: unpack next to its parent tree, under <dir>/<name>.d/
                dest = arch.parent / (arch.name + ".d")
            else:
                dest = unpacked / _safe_name(arch.name)
            marker = dest / ".intake-src"
            digest = sha1(arch)
            if not force and marker.exists() and marker.read_text().strip() == digest:
                continue
            try:
                notes += [f"{rel}: {n}" for n in _extract(arch, dest)]
                marker.write_text(digest)
                changed.append(rel)
            except Exception as exc:  # noqa: BLE001 - a broken archive must not stop the intake
                notes.append(f"{rel}: unpack failed: {exc}")
        if not found:
            break
    return changed, notes


def _walk(raw: Path, include_unpacked: bool = False):
    for p in sorted(raw.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        parts = p.relative_to(raw).parts
        top = parts[0]
        if top in SKIP_DIRS and not (include_unpacked and top == "unpacked"):
            continue
        if any(x == "__MACOSX" or x.startswith("._") for x in parts) or p.name == ".intake-src":
            continue
        yield p


# ---------------------------------------------------------------- classification
def _is_meta(name: str, top_level: bool) -> bool:
    n = name.lower()
    if n.startswith(".") or n in (".ds_store", "thumbs.db", "desktop.ini"):
        return True
    return top_level and (n in META_NAMES or n.endswith(META_SUFFIXES))


def classify_name(name: str, path: Path | None = None) -> str:
    """input | expected | statement | other | doc for one file name."""
    n = name.lower()
    stem, ext = (n.rsplit(".", 1) + [""])[:2] if "." in n else (n, "")
    ext = "." + ext if ext else ""
    if ext == ".pdf" or (path is not None and magic(path) == "pdf"):
        return "statement"
    if ext in OTHER_EXT:
        return "other"
    if ext in DOC_EXT:
        return "doc"
    if ext in IMG_EXT:
        return "input"
    toks = [t for t in re.split(r"[^a-z0-9]+", stem) if t]
    if ext in (".out", ".ans", ".expected", ".sol", ".answer"):
        return "expected"
    if re.match(r"^(out|output|outputs|expected|answer|answers|solution|sol)[_\-.]", n) or n.startswith("out_"):
        return "expected"
    if re.search(r"sample[_\-]?submission|submission[_\-]?sample|example[_\-]?submission", n):
        return "expected"
    if {"sample", "example"} & set(toks) and {"out", "output", "answer", "solution", "expected"} & set(toks):
        return "expected"
    return "input"


def pair_key(name: str) -> str:
    """Name with in/out markers and the extension removed: in_level-2_0-example.txt -> level_2_0_example."""
    n = name.lower()
    if "." in n:
        n = n.rsplit(".", 1)[0]
    toks = [t for t in re.split(r"[^a-z0-9]+", n) if t]
    drop = {"in", "input", "inputs", "out", "output", "outputs", "expected", "answer", "answers", "ans", "sol", "solution"}
    return "_".join(t for t in toks if t not in drop)


_PLATFORM = re.compile(r"^in_level-(\d+)_(.+)\.txt$", re.I)
_LEVEL_ID = re.compile(r"^level[_\-\s]?(\d+)(?:[_\-\s](.+?))?\.[a-z0-9]+$", re.I)
_TARGET_ID = re.compile(r"^(\d+([-_][a-z0-9]+)?|[a-z]|[a-z]\d+|\d*[-_]?(small|medium|large|big|huge|tiny|hidden|test|eval|final|main))$", re.I)


def file_id(name: str) -> tuple[str | None, bool]:
    """(file id, is_example) from a level file name, or (None, False) if the name has no level pattern."""
    m = _PLATFORM.match(name)
    if m:
        fid = m.group(2)
        return fid, "example" in fid.lower() or "sample" in fid.lower()
    m = _LEVEL_ID.match(name)
    if m:
        fid = m.group(2) or ""
        low = fid.lower()
        if low in ("sample", "example") or low.startswith(("sample", "example")) or low.endswith(("sample", "example")):
            return fid, True
        if fid == "" or _TARGET_ID.match(fid):
            return fid, False
        return None, False
    return None, False


def upload_name(input_name: str, out_ext: str | None) -> str:
    m = _PLATFORM.match(input_name)
    if m:
        return f"out_level-{m.group(1)}_{m.group(2)}.txt"
    for pre, rep in (("in_", "out_"), ("in-", "out-"), ("input_", "output_"), ("input-", "output-")):
        if input_name.lower().startswith(pre):
            return rep + input_name[len(pre):]
    stem = input_name.rsplit(".", 1)[0] if "." in input_name else input_name
    return stem + (out_ext or ".out")


def strip_common_top(rels: list[str]) -> dict[str, str]:
    """Drop a single shared top-level directory (zip of a folder)."""
    parts = [PurePosixPath(r).parts for r in rels]
    if parts and all(len(p) > 1 for p in parts) and len({p[0] for p in parts}) == 1:
        return {r: PurePosixPath(*p[1:]).as_posix() for r, p in zip(rels, parts)}
    return {r: r for r in rels}


def collect(raw: Path) -> list[Item]:
    """Every candidate file under raw/ (top level + unpacked archives), classified, with destinations."""
    items: list[Item] = []
    groups: dict[str, list[Path]] = {}
    for p in _walk(raw, include_unpacked=True):
        rel = p.relative_to(raw).as_posix()
        if is_archive(p) and not archive_encrypted(p):
            continue  # its contents are collected from raw/unpacked/
        if rel.startswith("unpacked/"):
            # group by the archive root (raw/unpacked/<archive>/...)
            root = "/".join(rel.split("/")[:2])
            groups.setdefault(root, []).append(p)
        else:
            groups.setdefault("", []).append(p)
    for root, files in groups.items():
        base = raw / root if root else raw
        rels = [f.relative_to(base).as_posix() for f in files]
        mapping = strip_common_top(rels) if root else {r: r for r in rels}
        for f, r in zip(files, rels):
            inner = mapping[r]
            # nested archive trees "<x>.zip.d/..." flatten to their contents
            inner = "/".join(seg for seg in inner.split("/") if not re.search(r"\.[A-Za-z0-9]+\.d$", seg))
            it = Item(src=f, rel=inner, origin=root.replace("unpacked/", "", 1) if root else r)
            if _is_meta(f.name, not root):
                it.kind = "skip"
            else:
                it.kind = classify_name(f.name, f)
            items.append(it)
    _assign_dests(items)
    return items


def _assign_dests(items: list[Item]) -> None:
    used: dict[str, str] = {}
    for it in items:
        it.sha1 = sha1(it.src)
        if it.kind == "skip":
            continue
        folder = {"input": "in", "expected": "expected", "statement": "statement", "other": "other", "doc": "statement"}[it.kind]
        rel = it.rel
        if it.kind in ("statement", "doc", "other", "expected"):
            rel = PurePosixPath(rel).name
        else:
            # data files keep sub-folders only when they hold images or name clashes would occur
            if PurePosixPath(rel).suffix.lower() not in IMG_EXT:
                rel = PurePosixPath(rel).name
        rel = "/".join(_safe_name(seg) for seg in rel.split("/"))
        dest = f"{folder}/{rel}"
        if dest in used and used[dest] != it.sha1:
            stem, dot, ext = rel.rpartition(".")
            k = 2
            while f"{folder}/{stem}__{k}.{ext}" in used if dot else f"{folder}/{rel}__{k}" in used:
                k += 1
            dest = f"{folder}/{stem}__{k}.{ext}" if dot else f"{folder}/{rel}__{k}"
            it.notes.append(f"name clash, stored as {dest}")
        used[dest] = it.sha1
        it.dest = dest
