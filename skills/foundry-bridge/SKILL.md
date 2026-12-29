---
name: foundry-bridge
description: "Use when the user wants you to read or change a live Foundry VTT world in real time: see the scene and tokens, move tokens, post chat, roll dice, run combat, read or edit actors, items and journal entries, take a screenshot, or react to what players do. Goes through the installed Foundry Agent Bridge module."
---

# Foundry Agent Bridge

A module inside the Gamemaster's game page ("Foundry Agent Bridge") and a command-line tool on this
machine. Together they let you read and change the live world while the game is running. Nothing
leaves the machine; only a GM page can be driven.

- The tool is `tools/fvtt.py` in the module folder (the folder that holds `module.json`). Below it
  is written `fvtt.py`; run it as `python <module folder>/tools/fvtt.py`, or from Foundry's user data
  folder as `python Data/modules/foundry-agent-bridge/tools/fvtt.py`.
- If MCP tools named `foundry_*` are available, prefer them: the connection stays open and calls
  answer in milliseconds. Otherwise use the command line below.

## Start here

```
python <module folder>/tools/fvtt.py status
```

- **Exit 0**: connected. `scene` is the scene open on the GM's canvas (`null` = none open) and `core` is
  the Foundry version the world runs on.
- **Exit 2**: no GM client answered. Check with `doctor`, then tell the user what it says. The usual
  causes: no world is open, they are not signed in as Gamemaster, or the module is not ticked for
  that world (Game Settings → Manage Modules → Foundry Agent Bridge → Save → Yes). You cannot fix
  these yourself: ask the user.
- Output is JSON on stdout, errors are JSON on stderr. If the tool is not run from the module folder
  or Foundry's user data folder, pass `--dir <module folder>`.
- Exit codes: 1 operation failed, 3 timed out, 4 `wait` saw nothing.

## Everyday commands

```
F=python <module folder>/tools/fvtt.py
$F tokens                      # name, grid x/y, elevation, hp, ac of every token on the open scene
$F scene --no-drawings --no-tiles --no-lights --no-notes
$F move "Goblin" 7 3           # to column 7, row 3
$F move "Goblin" -1 -2 --by    # one column left, two rows up
$F chat "The door creaks open." --as "Zanna (Gnome Wizard)"
$F chat "brb" --ooc            # or --whisper gm
$F roll "1d20+5" --flavor Persuasion --as "Zanna (Gnome Wizard)"     # --adv / --dis / --mode gmroll
$F find actors goblin          # also: items, scenes, journal, macros, compendium
$F get actors "Goblin" --fields name,system.attributes.hp
$F get spells Fireball --pack dnd5e.spells --fields name,system.level
$F combat --op create --scene Tavern   # then: --op add --token Goblin | --op initiative | --op start | --op next | --op end
$F draw rect --x 3 --y 4 --w 2 --h 2 --stroke "#ff0000"
$F screenshot shot.jpg          # what the GM sees
$F wait --for chat,roll --timeout 120  # block until something happens
$F events --since 0 --kinds chatmessage --limit 5
$F call <operation> '{json}'    # any operation: $F help
$F eval 'return game.actors.map(a => a.name);'   # JavaScript in the GM page; await works
```

MCP equivalents: `foundry_status`, `foundry_get_scene`, `foundry_move_token`, `foundry_send_chat`,
`foundry_roll`, `foundry_find`, `foundry_get`, `foundry_combat`, `foundry_screenshot`, …
`foundry_wait_event` returns `[]` when nothing happened within `timeout` (default 25 s): call again.
The full list is in `docs/MCP.md`, or `python <module folder>/tools/fvtt.py tools`.

## Rules of the road

- **It is live.** Everything is visible to everyone at the table the moment you do it. Read freely.
  Before changing things nobody asked for — moving a player's token, deleting anything, pausing the
  game, ending a combat, whispering as someone else — make sure the user asked for it.
- **Grid positions are `x` = column, `y` = row, 0-based.** On Foundry 11 a hex scene must be the open
  one on the GM's canvas, or pass `units: "pixels"`; on Foundry 14 any scene works.
- Names are accepted where an id is expected (exact, then case-insensitive, then a unique substring).
  A name that matches several documents is an error: use the id from `find`.
- Token positions and elevation are the **destination**. `moveToken` returns the final cell.
- System rules (dnd5e skill checks, midi-qol, …) are not wrapped, and their signatures change with the
  system's version. dnd5e 3: `call` on an actor with method `rollSkill` and args `["per", {…}]`; dnd5e 4
  and later: args `[{"skill": "per"}, {"configure": false}]`. Or use `eval`.
- Never call anything in `eval` that opens a dialog (`combat.endCombat()`, scene configuration,
  `Dialog.prompt`, a dnd5e roll without `{configure: false}`): it waits for a click that never comes and
  the call times out. Use the module's operations instead (`combat --op end`).
- Results are trimmed: long strings at 20 000 characters, results over 512 KB become a preview.
  Ask for what you need with `fields` / `omit` on `get`, `limit` on `find`.
- Deleting the scene that is open on the GM's canvas leaves no scene open: `status.scene` is `null`.
  Open one with `call activateScene -d name=<scene>`.

## Reacting in real time

- `status.events.lastSeq` is the current event number. `events --since <n>` shows what happened after.
- `wait --for <list>` blocks until a matching event: `chat, roll, token, actor, item, journal, combat,
  scene, user, game`, or a document kind such as `chatmessage`.
- While the Foundry window is hidden or covered, animations pause (`nav` reports `settled: false`,
  a screenshot shows a frozen frame). Positions, chat and rolls are still exact.
