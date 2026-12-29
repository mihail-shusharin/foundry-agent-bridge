"""Covers the combat actions the operations test leaves out: rolling initiative, end, prev, prevround,
remove, activate, delete, and the error path.

usage: combat_test.py <sandbox module dir>
"""
import json
import os
import sys
import time

os.environ["FVTT_BRIDGE_DIR"] = sys.argv[1]
sys.path.insert(0, os.path.join(sys.argv[1], "tools"))
import fvtt  # noqa: E402

bridge, owns = fvtt.connect(25)
passed = failed = 0


def call(label, op, args, check=lambda d: True, show=220):
    global passed, failed
    started = time.perf_counter()
    result = bridge.call(op, args, 60)
    ms = round((time.perf_counter() - started) * 1000)
    ok = bool(result.get("ok"))
    data = result.get("data")
    if ok:
        try:
            ok = bool(check(data))
        except Exception as exc:  # a broken check is a failed check
            ok = False
            result = {"error": {"message": f"the check raised {exc!r} for {json.dumps(data, default=str)[:300]}"}}
    passed += 1 if ok else 0
    failed += 0 if ok else 1
    shown = json.dumps(data, ensure_ascii=False, default=str)[:show] if ok else (result.get("error") or {}).get("message")
    print(f"[{'PASS' if ok else 'FAIL'}] {label} ({ms} ms): {shown}", flush=True)
    return data if ok else None


def fighter(data, name):
    return next(c for c in data["combatants"] if c["name"] == name)


try:
    # ---- fixture: the Tavern scene with a Goblin and a Zanna token, no combats ------------ #
    call("fixture", "eval", {"code": """
      const tavern = game.scenes.getName("Tavern");
      if ( !tavern ) return "no Tavern scene";
      await Combat.deleteDocuments(game.combats.map(c => c.id));
      if ( !tavern.tokens.find(t => t.name === "Goblin") ) {
        const goblin = game.actors.find(a => a.name === "Goblin");
        await tavern.createEmbeddedDocuments("Token", [{name: "Goblin", actorId: goblin?.id ?? null, x: 500, y: 400,
          img: goblin?.img ?? "icons/svg/mystery-man.svg", disposition: -1}]);
      }
      return "ready";
    """}, check=lambda d: d == "ready")

    first = call("create", "combat", {"op": "create", "scene": "Tavern"}, lambda d: d["started"] is False)
    call("add Goblin", "combat", {"op": "add", "token": "Goblin"}, lambda d: len(d["combatants"]) == 1)
    call("add Zanna by actor", "combat", {"op": "add", "actor": "Zanna (Gnome Wizard)"}, lambda d: len(d["combatants"]) == 2)

    # ---- initiative: roll for everybody, reroll one with a formula, set one by value --------- #
    call("roll initiative for all", "combat", {"op": "initiative"},
         lambda d: all(c.get("initiative") is not None for c in d["combatants"]))
    # dnd5e replaces any formula handed to it with the actor's own initiative roll (3.x and 5.x alike),
    # so only the fact that one combatant was rerolled can be checked here
    call("roll initiative with a formula", "combat", {"op": "initiative", "token": "Goblin", "formula": "1d20+5"},
         lambda d: isinstance(fighter(d, "Goblin").get("initiative"), (int, float)))
    rolled = bridge.call("combat", {"op": "initiative"})
    ok = not rolled.get("ok") and "already has an initiative" in (rolled.get("error") or {}).get("message", "")
    passed += 1 if ok else 0
    failed += 0 if ok else 1
    print(f"[{'PASS' if ok else 'FAIL'}] nothing left to roll reports why")
    call("initiative value sets it", "combat", {"op": "initiative", "token": "Goblin", "initiative": 12},
         lambda d: fighter(d, "Goblin")["initiative"] == 12)
    call("set initiative and hidden", "combat", {"op": "set", "token": "Zanna", "initiative": 20, "hidden": True},
         lambda d: fighter(d, "Zanna")["initiative"] == 20 and fighter(d, "Zanna")["hidden"] is True)

    # ---- turn order ----------------------------------------------------------------------- #
    call("start", "combat", {"op": "start"}, lambda d: d["started"] is True and d["round"] == 1)
    call("next", "combat", {"op": "next"}, lambda d: d["turn"] == 1 and d["current"] == "Goblin")
    call("prev", "combat", {"op": "prev"}, lambda d: d["turn"] == 0 and d["current"] == "Zanna")
    call("nextround", "combat", {"op": "nextround"}, lambda d: d["round"] == 2)
    call("prevround", "combat", {"op": "prevround"}, lambda d: d["round"] == 1)
    call("mark defeated", "combat", {"op": "set", "token": "Zanna", "defeated": True},
         lambda d: fighter(d, "Zanna")["defeated"] is True)

    # ---- more than one combat ------------------------------------------------------------- #
    second = call("create a second combat", "combat", {"op": "create", "scene": "Tavern"}, lambda d: d["id"] != first["id"])
    call("the newest combat is active", "status", {}, lambda d: d["combat"]["id"] == second["id"], show=0)
    call("activate the first", "combat", {"op": "activate", "combat": first["id"]}, lambda d: d["id"] == first["id"])
    call("status sees the first as active", "status", {}, lambda d: d["combat"]["id"] == first["id"], show=0)
    call("remove Zanna", "combat", {"op": "remove", "token": "Zanna"}, lambda d: len(d["combatants"]) == 1)

    # ---- end and delete ------------------------------------------------------------------- #
    call("end", "combat", {"op": "end"}, lambda d: d["started"] is False and d["round"] == 0 and d["turn"] is None)
    call("delete", "combat", {"op": "delete"}, lambda d: d.get("deleted") is True)
    call("delete the other", "combat", {"op": "delete", "combat": second["id"]}, lambda d: d.get("deleted") is True)
    call("no combat left", "status", {}, lambda d: d["combat"] is None, show=0)

    # ---- errors explain themselves --------------------------------------------------------- #
    call("fixture: a combat for the add errors", "combat", {"op": "create", "scene": "Tavern"}, lambda d: bool(d["id"]), show=0)
    for label, args, needle in [
        ("unknown action", {"op": "sideways"}, "unknown combat op"),
        ("add without token or actor", {"op": "add"}, "token or actor"),
        ("add a token that is not on the scene", {"op": "add", "token": "Nobody"}, "Token not found"),
    ]:
        result = bridge.call("combat", args)
        message = (result.get("error") or {}).get("message", "")
        ok = not result.get("ok") and needle.lower() in message.lower()
        passed += 1 if ok else 0
        failed += 0 if ok else 1
        print(f"[{'PASS' if ok else 'FAIL'}] {label}: {message[:160]}")
    call("cleanup", "combat", {"op": "delete"}, lambda d: d.get("deleted") is True, show=0)
finally:
    if owns:
        bridge.stop()

print(f"\n{passed} checks passed, {failed} failed")
sys.exit(1 if failed else 0)
