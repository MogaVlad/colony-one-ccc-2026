"""Network-outage rules, no browser: error classification, backoff schedule, net.down/net.up once per incident,
"already accepted" (identical bytes judged correct, or passed on the platform with our last upload = these bytes).

  .venv/bin/python -m harness.bridge.tests.test_net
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
import json
from pathlib import Path
from harness.bridge import common as C, net
from harness import events
r = {}
r["net_errors"] = [net.is_network_error(x) for x in (
    "TypeError: Failed to fetch", "net::ERR_CONNECTION_REFUSED at http://x/", "net::ERR_NAME_NOT_RESOLVED",
    "net::ERR_INTERNET_DISCONNECTED", "page.goto: Timeout 20000ms exceeded.", "503 text/html 'Service Unavailable'",
    "chrome-error://chromewebdata/")]
r["not_net"] = [net.is_network_error(x) for x in (
    "401 {\"error\":\"bad credentials\"}", "contestant-info → 403", "no game-like iframe", "net::ERR_ABORTED",
    "net::ERR_BLOCKED_BY_CLIENT", "500 application/json '{}'", "")]
r["backoff"] = [net.backoff_s(i) for i in range(6)]
C.note_contest(slug="s1", reason="t")
r["down1"] = net.mark_down("probe failed"); r["down2"] = net.mark_down("again")
r["is_down"] = net.is_down()
r["up1"] = net.mark_up("probe 3") is not None; r["up2"] = net.mark_up("again")
r["net_events"] = [e["type"] for e in events.read(types=["net.down", "net.up"])]
d = C.level_dir(1) / "out"; d.mkdir(parents=True)
a, b, c = d / "a.txt", d / "b.txt", d / "c.txt"
a.write_text("1 2 3\n"); b.write_text("4 5 6\n"); c.write_text("7 8 9\n")
C.record_verdict(1, "1-a", {"evaluation": {"isCorrect": True}}, file="a", sha=C.file_sha256(a))
r["acc_same"] = C.already_accepted(1, "1-a", a)
a2 = d / "a2.txt"; a2.write_text("1 2 3 better\n")
r["acc_changed"] = C.already_accepted(1, "1-a", a2)
C.record_verdict(1, "2-b", {"evaluation": {"isCorrect": False}}, file="b", sha=C.file_sha256(b))
r["acc_wrong"] = C.already_accepted(1, "2-b", b)
# outage: 3-c uploaded, verdict lost; contestant-info later lists 3-c as passed
events.emit("submit.sent", level=1, file="c", file_id="3-c", via="ui", sha256=C.file_sha256(c))
r["acc_before_platform"] = C.already_accepted(1, "3-c", c)
C.apply_score({"score": {"gameScore": {"level": 1}, "state": {"level1": {"passedFiles": {"1-a": 1, "2-b": None, "3-c": 2}}}}}, "t")
r["acc_platform"] = C.already_accepted(1, "3-c", c)
r["acc_platform_other_bytes"] = C.already_accepted(1, "3-c", b)
r["platform_passed"] = C.load_state().get("platform_passed")
C.note_contest(slug="s2", reason="t")  # next contest: nothing is accepted any more
r["acc_new_contest"] = C.already_accepted(1, "1-a", a)
print(json.dumps(r))
'''


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="ccc-net-"))
    env = dict(os.environ, CCC_RUN_DIR=str(tmp / "run"), CCC_LEVELS_DIR=str(tmp / "levels"))
    env.pop("CCC_BRIDGE_NET_BACKOFF", None)
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    if out.returncode:
        print(out.stderr)
        return 1
    r = json.loads(out.stdout.strip().splitlines()[-1])
    checks = [
        ("network errors recognised (fetch, refused, DNS, offline, timeout, 503, error page)", all(r["net_errors"])),
        ("not network: 401/403, missing iframe, aborted, blocked, 500, empty", not any(r["not_net"])),
        ("backoff 15 → 30 → 60, then every 60 s", r["backoff"] == [15, 30, 60, 60, 60, 60]),
        ("net.down once per incident, net.up once", r["down1"] and not r["down2"] and r["is_down"] and r["up1"]
         and r["up2"] is None and r["net_events"] == ["net.down", "net.up"]),
        ("identical bytes judged correct → already accepted", bool(r["acc_same"])),
        ("changed content for an accepted file → submitted (may score better)", r["acc_changed"] is None),
        ("a wrong verdict never blocks a resubmit", r["acc_wrong"] is None),
        ("verdict lost in an outage: not skipped before the platform confirms", r["acc_before_platform"] is None),
        ("platform passedFiles + our last upload = these bytes → already accepted", bool(r["acc_platform"])
         and r["platform_passed"] == {"1": ["1-a", "3-c"]}),
        ("platform passed but other bytes → submitted", r["acc_platform_other_bytes"] is None),
        ("a new contest epoch forgets accepted files", r["acc_new_contest"] is None),
    ]
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}")
    ok = all(c for _, c in checks)
    print("ALL PASS" if ok else f"SOME FAILED {r}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
