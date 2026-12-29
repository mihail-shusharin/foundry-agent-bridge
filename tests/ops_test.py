"""Exercises every bridge operation against the sandbox world and reports pass/fail per check.

usage: ops_test.py <sandbox module dir> <output dir for screenshots>
"""
import json
import os
import sys
import time

MODULE_DIR, OUT_DIR = sys.argv[1], sys.argv[2]
os.environ["FVTT_BRIDGE_DIR"] = MODULE_DIR
sys.path.insert(0, os.path.join(MODULE_DIR, "tools"))
import fvtt  # noqa: E402

failures = []
passed = 0


def call(label, op, args=None, check=None, show=420):
    """Run one operation, print a compact line, and count it as passed or failed."""
    global passed
    result = bridge.call(op, args or {}, 60)
    ok = bool(result.get("ok"))
    detail = result.get("data") if ok else (result.get("error") or {}).get("message")
    verdict = ok
    if ok and check is not None:
        try:
            verdict = bool(check(result["data"]))
        except Exception as error:  # the check itself failed: report it
            verdict = False
            detail = f"check raised: {error}"
    if verdict:
        passed += 1
    else:
        failures.append(label)
    text = json.dumps(detail, ensure_ascii=False, default=str, separators=(",", ":"))
    print(f"[{'PASS' if verdict else 'FAIL'}] {label} ({result.get('ms', '?')} ms): {text[:show]}{'…' if len(text) > show else ''}", flush=True)
    return result.get("data") if ok else None


bridge, owns = fvtt.connect(25)
print(f"connected (own bridge: {owns})\n")
try:
    status = call("status", "status", check=lambda d: d["world"]["id"] == "bridge-test" and d["user"]["role"] == "gamemaster", show=200)

    # dnd5e 4 and later roll with (config, dialog, message) and open their roll dialog unless told not to; 3.x took fastForward.
    dnd_major = int(str(status["world"].get("systemVersion") or "0").split(".")[0] or 0)
    skill_roll = ([{"skill": "per"}, {"configure": False}, {"chatMessage": True, "rollMode": "gmroll"}] if dnd_major >= 4
                  else ["per", {"chatMessage": True, "rollMode": "gmroll", "fastForward": True}])

    help_data = call("help lists operations", "help", check=lambda d: len(d) >= 25, show=0)
    print("   operations:", ", ".join(o["op"] for o in help_data), "\n")

    # Make the run repeatable: clear whatever an earlier run left in the sandbox world.
    call("reset sandbox world", "eval", {"code": """
      const tavern = game.scenes.getName("Tavern");
      await Combat.deleteDocuments(game.combats.filter(c => c.scene?.id === tavern?.id).map(c => c.id));
      if ( tavern ) await tavern.delete();
      await Actor.deleteDocuments(game.actors.map(a => a.id));
      await JournalEntry.deleteDocuments(game.journal.map(j => j.id));
      await Macro.deleteDocuments(game.macros.map(m => m.id));
      await ChatMessage.deleteDocuments(game.messages.map(m => m.id));
      await game.scenes.active.update({name: "Tavern Ground Floor"}, {});
      return "cleared";
    """}, check=lambda d: d == "cleared")

    # ---- reading the world and compendiums ------------------------------------------------
    packs = call("find compendiums", "find", {"collection": "compendium"}, check=lambda d: d["total"] >= 10, show=160)
    fireballs = call("find spell in pack", "find", {"collection": "spells", "compendium": "dnd5e.spells", "name": "fireball"},
                     check=lambda d: d["matches"] >= 1)
    spell = call("get spell with fields", "get", {"compendium": "dnd5e.spells", "id": [r for r in fireballs["results"] if r["name"] == "Fireball"][0]["id"], "fields": ["name", "system.level", "system.damage"]},
                 check=lambda d: d["name"].lower().startswith("fireball"))
    heroes = call("find heroes in pack", "find", {"collection": "actors", "compendium": "dnd5e.heroes", "limit": 30}, check=lambda d: "Zanna (Gnome Wizard)" in [h["name"] for h in d["results"]], show=200)
    goblin_data = call("get monster from pack", "get", {"compendium": "dnd5e.monsters", "name": "Goblin", "embeds": False, "fields": ["name", "type", "system.attributes.hp", "system.attributes.ac", "prototypeToken.texture"]},
                       check=lambda d: d["type"] == "npc" and d["system"]["attributes"]["hp"]["max"] == 7)

    # ---- building a scene and cast --------------------------------------------------------
    tavern = call("create square-grid scene", "create", {"collection": "scenes", "data": {"name": "Tavern", "width": 2000, "height": 1500, "grid": {"type": 1, "size": 100, "distance": 5, "units": "ft"}, "backgroundColor": "#3a2a1a"}},
                  check=lambda d: len(d) == 1 and d[0]["name"] == "Tavern")
    call("activate scene", "activateScene", {"id": tavern[0]["id"]}, check=lambda d: d["viewed"] is True)
    time.sleep(1.5)                                                             # let the canvas finish drawing
    scene = call("getScene (open scene)", "getScene", check=lambda d: d["grid"]["cols"] == 20 and d["grid"]["rows"] == 15 and d["grid"]["typeName"] == "square", show=300)

    # generic path: read a compendium document, then create a world copy of it
    full = call("get full monster", "get", {"compendium": "dnd5e.monsters", "name": "Goblin"}, check=lambda d: "_id" in d and "items" in d, show=0)
    for key in ("_id", "folder", "sort"):
        full.pop(key, None)
    full["name"] = "Goblin Bruiser"
    bruiser = call("create actor from compendium data", "create", {"collection": "actors", "data": full}, check=lambda d: d[0]["name"] == "Goblin Bruiser" and d[0]["hp"]["max"] == 7)

    # eval path: import straight from the pack
    imported = call("eval import actors from pack", "eval", {"code": """
      const out = [];
      for (const [packName, name] of [["dnd5e.monsters", "Goblin"], ["dnd5e.heroes", "Zanna (Gnome Wizard)"]]) {
        const pack = game.packs.get(packName);
        const entry = pack.index.find(i => i.name === name);
        const doc = await pack.getDocument(entry._id);
        const data = doc.toObject(); delete data._id; delete data.folder; data.name = name;
        const [actor] = await Actor.createDocuments([data]);
        out.push({name: actor.name, id: actor.id, hp: actor.system.attributes.hp.value, ac: actor.system.attributes.ac.value, items: actor.items.size});
      }
      return out;
    """}, check=lambda d: len(d) == 2 and d[1]["name"] == "Zanna (Gnome Wizard)")

    # ---- tokens -----------------------------------------------------------------------------
    call("createToken Goblin at (5,4)", "createToken", {"actor": "Goblin", "x": 5, "y": 4, "disposition": "hostile"}, check=lambda d: d["x"] == 5 and d["y"] == 4 and d["hp"]["max"] == 7)
    call("createToken Zanna (Gnome Wizard) at (2,2)", "createToken", {"actor": "Zanna (Gnome Wizard)", "x": 2, "y": 2, "disposition": "friendly"}, check=lambda d: d["x"] == 2 and d["y"] == 2 and d["disposition"] == "friendly")
    call("createToken Bruiser at (6,4)", "createToken", {"actor": "Goblin Bruiser", "name": "Goblin Bruiser", "x": 6, "y": 4, "disposition": "hostile", "hidden": True}, check=lambda d: d["hidden"] is True)
    tokens = call("tokens on the scene", "getScene", check=lambda d: sorted(t["name"] for t in d["tokens"]) == ["Goblin", "Goblin Bruiser", "Zanna"], show=0)
    for token in tokens["tokens"]:
        print(f"      {token['name']:<15} at ({token['x']},{token['y']})  hp {token.get('hp')}  ac {token.get('ac')}  {token['disposition']}{'  hidden' if token['hidden'] else ''}")
    print()
    call("moveToken to (12,7)", "moveToken", {"token": "Goblin", "x": 12, "y": 7}, check=lambda d: d["x"] == 12 and d["y"] == 7)
    call("moveToken by dx/dy", "moveToken", {"token": "Goblin", "dx": 1, "dy": -1, "elevation": 10}, check=lambda d: d["x"] == 13 and d["y"] == 6 and d["elevation"] == 10)
    call("moveToken clamps to scene", "moveToken", {"token": "Goblin", "x": 99, "y": -4}, check=lambda d: d["x"] == 19 and d["y"] == 0)
    call("moveToken on another scene (square arithmetic)", "moveToken", {"token": "Zanna (Gnome Wizard)", "scene": "Tavern", "x": 3, "y": 9}, check=lambda d: d["x"] == 3 and d["y"] == 9)
    call("update actor hp by dotted path", "update", {"collection": "actors", "name": "Zanna (Gnome Wizard)", "changes": {"system.attributes.hp.value": 3}}, check=lambda d: d["hp"]["value"] == 3)
    call("hp change shows on token", "getScene", check=lambda d: [t for t in d["tokens"] if t["name"] == "Zanna"][0]["hp"]["value"] == 3, show=0)

    # ---- chat, rolls ------------------------------------------------------------------------
    before = status["counts"]["chat"]
    call("sendChat as GM", "sendChat", {"content": "The innkeeper waves you over to a corner table."}, check=lambda d: d["alias"] == "Gamemaster" and d["type"] == "ic")
    call("sendChat as actor", "sendChat", {"content": "I'll take the room upstairs.", "speaker": {"actor": "Zanna (Gnome Wizard)"}}, check=lambda d: d["alias"] == "Zanna (Gnome Wizard)")
    call("sendChat as token name", "sendChat", {"content": "*nudges the goblin*", "speaker": {"actor": "Goblin"}, "type": "emote"}, check=lambda d: d["alias"] == "Goblin" and d["type"] == "emote")
    call("sendChat ooc + html-escaped", "sendChat", {"content": "5 < 6 & 7 > 2\nsecond line", "type": "ooc"}, check=lambda d: d["type"] == "ooc" and "5 < 6 & 7 > 2" in d["content"] and "second line" in d["content"])
    call("sendChat whisper to gm", "sendChat", {"content": "The chest is trapped.", "whisper": ["gm"]}, check=lambda d: d["whisper"] == ["Gamemaster"])
    call("roll posted to chat", "roll", {"formula": "1d20+5", "flavor": "Persuasion check", "speaker": {"actor": "Zanna (Gnome Wizard)"}}, check=lambda d: d["dice"][0]["results"] == [d["dice"][0]["results"][0]] and d["messageId"], show=260)
    call("roll with advantage, not posted", "roll", {"formula": "1d20+3", "mode": "adv", "sendToChat": False}, check=lambda d: len(d["dice"][0]["results"]) == 2 and d["total"] >= 4, show=200)
    call("roll with disadvantage", "roll", {"formula": "1d20+3", "mode": "dis", "sendToChat": False}, check=lambda d: len(d["dice"][0]["results"]) == 2)
    call("roll damage, gm-only", "roll", {"formula": "2d6+3", "flavor": "Greatsword damage", "rollMode": "gmroll"}, check=lambda d: d["total"] >= 5)
    call("roll formula with keep-highest", "roll", {"formula": "4d6dl1", "sendToChat": False}, check=lambda d: len(d["dice"][0]["results"]) == 4)
    log = call("getChatLog", "getChatLog", {"limit": 20}, check=lambda d: len(d) >= 6 and any(m["rolls"] for m in d), show=0)
    for message in log[-4:]:
        rolls = " ".join(f"{r['formula']} -> {r['total']}" for r in message["rolls"])
        print(f"      [{message['type']}] {message['alias']}: {message['content'][:50]!r} {('| ' + message['flavor']) if message.get('flavor') else ''} {rolls}")
    print()

    # ---- drawing on the map ----------------------------------------------------------------
    call("draw rectangle", "draw", {"shape": "rect", "x": 3, "y": 4, "w": 2, "h": 2, "stroke": "#ff0000", "fill": "#ff0000", "fillAlpha": 0.25}, check=lambda d: d["shape"] == "r")
    call("draw ellipse", "draw", {"shape": "ellipse", "x": 9, "y": 2, "w": 3, "h": 2, "stroke": "#00aaff", "fillAlpha": 0.15}, check=lambda d: d["shape"] == "e")
    call("draw polygon", "draw", {"shape": "polygon", "points": [[15, 10], [18, 11], [17, 14], [14, 13]], "stroke": "#ffff00"}, check=lambda d: d["shape"] == "p")
    call("draw line", "draw", {"shape": "line", "points": [[2, 12], [8, 12]], "stroke": "#ff00ff", "strokeWidth": 6}, check=lambda d: d["shape"] == "p")
    call("draw text label", "draw", {"shape": "text", "x": 12, "y": 5, "text": "Goblin ambush!", "color": "#ffcc00", "fontSize": 48}, check=lambda d: d["shape"] == "r")
    call("createTile", "createTile", {"src": "icons/svg/target.svg", "x": 10, "y": 8}, check=lambda d: d["w"] == 100 and d["h"] == 100)   # one cell of the 100 px grid
    call("createNote", "createNote", {"x": 17, "y": 2, "text": "A loose flagstone hides a tunnel to the cellar."}, check=lambda d: d["x"] == 1700 and d["y"] == 200)
    call("create ambient light", "create", {"collection": "lights", "parent": {"collection": "scenes", "name": "Tavern"}, "data": {"x": 1000, "y": 800, "config": {"dim": 30, "bright": 15, "color": "#ffaa55", "alpha": 0.8}}},
         check=lambda d: len(d) == 1)
    call("create wall", "create", {"collection": "walls", "parent": {"collection": "scenes", "name": "Tavern"}, "data": {"c": [0, 0, 2000, 0], "move": 20, "sight": 20, "sound": 20, "light": 20}}, check=lambda d: len(d) == 1)
    scene = call("getScene with walls, without tokens", "getScene", {"tokens": False, "walls": True}, check=lambda d: len(d["walls"]) == 1 and len(d["lights"]) == 1 and len(d["drawings"]) == 5 and len(d["tiles"]) == 1 and len(d["notes"]) == 1, show=200)

    # ---- journal and macro -----------------------------------------------------------------
    journal = call("create journal entry", "create", {"collection": "journal", "data": {"name": "Session Notes", "pages": [{"name": "Night 1", "text": {"content": "The party met the innkeeper.", "format": 1}}]}}, check=lambda d: d[0]["name"] == "Session Notes")
    pages = call("create page inside journal", "create", {"collection": "pages", "parent": {"collection": "journal", "name": "Session Notes"}, "data": {"name": "Night 2", "text": {"content": "Goblins!", "format": 1}}}, check=lambda d: d[0]["name"] == "Night 2")
    call("read journal page", "get", {"collection": "pages", "parent": {"collection": "journal", "name": "Session Notes"}, "name": "Night 2", "fields": ["name", "text"]}, check=lambda d: "Goblins" in d["text"]["content"])
    macro = call("create script macro", "create", {"collection": "macros", "data": {"name": "Zanna (Gnome Wizard) Armour Class", "type": "script", "command": "const kyra = game.actors.getName('Zanna (Gnome Wizard)'); return kyra.system.attributes.ac.value;"}}, check=lambda d: d[0]["name"] == "Zanna (Gnome Wizard) Armour Class")

    # ---- combat ----------------------------------------------------------------------------
    combat = call("combat create", "combat", {"op": "create"}, check=lambda d: d["started"] is False and d["active"] is True)
    call("combat add goblin", "combat", {"op": "add", "token": "Goblin"}, check=lambda d: d["highlight"] is not None)
    call("combat add Zanna (Gnome Wizard) by actor", "combat", {"op": "add", "actor": "Zanna (Gnome Wizard)"}, check=lambda d: any(c["name"].startswith("Zanna") for c in d["combatants"]))
    call("combat set initiative", "combat", {"op": "set", "token": "Goblin", "initiative": 15}, check=lambda d: [c for c in d["combatants"] if c["name"] == "Goblin"][0]["initiative"] == 15)
    call("combat set initiative 2", "combat", {"op": "set", "token": "Zanna (Gnome Wizard)", "initiative": 12})
    call("combat start", "combat", {"op": "start"}, check=lambda d: d["started"] is True and d["round"] == 1 and d["current"] == "Goblin", show=420)
    call("combat next turn", "combat", {"op": "next"}, check=lambda d: d["current"].startswith("Zanna"))
    call("combat next round", "combat", {"op": "nextround"}, check=lambda d: d["round"] == 2 and d["current"] == "Goblin")
    call("combat mark defeated", "combat", {"op": "set", "token": "Goblin", "defeated": True}, check=lambda d: [c for c in d["combatants"] if c["name"] == "Goblin"][0]["defeated"] is True)
    call("getCombat", "getCombat", check=lambda d: d["round"] == 2)
    call("runMacro returns the macro's value", "runMacro", {"name": "Zanna (Gnome Wizard) Armour Class"}, check=lambda d: isinstance(d, (int, float)) and d >= 10)

    # ---- system-specific call ----------------------------------------------------------------
    call("call dnd5e rollSkill", "call", {"target": {"collection": "actors", "name": "Zanna (Gnome Wizard)"}, "method": "rollSkill", "args": skill_roll},
         check=lambda d: (isinstance(d, dict) and "total" in d) or (isinstance(d, list) and d and "total" in d[0]), show=300)   # 3.x returns a roll, 5.x a list of rolls
    call("call actor.applyDamage", "call", {"target": {"collection": "actors", "name": "Goblin"}, "method": "applyDamage", "args": [3]}, check=lambda d: True, show=120)
    call("hp after damage", "getScene", check=lambda d: [t for t in d["tokens"] if t["name"] == "Goblin"][0]["hp"]["value"] == 4, show=0)

    # ---- view, pause, notify ------------------------------------------------------------------
    call("nav centre on (10,7) zoom 1", "nav", {"x": 10, "y": 7, "zoom": 1}, check=lambda d: d["zoom"] == 1 and d["centre"]["x"] == 10 and d["centre"]["y"] == 7)
    call("unpause", "pause", {"paused": False}, check=lambda d: d["paused"] is False)
    call("pause", "pause", {"paused": True}, check=lambda d: d["paused"] is True)
    call("notify the GM", "notify", {"message": "Foundry Agent Bridge: operation test finished."}, check=lambda d: d["shown"] is True)

    # ---- events -------------------------------------------------------------------------------
    events = call("getEvents since 0", "getEvents", {"limit": 2000}, check=lambda d: d["lastSeq"] >= 30, show=0)
    kinds = {}
    for event in events["events"]:
        kinds.setdefault(event["kind"], set()).add(event["event"])
    print("   recorded event kinds:", json.dumps({k: sorted(v) for k, v in sorted(kinds.items())}, separators=(",", ":")))
    token_moves = [e for e in events["events"] if e["kind"] == "token" and e["event"] == "update"]
    print(f"   token update events: {len(token_moves)}; example: {json.dumps({k: token_moves[0][k] for k in ('seq', 'kind', 'event', 'name', 'x', 'y', 'scene', 'change')}, separators=(',', ':')) if token_moves else None}")
    chats = [e for e in events["events"] if e["kind"] == "chatmessage" and e["event"] == "create"]
    print(f"   chat create events: {len(chats)}; example: {json.dumps({k: chats[0][k] for k in ('seq', 'kind', 'chat')}, ensure_ascii=False, separators=(',', ':'))[:260] if chats else None}")
    combat_events = [e for e in events["events"] if e["kind"] == "combat" and e["event"] != "update"]
    print(f"   combat tracker events: {len(combat_events)}; {[e['event'] for e in combat_events]}\n")

    # a command's result carries the event sequence at that moment: everything after it is new
    seq_now = bridge.call("status")["data"]["events"]["lastSeq"]
    bridge.call("moveToken", {"token": "Zanna (Gnome Wizard)", "dx": 0, "dy": 1})
    newer = bridge.call("getEvents", {"since": seq_now})["data"]["events"]
    verdict = any(e["kind"] == "token" and e["name"] == "Zanna" for e in newer)
    (failures.append("events after a command seq") if not verdict else None)
    passed += 1 if verdict else 0
    print(f"[{'PASS' if verdict else 'FAIL'}] events after a command seq: {json.dumps([{k: e[k] for k in ('seq', 'kind', 'event', 'name')} for e in newer], separators=(',', ':'))}")

    # ---- screenshot ----------------------------------------------------------------------------
    shot = call("screenshot", "screenshot", {"width": 1000}, check=lambda d: d["image"].startswith("data:image/jpeg;base64,"), show=0)
    target = os.path.join(OUT_DIR, "sandbox-shot.jpg")
    with open(target, "wb") as handle:
        import base64
        handle.write(base64.b64decode(shot["image"].partition(",")[2]))
    print(f"[PASS] screenshot saved: {target} ({shot['width']}x{shot['height']}, {os.path.getsize(target)} bytes)\n")
    passed += 1

    # ---- errors come back as messages instead of hanging ----------------------------------------
    for label, op, args in [
        ("error: missing document", "get", {"collection": "actors", "name": "Nobody Here"}),
        ("error: unknown collection", "find", {"collection": "dragons"}),
        ("error: unknown operation", "nosuchop", {}),
        ("error: eval throws", "eval", {"code": "throw new Error('boom from eval')"}),
        ("error: bad draw shape", "draw", {"shape": "spiral"}),
    ]:
        result = bridge.call(op, args)
        message = (result.get("error") or {}).get("message")
        verdict = (not result.get("ok")) and bool(message)
        passed += 1 if verdict else 0
        if not verdict:
            failures.append(label)
        print(f"[{'PASS' if verdict else 'FAIL'}] {label}: {message}")

    # ---- large results are trimmed ----------------------------------------------------------------
    big_text = bridge.call("eval", {"code": "return 'x'.repeat(600000);"})
    verdict = big_text.get("ok") and isinstance(big_text.get("data"), str) and big_text["data"].endswith("chars]") and len(big_text["data"]) < 21000
    print(f"[{'PASS' if verdict else 'FAIL'}] long strings are cut to ~20k characters with a marker: length={len(big_text.get('data') or '')}")
    passed += 1 if verdict else 0
    failures += [] if verdict else ["string cap"]
    big = bridge.call("eval", {"code": "return Object.fromEntries(Array.from({length: 60}, (_, i) => ['k' + i, 'x'.repeat(20000)]));"})
    verdict = bool(big.get("ok")) and bool((big.get("data") or {}).get("truncated")) if isinstance(big.get("data"), dict) else False
    print(f"[{'PASS' if verdict else 'FAIL'}] oversized result is replaced by a truncated preview: {json.dumps({k: (big.get('data') or {}).get(k) for k in ('truncated', 'bytes', 'limit')})}")
    passed += 1 if verdict else 0
    failures += [] if verdict else ["truncation"]

    # ---- cleanup with delete ----------------------------------------------------------------------
    call("delete drawing", "delete", {"collection": "drawings", "parent": {"collection": "scenes", "name": "Tavern"}, "name": "Goblin ambush!"}, check=lambda d: d["deleted"] is True)
    call("delete actor", "delete", {"collection": "actors", "name": "Goblin Bruiser"}, check=lambda d: d["deleted"] is True)
    call("eval", "eval", {"code": "return {actors: game.actors.map(a => a.name), scenes: game.scenes.map(s => s.name), version: game.version, module: game.modules.get('foundry-agent-bridge').active};"})
finally:
    if owns:
        bridge.stop()

print(f"\n{passed} checks passed, {len(failures)} failed")
if failures:
    print("FAILED:", ", ".join(failures))
sys.exit(1 if failures else 0)
