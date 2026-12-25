"""Back-to-back token moves inside one bridge session, to catch stale-position races."""
import json
import os
import sys

os.environ["FVTT_BRIDGE_DIR"] = sys.argv[1]
sys.path.insert(0, os.path.join(sys.argv[1], "tools"))
import fvtt  # noqa: E402

bridge, owns = fvtt.connect(25)
try:
    bad = 0
    for attempt in range(int(sys.argv[2]) if len(sys.argv) > 2 else 6):
        row = []
        expected = [(5, 4), (6, 3), (19, 0)]
        steps = [
            ("to (5,4)", {"token": "Goblin", "x": 5, "y": 4}),
            ("dx+1 dy-1", {"token": "Goblin", "dx": 1, "dy": -1, "elevation": 10}),
            ("clamp", {"token": "Goblin", "x": 99, "y": -4}),
        ]
        for label, args in steps:
            result = bridge.call("moveToken", args)
            data = result.get("data") or {}
            row.append(f"{label}=({data.get('x')},{data.get('y')}) e{data.get('elevation')} {result.get('ms')}ms")
        ok = all(f"({x},{y})" in row[i] for i, (x, y) in enumerate(expected))
        bad += 0 if ok else 1
        print(("ok   " if ok else "BAD  ") + " | ".join(row), flush=True)
    final = bridge.call("getScene", {"lights": False, "notes": False, "drawings": False, "tiles": False})
    goblin = [t for t in final["data"]["tokens"] if t["name"] == "Goblin"][0]
    print("final on scene:", (goblin["x"], goblin["y"]), "elevation", goblin["elevation"], "| bad rounds:", bad)
finally:
    if owns:
        bridge.stop()
