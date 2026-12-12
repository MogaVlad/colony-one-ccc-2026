"""UI-mode test policy for `./ccc play --ui` on the mock hunt (variant v3, level 3): no JSON API, only the screen.

Decides from the UI state (visible text, clickable elements) and its own episode memory ($CCC_PLAY_LOG: the steps so
far). Navigation first: the hunt not on screen → click the "Level 3" tab (selector from state["elements"]) or reload a
stale page. Then game step 0 → click "New trip" (text selector) · 1 → press ArrowDown (keyboard) · 2 → click the
Probe button (element selector) · 3 → done, answer = the position read from the status line "at (x, y)".
"""
from __future__ import annotations

import json
import os
import re
import sys


def game_steps_done() -> int:
    """Successful game actions so far (navigation steps carry "_note": "nav" and do not count)."""
    p = os.environ.get("CCC_PLAY_LOG")
    if not p or not os.path.exists(p):
        return 0
    n = 0
    for line in open(p, encoding="utf-8"):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        act = rec.get("action") or {}
        n += rec.get("status") == 200 and act.get("_note") == "game"
    return n


def decide(st: dict) -> dict:
    if "Trip " not in st["text"]:  # the hunt is not on screen: open level 3, or reload a page that predates it
        tab = next((e for e in st["elements"] if e["text"].strip() == "Level 3"), None)
        return {"_ui": [{"click": tab["sel"]}] if tab else [{"reload": True}], "_note": "nav"}
    k = game_steps_done()
    moves = [e for e in st["elements"] if e["text"] in ("North", "South", "East", "West", "Probe")]
    if k in (1, 2) and any(e["disabled"] for e in moves):  # the game ignores input while busy: wait, look again
        return {"_ui": {"wait": 0.4}, "_note": "nav"}
    if k == 0:
        return {"_ui": [{"click": "text=New trip"}], "_note": "game"}
    if k == 1:
        return {"_ui": {"key": "ArrowDown"}, "_note": "game"}
    if k == 2:
        probe = next(e for e in st["elements"] if e["text"] == "Probe")
        return {"_ui": [{"click": probe["sel"]}], "_note": "game"}
    m = re.search(r"at \((\d+), (\d+)\)", st["text"])
    return {"done": True, "answer": f"{m.group(1)} {m.group(2)}" if m else "?"}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin))))
