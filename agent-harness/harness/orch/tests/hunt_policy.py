"""Test policy for `./ccc play` against the mock's interactive level (variant v3, level 3 "The Lost Logger").

State JSON (GET level/3/state) on stdin → one action on stdout, per the play contract. Stateless: the plan is recomputed
from the probes in the state on every call, using the mock's reference planner (mock/solutions/hunt.py).
  PLAYING        → {"move": N|S|E|W|probe}   (the next step towards the best probe spot / the proven cell)
  FOUND          → {"done": true, "answer": "x y"}
  OUT_OF_ACTIONS → {"_path": "/api/contestant/level/{N}/reset"}  (a new episode)
An HTTP error state (_http_status) is answered like the state it carries.
"""
from __future__ import annotations

import json
import sys

from mock.solutions.hunt import Planner


def world_of(st: dict) -> dict:
    rows = st["map"]
    rocks = {(x, y) for y, r in enumerate(rows) for x, c in enumerate(r) if c == "#"}
    return {"w": st["width"], "h": st["height"], "rocks": rocks, "start": (st["start"]["x"], st["start"]["y"]),
            "max_actions": st["maxActions"], "treasure": None}


def decide(st: dict) -> dict:
    if st.get("status") == "FOUND":
        return {"done": True, "answer": f"{st['found']['x']} {st['found']['y']}"}
    if st.get("status") != "PLAYING":
        return {"_path": "/api/contestant/level/{N}/reset"}
    pl = Planner(world_of(st))
    pos = (st["x"], st["y"])
    probes = [(p["x"], p["y"], p["distance"]) for p in st.get("probes", [])]
    cands = pl.fits(pl.cells, probes)
    target = cands[0] if len(cands) == 1 else pl.next_spot(pos, cands, {(x, y) for x, y, _ in probes})
    return {"move": (pl.path(pos, target) + ["probe"])[0]}


if __name__ == "__main__":
    print(json.dumps(decide(json.load(sys.stdin))))
