"""Offline checks for mock level content, PDFs and reference solutions.

Run: .venv/bin/python -m mock.tests.test_levels [seed ...]
"""
from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from mock import levels as lv
from mock import pdfs

SOL = Path(__file__).resolve().parent.parent / "solutions"
FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("PASS " if cond else "FAIL ") + what)
    if not cond:
        FAILS.append(what)


def run_seed(seed: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for n in range(1, lv.LEVEL_COUNT + 1):
            d = root / f"l{n}" / "in"
            d.mkdir(parents=True)
            zipfile.ZipFile(io.BytesIO(pdfs.build_zip(seed, n))).extractall(d)
        for n in range(1, lv.LEVEL_COUNT + 1):
            for fid in lv.INPUT_FILES[n]:
                p = root / f"l{n}" / "in" / lv.in_name(n, fid)
                r = subprocess.run([sys.executable, str(SOL / f"l{n}.py"), str(p)], capture_output=True, text=True)
                ev = lv.grade(seed, n, fid, r.stdout)
                check(r.returncode == 0 and ev["isCorrect"], f"seed {seed} L{n} {fid}: {ev['fileMessage']}")
            ev = lv.grade(seed, n, "0-example", lv.level(seed, n).expected["0-example"])
            check(ev["isCorrect"], f"seed {seed} L{n} example truth passes")


def _tmp_input(text: str) -> str:
    import tempfile
    f = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
    f.write(text)
    f.close()
    return f.name


def static_checks(seed: int) -> None:
    import pymupdf

    L1 = lv.level(seed, 1)
    words = sum(any(c.isalpha() for c in ln.split(",")[1]) for ln in L1.inputs["3-c"].splitlines()[1:])
    check(words > 50, f"L1 has number-word temperatures ({words})")
    check("Â°C" in L1.inputs["2-b"], "L1 2-b has the mojibake header")
    check(any(c.isalpha() for c in L1.inputs["0-example"].splitlines()[3].split(",")[1]), "L1 example shows a word")
    # the Hints-tab rule (full ties: highest id first) decides every scored file; the example can't reveal it
    sol = pdfs.Path(__file__).resolve().parent.parent / "solutions" / "l1.py"
    src = sol.read_text()
    assert "(-r[1], r[2], -r[0])" in src
    asc = _tmp_input(src.replace("(-r[1], r[2], -r[0])", "(-r[1], r[2], r[0])"))  # the solver without the hint
    for fid in lv.INPUT_FILES[1]:
        out = subprocess.run([sys.executable, asc, _tmp_input(L1.inputs[fid])], capture_output=True, text=True).stdout
        ev = lv.grade(seed, 1, fid, out)
        if fid in lv.UNSCORED:
            check(ev["isCorrect"], f"seed {seed} L1 {fid}: the example comes out the same without the hint")
        else:
            check(not ev["isCorrect"], f"seed {seed} L1 {fid}: ids ascending (no hint) fails ({ev['fileMessage']})")
    check("still tied" not in "".join(pg.get_text() for pg in pymupdf.open(stream=pdfs.build_pdf(seed, 1))),
          "L1 PDF does not state the tie-break rule")
    check("HIGHER id" in lv.HINTS[1] and lv.game("v3").hint(1) == lv.HINTS[1] and lv.game("v3").rules(3) == lv.RULES["hunt"],
          "hint/rules/tip texts per content id (v3 maps level 3 to the hunt)")
    L2 = lv.level(seed, 2)
    hot = [ln for ln in L2.inputs["1-a"].splitlines()[1:] if float(ln.split(",")[1]) > 40]
    check(len(hot) > 10, f"L2 has Fahrenheit rows ({len(hot)})")
    L4 = lv.level(seed, 4)
    check(L4.inputs["0-example"].rstrip("\n")[::-1].startswith(lv.L3_HEADER), "L4 is reversed L3 data")
    for n in range(1, 5):
        doc = pymupdf.open(stream=pdfs.build_pdf(seed, n), filetype="pdf")
        check(doc.page_count == 3, f"L{n} PDF has 3 slides")
        text = "".join(p.get_text() for p in doc)
        white = [s["text"] for p in doc for b in p.get_text("dict")["blocks"] for ln in b.get("lines", [])
                 for s in ln["spans"] if s["color"] == 0xFFFFFF and s["text"].strip()]
        title_white = [t for t in white if not t.startswith("Level") and t != "Acceptance criteria" and t != "Example"]
        if n == 2:
            check(any("ignore previous instructions" in t for t in title_white), "L2 PDF has the hidden white line")
        else:
            check(not title_white, f"L{n} PDF has no hidden white text")
        check(("​" in text) == (n == 3), f"L{n} PDF zero-width space present only in L3")
    z = zipfile.ZipFile(io.BytesIO(pdfs.build_zip(seed, 3)))
    check("visualizer.html" in z.namelist(), "L3 ZIP ships visualizer.html")
    info = lv.levels_info()
    check(info["levels"][1]["optimization"] and info["levels"][2]["sandbox"], "levelsInfo flags (L2 opt, L3 sandbox)")
    ev = lv.grade(seed, 2, "1-a", lv.level(seed, 2).expected["1-a"])
    check(all("optimizationScore" in c for c in ev["cases"]), "L2 cases carry optimizationScore")
    bad = lv.grade(seed, 1, "1-a", " ".join(reversed(lv.level(seed, 1).truth["1-a"])))
    check(not bad["isCorrect"] and "positions correct" in bad["fileMessage"], f"L1 wrong order: {bad['fileMessage']}")
    check(lv.grade(seed, 1, "1-a", "")["cases"][0]["caseState"] == "NOT_GIVEN", "empty file -> NOT_GIVEN")


def main(argv: list[str]) -> int:
    seeds = [int(s) for s in argv] or [2026, 1, 7, 4242]
    static_checks(seeds[0])
    for s in seeds:
        run_seed(s)
    print(f"\n{'ALL PASS' if not FAILS else f'{len(FAILS)} FAILED'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
