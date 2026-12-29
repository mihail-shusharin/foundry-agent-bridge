# Foundry Agent Bridge

A Foundry VTT module plus a small command-line tool that let an AI agent (such as ZCode) read and
change a **live world in real time**, through the Gamemaster's own client.

- No server, account or cloud service. Nothing leaves the machine.
- Only a Gamemaster client can be driven, and only by a program running on the same machine.
- Works while the Foundry window is in the background or covered.
- Plain JavaScript on the Foundry side, plain Python 3 (standard library only) on the agent side.
- One module for Foundry VTT 11 and 14: the same folder serves both installations.

Verified with Foundry VTT **11.315** (dnd5e 3.1.1) and **14.366** (dnd5e 5.3.3). Foundry 12 and 13 should work
but were not tested, and neither were other systems. Licensed under the [MIT License](LICENSE).

---

## Install

**Requirements:** Foundry VTT 11 or 14 (the manifest admits 11 through 14), and Python 3.8+ (tested with
3.12) on the same computer as the Gamemaster's browser. No packages to install, no Node.

**From inside Foundry** — Game Settings → Manage Modules → **Install Module** → paste this into
*Manifest URL* at the bottom → **Install**:

```
https://github.com/mihail-shusharin/foundry-agent-bridge/releases/latest/download/module.json
```

**By hand** — download the zip from the [releases](https://github.com/mihail-shusharin/foundry-agent-bridge/releases)
page and extract it into `Data/modules/foundry-agent-bridge/`, so that `module.json` sits directly in
that folder. Or keep a checkout there:

```bash
git clone https://github.com/mihail-shusharin/foundry-agent-bridge.git Data/modules/foundry-agent-bridge
```

The agent-side tool then lives at `Data/modules/foundry-agent-bridge/tools/fvtt.py`.
`python Data/modules/foundry-agent-bridge/tools/fvtt.py doctor` tells you whether everything is in place.

## Enable it in a world (once per world)

Foundry activates modules per world:

1. Launch Foundry, sign in as **Gamemaster** and open the world.
2. Open **Game Settings** (the gear tab on the right) → **Manage Modules**.
3. Tick **Foundry Agent Bridge** → **Save Module Settings** → **Yes** to reload.

The module does nothing on its own. It only waits for a local program to announce itself.

## Use it

Everything goes through `tools/fvtt.py`.

```
python Data/modules/foundry-agent-bridge/tools/fvtt.py <command>
```

Run from the Foundry user data folder, or pass `--dir <path to this module folder>` (or set
`FVTT_BRIDGE_DIR`). Output is JSON on stdout, errors are JSON on stderr.

| Command | What it does |
| --- | --- |
| `status` | World, signed-in users, open scene, combat, counters |
| `scene [ID] [--walls] [--no-tokens\|--lights\|--notes\|--drawings\|--tiles]` | Describe a scene (default: the one open on the GM's canvas) |
| `tokens [SCENE] [FILTER]` | Compact token table: name, grid x/y, elevation, hp, ac |
| `find COLLECTION [QUERY] [--pack dnd5e.spells]` | Search actors, items, scenes, journal, macros, `compendium`, … |
| `get COLLECTION ID [--pack P] [--fields a,b] [--omit a] [--no-embeds]` | Full data of one document, by id **or name** |
| `chat TEXT [--as NAME] [--ooc] [--emote] [--whisper USER]` | Post to the chat log |
| `roll FORMULA [--as NAME] [--adv\|--dis] [--mode gmroll] [--no-send]` | Roll dice (by default posted to chat) |
| `move TOKEN X Y [--by] [--scene S] [--elev N]` | Move a token to a cell, or by a number of cells |
| `draw SHAPE [--x --y --w --h --points --text --stroke --fill --scene]` | `rect`, `ellipse`, `polygon`, `line` or `text` |
| `combat --op OP [--token T] [--actor A] [--initiative N] [--scene S] [--formula F]` | Run the combat tracker (see below) |
| `call OP [JSON] [-d key=value]...` | Any operation of the module (list: `help`) |
| `eval 'CODE' [--file F] [--arg JSON]` | Run JavaScript in the GM client |
| `events [--since N] [--kinds a,b] [--follow]` | Recorded world events |
| `wait --for chat,roll --timeout 300` | Block until something happens (real time) |
| `screenshot [FILE] [--width 1280]` | Save what the GM sees as an image |
| `doctor` | Explain why it is not connecting |
| `mcp` | Run as an MCP server (stdio) for ZCode, Claude, Cursor or any other MCP client |
| `tools` | List the tools the MCP server offers, without a game |

`combat --op`: `create` · `add` · `initiative` (roll; with `--initiative N` and a `--token`: set it) ·
`set` (`--initiative`, `--hidden`, `--defeated`/`--no-defeated`) · `start` · `end` · `next` · `prev` ·
`nextround` · `prevround` · `remove` · `activate` · `delete`.

- `create` makes the new combat the active one, like the tracker's own button.
- `end` stops the encounter and **keeps** the combat and its log. `delete` removes it.
  (Foundry's own "End Combat" button asks for a confirmation and then deletes; an agent cannot click.)
- dnd5e replaces a `--formula` given to `initiative` with each actor's own initiative roll. A system
  without its own roll uses the formula.

Examples:

```bash
F=Data/modules/foundry-agent-bridge/tools/fvtt.py
python $F status
python $F tokens
python $F move "Goblin" 7 3
python $F chat "The door creaks open." --as "Zanna (Gnome Wizard)"
python $F roll "1d20+5" --flavor "Persuasion"
python $F get spells Fireball --pack dnd5e.spells --fields name,system.level
python $F draw rect --x 3 --y 4 --w 2 --h 2 --stroke "#ff0000"
python $F combat --op create --scene Tavern
python $F combat --op add --token "Goblin"
python $F combat --op start
python $F call create -d collection=scenes -d 'data={"name":"Old Road","width":3000,"height":2000,"grid":{"type":1,"size":100}}'
python $F call createToken -d actor=Goblin -d x=5 -d y=4
python $F wait --for chat --timeout 60          # returns as soon as anyone writes in chat
python $F eval 'return game.actors.map(a => a.name);'
```

Exit codes: `0` ok · `1` the operation failed · `2` no GM client connected · `3` timeout · `4` `wait` saw nothing.

### As an MCP server

The same tool is an MCP server: `fvtt.py mcp`. An MCP client (ZCode, Claude Code, Claude Desktop,
Cursor, …) starts it once and gets 27 tools — `foundry_status`, `foundry_get_scene`,
`foundry_move_token`, `foundry_send_chat`, `foundry_roll`, `foundry_wait_event` and so on — and
because the connection stays open, calls answer in milliseconds.

All it takes is one entry in the client's configuration. This is the common `mcpServers` shape:

```json
{
  "mcpServers": {
    "foundry-bridge": {
      "command": "python",
      "args": ["<module folder>/tools/fvtt.py", "mcp"]
    }
  }
}
```

- The full guide — every tool, how calls behave, waiting for events:
  [docs/MCP.md](docs/MCP.md)
- Ready-made configuration files, for ZCode and for clients that use the `mcpServers` shape:
  [examples/mcp/](examples/mcp/README.md)
- The instructions an AI agent needs to use the tools well, as a skill:
  [skills/foundry-bridge/SKILL.md](skills/foundry-bridge/SKILL.md)

## How it works

The module's code runs only in the browser of the GM — on Foundry 11, which has no server-side modules,
and on 14 just the same by design. A browser cannot listen for connections, so the direction is reversed:

1. `fvtt.py` starts a tiny HTTP bridge on `127.0.0.1` (random port) and writes a **beacon** file into
   this module folder: `bridge/beacon.json` with a one-time nonce, the port and a timestamp.
2. The module polls that file (from a Web Worker, see below) every 250 ms — Foundry serves module
   files over HTTP.
3. When a fresh beacon appears, the module connects back to the bridge, announces itself, and then
   executes the operations it is handed, streaming results and world events.
4. When the page goes away (world reload, browser closed) it says goodbye, so the bridge invites the
   next page in at once. If it cannot (browser crash, computer asleep), the bridge notices the silence
   after about 25 seconds and does the same.

Each `fvtt.py` command takes about 0.3–0.5 s end to end. A long-running session (the MCP server, or
`wait` / `events --follow`) holds its connection open, so later calls answer within milliseconds.

Several processes can be used at once: the first owns the bridge, the others hand their commands to it.
A command whose caller gave up is dropped, never run later out of the blue.

### Why a Web Worker

A browser slows the timers of a page it is not showing (hidden tab, window fully covered) down to as
little as one wake-up per minute. A GM who is typing to the agent in another window is exactly in that
situation. Timers inside a worker are not subject to that, so the worker watches the beacon and keeps
time for the module; the page itself waits on events instead of timers.

## Operations

`fvtt.py help` lists them with their parameters.

| Operation | Purpose |
| --- | --- |
| `status`, `help` | What is going on; what the module can do |
| `find`, `get`, `create`, `update`, `delete` | Any world document or compendium entry (also embedded ones, via `parent`) |
| `getScene`, `getChatLog`, `getCombat`, `getEvents` | Read the current state |
| `sendChat`, `roll` | Chat and dice |
| `moveToken`, `createToken`, `draw`, `createTile`, `createNote` | The map |
| `combat` | Create a combat, add combatants, roll or set initiative, start/end, turn/round, defeated |
| `activateScene`, `nav`, `pause`, `notify` | View and game flow |
| `runMacro`, `call`, `eval` | Run existing macros, call system methods (e.g. dnd5e rolls), run code |

### Conventions

- **Grid positions are `x` = column, `y` = row, both 0-based.** `units: "pixels"` switches to scene
  pixels. On a hex grid, Foundry 14 converts for any scene and centres tokens on their hex; Foundry 11 needs
  the scene to be open on the GM's canvas.
- Documents can be addressed by id, by name (exact, then case-insensitive, then a unique substring)
  or by uuid. A name given where an id is expected is understood.
- Token positions and elevation are reported as their **destination**. Foundry animates the token there,
  and `moveToken` already reports the final cell.
- `nav` reports the view it was asked for, with `settled: true` once the camera has arrived. While the
  window is not being drawn the move waits in the background and `settled` is `false`.
- Large results are summarised: strings are cut at 20 000 characters, a result over 512 KB is
  replaced by a preview. Use `fields`/`omit` on `get` to ask for what you need.
- `events` holds the last 1000 changes (chat, rolls, tokens, actors, combat, scenes, users, …), each
  with a sequence number. `status` returns the current number, so "everything after this" is easy.

## Settings (Game Settings → Configure Settings → Module Settings)

| Setting | Default | Effect |
| --- | --- | --- |
| Bridge enabled | on | Master switch; has an effect for Gamemasters only |
| Allow code execution | on | Allows `eval`, `call` and `runMacro`. Turn off to limit an agent to the other operations. |
| Show connection notices | off | Small notification when an agent connects or disconnects |
| Poll interval | 250 ms | How often the module looks for a waiting agent |
| Result size limit | 512 KB | Larger results are replaced by a truncated preview |
| Event buffer size | 1000 | How many world events are kept |

## Security

- **GM only.** The module activates only in a Gamemaster's client. Players never run it.
- **Same machine only.** The bridge binds to `127.0.0.1` and is closed again when the command ends.
  The GM's browser therefore has to be on the same computer as the agent (local play, as with the
  Foundry desktop app). A remote GM cannot be reached.
- **Writing the beacon is the credential.** The bridge accepts the GM client only if it presents the
  nonce from the beacon, and only a program that can write into the Foundry user data folder can
  publish one.
- **Origin check.** Requests are accepted only from Foundry's own address (loopback, `localhost` or a
  LAN address); web pages in the GM's browser are rejected. Set `FVTT_ALLOW_ANY_ORIGIN=1` for `fvtt.py`
  if Foundry is reached through another hostname.
- **No world data in files.** Results travel through the bridge only. The beacon holds just a nonce,
  a port and a timestamp.
- **`eval` is full access.** It runs code in the GM client, which can do anything a GM can. Turn
  **Allow code execution** off to remove it.
- **A git checkout under `Data/` is readable by players.** Foundry 11 serves every plain file inside a
  module folder, including those in its `.git` directory, to anyone who can reach the server. Foundry 14
  hides dot-folders, but keep to the rule anyway: this repository is public, so that gives nothing away —
  never keep private files in that checkout.

## Limits and things to know

- The GM's browser must have the world open; otherwise `fvtt.py` exits with code 2 (`doctor` explains).
- While the Foundry window is hidden or fully covered, the browser stops drawing. Everything still
  works — documents, chat, rolls, token positions — but animations pause: `nav` reports the requested
  view with `settled: false`, and a screenshot shows the frozen frame until the window is visible again.
- If no scene is open on the GM's canvas (it was deleted, or a reload left it empty), `status` shows
  `scene: null` and `canvasReady: false`. Call `activateScene` to open one.
- The module polls a small file every 250 ms while a world is open (one short HTTP request each
  time; negligible load on localhost).
- System rules (dnd5e's dice, midi-qol, …) are not wrapped. Reach them through `call` or `eval`.
- Anything that opens a dialog in Foundry (`endCombat`, scene configuration, …) waits for a click
  the agent cannot give. The module avoids those; in `eval`, avoid them too. dnd5e 4 and later open
  their roll dialog from `rollSkill` and friends unless the second argument is `{configure: false}`.

## Troubleshooting

`python tools/fvtt.py doctor` checks each piece and says what is missing. The usual causes:

| Symptom | Cause |
| --- | --- |
| exit 2, "No Gamemaster client answered" | No world is open, you are not signed in as GM, or the module is not ticked for this world |
| Worked before, then stopped | The world was reloaded or Foundry restarted with the module unticked |
| `Canvas is not ready` | No scene is open on the GM's canvas — `call activateScene -d name=<scene>` |
| Hex positions look wrong (Foundry 11) | Open that scene on the GM's canvas, or pass `units: "pixels"` |

## For maintainers

- `tests/` holds regression suites and a harness that runs a throw-away copy of Foundry; see
  [tests/README.md](tests/README.md). They delete data, so never point them at a real world.
- Run the suites on Foundry 11 **and** 14 before a release. The two differ in their grid, chat and helper
  APIs; `module.js` picks per feature at runtime (see its "Core compatibility" section), so a change that
  works on one core can break the other.
- `python tools/fvtt.py tools --markdown` prints the tool table; keep the one in `docs/MCP.md` in step.
- A release: raise `version` and the two `releases/download/v…` URLs in `module.json`, run
  `python tools/package.py`, tag the commit `v<version>` and attach both files from `dist/` to the
  GitHub release. `releases/latest/download/module.json` then always points at the newest one.
- When an MCP tool changes, refresh the table in `docs/MCP.md` with
  `python tools/fvtt.py tools --markdown`.

## Files

```
module.json          module manifest
module.js            the module (runs in the GM's browser)
watcher.js           the worker that watches the beacon and keeps time for module.js
tools/fvtt.py        the agent-side command-line tool and MCP server
tools/package.py     builds the release zip
docs/MCP.md          the MCP guide: setup, every tool, how calls behave
examples/mcp/        ready-made client configurations
skills/foundry-bridge/  instructions for an AI agent that uses the tools
bridge/              the beacon is written here on first use and rewritten while a command runs
tests/               regression tests and a harness for a throw-away sandbox
LICENSE              MIT
README.md            this file
```
