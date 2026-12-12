"""Contest epochs, no browser: level events dedupe per contest, boundaries on contest.running / a new
slug / a new game id, missing components filled in without a boundary, files from an earlier contest
count as new again.

  .venv/bin/python -m harness.bridge.tests.test_epochs
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PROBE = r'''
import json, time
from harness.bridge import common as C
r = {}
C.note_contest(slug="practice", reason="t")                       # first contest
r["d1"] = C.emit_level_detected(1, "t"); r["d1_again"] = C.emit_level_detected(1, "t")
r["d2"] = C.emit_level_detected(2, "t")                           # also level.passed 1 (next level appeared)
r["p1_again"] = C.emit_level_passed(1, "t")
p, new = C.store_level_file(1, "level-1.zip", data=b"PK\x03\x04same-bytes"); r["file_new_1"] = new
r["fill_game_id"] = C.note_contest(game_id="birds")               # fills in: no boundary
r["same_again"] = C.note_contest(slug="practice", game_id="birds")
r["epoch1"] = C.epoch()["id"]
time.sleep(0.05)
r["new_slug"] = C.note_contest(slug="contest-42", reason="slug")  # boundary
r["epoch2"] = C.epoch()["id"]
r["state_level_reset"] = C.load_state().get("level")
r["d1_epoch2"] = C.emit_level_detected(1, "t")
r["p1_epoch2"] = C.emit_level_passed(1, "t")
p2, new2 = C.store_level_file(1, "level-1.zip", data=b"PK\x03\x04same-bytes"); r["file_new_2"] = new2
p3, new3 = C.store_level_file(1, "level-1.zip", data=b"PK\x03\x04same-bytes"); r["file_new_3"] = new3
r["fill2"] = C.note_contest(game_id="weather")                    # fills in game id for epoch 2
r["new_game"] = C.note_contest(slug="contest-42", game_id="birds", reason="game")  # boundary (game id)
r["d1_epoch3"] = C.emit_level_detected(1, "t")
r["arm_same_fresh"] = C.contest_running_epoch("contest-42")       # same contest, nothing passed: no boundary
C.emit_level_passed(1, "t")
r["arm_rerun"] = C.contest_running_epoch("contest-42")            # same slug but a level passed: a rerun
r["d1_epoch4"] = C.emit_level_detected(1, "t")
r["arm_other"] = C.contest_running_epoch("contest-43")            # another contest
r["arm_other_again"] = C.contest_running_epoch("contest-43")
# what deserves level.files + intake (live T9: a loose input after level.passed re-ran intake)
import io, zipfile
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("level-5/in_level-5_1-main.txt", "1 2 3\n" * 100)
    zf.writestr("level-5/level-5.pdf", "%PDF-1.4 x")
zp, _ = C.store_level_file(5, "level-5.zip", data=buf.getvalue())
loose, _ = C.store_level_file(5, "in_level-5_1-main.txt", data=("1 2 3\n" * 100).encode())
other, _ = C.store_level_file(5, "in_level-5_2-extra.txt", data=b"9 9 9\n" * 100)
r["af_zip"] = [p.name for p in C.announce_filter(5, [zp])]
r["af_loose"] = [p.name for p in C.announce_filter(5, [loose, other])]
r["passed1_new_contest"] = C.level_passed(1)
C.emit_level_passed(5, "t")
r["af_passed_first"] = [p.name for p in C.announce_filter(5, [other])]  # passed before its first intake
from harness import events as E
E.emit("level.ready", level=5)
r["af_passed"] = [p.name for p in C.announce_filter(5, [zp, other])]
r["af_forced"] = [p.name for p in C.announce_filter(5, [loose, other], force=True)]
r["passed5"] = C.level_passed(5) and C.level_done(5)
from harness import events
r["counts"] = {t: sum(1 for e in events.read(types=[t]) if e.get("level") == 1) for t in ("level.detected", "level.passed")}
print(json.dumps(r))
'''


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-epochs-"))
    env = dict(os.environ, CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"))
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    if out.returncode:
        print(out.stderr)
        return 1
    r = json.loads(out.stdout.strip().splitlines()[-1])
    checks = [
        ("level.detected once per level within a contest", r["d1"] and not r["d1_again"] and r["d2"]),
        ("next level appearing passes the previous one (once)", not r["p1_again"]),
        ("filling a missing game id is not a boundary", r["fill_game_id"] is False and r["same_again"] is False),
        ("new slug → new epoch, per-level state reset", r["new_slug"] and r["epoch1"] != r["epoch2"] and r["state_level_reset"] is None),
        ("second contest: level.detected 1 and level.passed 1 again", r["d1_epoch2"] and r["p1_epoch2"]),
        ("identical file from the earlier contest counts as new once", r["file_new_1"] and r["file_new_2"] and not r["file_new_3"]),
        ("new game id → new epoch", r["fill2"] is False and r["new_game"] and r["d1_epoch3"]),
        ("contest.running for the contest already entered (nothing passed) → same epoch", r["arm_same_fresh"] is False),
        ("contest.running after levels were passed (rerun, same slug) → new epoch", r["arm_rerun"] and r["d1_epoch4"]),
        ("contest.running for another slug → new epoch, once", r["arm_other"] and r["arm_other_again"] is False),
        ("totals: level.detected 1 ×4, level.passed 1 ×3", r["counts"] == {"level.detected": 4, "level.passed": 3}),
        ("level ZIP and new loose content → level.files", r["af_zip"] == ["level-5.zip"] and r["af_loose"] == ["in_level-5_2-extra.txt"]),
        ("loose file identical to a ZIP member → no level.files / intake", "in_level-5_1-main.txt" not in r["af_loose"]),
        ("passed before its first intake → that delivery still goes", r["af_passed_first"] == ["in_level-5_2-extra.txt"]),
        ("passed + level.ready → nothing announced; forced → new content only", r["passed5"] and r["af_passed"] == []
         and r["af_forced"] == ["in_level-5_2-extra.txt"]),
        ("a pass from an earlier contest does not count", r["passed1_new_contest"] is False),
    ]
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    ok = all(c for _, c in checks)
    print("ALL PASS" if ok else f"SOME FAILED {r}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
