"""Mock L1 reference: rank stations by temperature desc, humidity asc, then highest id first (that last rule is
only in the game's Hints tab, not in the PDF). Usage: python l1.py INPUT"""
import csv
import re
import sys

UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"}


def num(s: str) -> float:
    s = s.strip().lower()
    try:
        return float(s)
    except ValueError:
        pass
    neg = s.startswith(("minus ", "negative "))
    parts = re.split(r"[\s-]+", s.split(" ", 1)[1] if neg else s)
    v = sum(UNITS.get(p, TENS.get(p, 0)) for p in parts if p and p != "and")
    return -v if neg else v


rows = list(csv.reader(open(sys.argv[1], encoding="utf-8-sig")))[1:]
rows = [(int(r[0]), num(r[1]), num(r[2])) for r in rows if r]
rows.sort(key=lambda r: (-r[1], r[2], -r[0]))
print(" ".join(str(r[0]) for r in rows))
