# The MCP server

`tools/fvtt.py mcp` is an [MCP](https://modelcontextprotocol.io) server over stdio. An MCP client —
ZCode, Claude Code, Claude Desktop, Cursor, or any other — starts it once and gets 27 tools with
which it can read and change the live world.

It is not a separate program. The server is one command of the same tool the command line uses, and
it talks to the module in exactly the same way (see "How it works" in the
[README](../README.md)). Everything the README says about grid positions, names, security and limits
holds for MCP too.

## Before you start

1. The module is installed and ticked for your world (README: "Install" and "Enable it in a world").
2. The world is open, you are signed in as **Gamemaster**, and that browser is on the same computer
   as the MCP client.
3. Python 3.8 or newer.

`python tools/fvtt.py doctor` checks all three and says what is missing.

## Set up your client

The client needs two facts: which Python to run, and the path to `tools/fvtt.py` inside the module
folder, followed by the word `mcp`. Ready-made files are in [`examples/mcp/`](../examples/mcp/README.md):

| File | For | Goes to |
| --- | --- | --- |
| [`zcode.config.json`](../examples/mcp/zcode.config.json) | ZCode | `<workspace>/.zcode/config.json` |
| [`mcp-servers.json`](../examples/mcp/mcp-servers.json) | Clients that use the common `mcpServers` shape: Claude Code, Claude Desktop, Cursor and others | Claude Code: `.mcp.json` in the project folder · Claude Desktop: merge into `claude_desktop_config.json` · Cursor: `.cursor/mcp.json` |

Replace `<python>` and `<module folder>` in the file (see the
[notes in examples/mcp](../examples/mcp/README.md)).

That is all. The server needs no API key, URL or port: it finds the module on its own.

## Check it

Ask the client to call `foundry_status`. It returns the world, who is signed in and which scene is
open. If it answers "No Gamemaster client answered the beacon", run `doctor`: the module is not
ticked for the open world, the world is not open, or you are not signed in as Gamemaster.

To see the tools without a client:

```
python tools/fvtt.py tools               # JSON
python tools/fvtt.py tools --markdown    # the table below
```

## The tools

<!-- A snapshot of "python tools/fvtt.py tools --markdown"; refresh it when the tools change. -->

| Tool | What it does | Parameters |
| --- | --- | --- |
| `foundry_status` | Describe the live world: system, signed-in users, the scene open on the GM's canvas, active combat, counters and bridge settings. Call this first. | — |
| `foundry_find` | Search a world collection (actors, items, scenes, journal, macros, tables, playlists, folders, compendium) or a compendium pack such as dnd5e.spells. Returns id, name and uuid summaries. | `collection`, `compendium`, `name`, `type`, `folder`, `limit`, `sort` |
| `foundry_get` | Return the full data of one document. Use fields, omit or embeds=false to keep the result small. | `collection`, `id`, `name`, `uuid`, `parent`, `compendium`, `fields`, `omit`, `embeds` |
| `foundry_create` | Create one or more documents in a world collection, inside a parent document (pass parent) or in a compendium pack. | `collection`, `data`, `parent`, `compendium`, `options` |
| `foundry_update` | Change one document. Dotted paths are allowed in changes. | `collection`, `id`, `name`, `uuid`, `parent`, `compendium`, `changes`, `options` |
| `foundry_delete` | Delete one document. | `collection`, `id`, `name`, `uuid`, `parent`, `compendium` |
| `foundry_get_scene` | Describe a scene: grid, tokens (grid x/y, elevation, hp, ac, effects), lights, notes, drawings and tiles. Defaults to the scene open on the GM's canvas. Grid positions are x = column, y = row, both 0-based. | `id`, `tokens`, `walls`, `lights`, `sounds`, `notes`, `drawings`, `tiles`, `maxTokens` |
| `foundry_get_chat_log` | Return recent chat messages with speaker, text and roll results, oldest first. | `limit`, `after` |
| `foundry_get_combat` | Describe the active combat: round, turn and the initiative order with hp and ac. | `id` |
| `foundry_get_events` | Return recorded world events (document creates/updates/deletes, user connect, pause, combat turns) after a sequence number. | `since`, `limit`, `kinds` |
| `foundry_send_chat` | Post a message to the chat log as the GM, or in the voice of an actor or token (speaker: {actor: name}). | `content`, `speaker`, `type`, `whisper`, `flavor`, `rollMode`, `html` |
| `foundry_roll` | Roll a dice formula and post it to the chat log, optionally in an actor's voice and with advantage or disadvantage. | `formula`, `flavor`, `speaker`, `mode`, `sendToChat`, `rollMode`, `data` |
| `foundry_move_token` | Move a token to a grid cell, or by dx/dy cells. Animates for everyone. Grid positions are x = column, y = row, both 0-based. | `token`, `scene`, `x`, `y`, `dx`, `dy`, `units`, `elevation`, `rotation`, `hidden` |
| `foundry_create_token` | Place a token for an actor on a scene. Grid positions are x = column, y = row, both 0-based. | `actor`, `scene`, `x`, `y`, `units`, `name`, `hidden`, `disposition`, `elevation`, `data` |
| `foundry_draw` | Draw a rectangle, ellipse, polygon, line or text label on a scene. Sizes are in grid cells. Grid positions are x = column, y = row, both 0-based. | `shape`, `scene`, `x`, `y`, `w`, `h`, `points`, `text`, `stroke`, `strokeWidth`, `fill`, `fillAlpha`, `color`, `fontSize`, `alpha`, `hidden` |
| `foundry_create_tile` | Place an image tile on a scene. Sizes are in grid cells. | `src`, `scene`, `x`, `y`, `units`, `w`, `h`, `elevation`, `hidden`, `overhead`, `alpha` |
| `foundry_create_note` | Pin a journal entry page to a spot on a scene, creating the journal entry when none is given. Grid positions are x = column, y = row, both 0-based. | `x`, `y`, `scene`, `text`, `journal`, `page`, `uuid`, `icon`, `label`, `units` |
| `foundry_combat` | Manage the combat tracker. op: create, add, start, end, next, prev, nextround, prevround, initiative, set, remove, activate, delete. | `op`, `combat`, `scene`, `token`, `actor`, `initiative`, `formula`, `hidden`, `defeated`, `name`, `flavor` |
| `foundry_activate_scene` | Open a scene on the GM's canvas. Set active to also move the players there. | `id`, `active` |
| `foundry_nav` | Pan or zoom the GM's view of the open scene. Grid positions are x = column, y = row, both 0-based. | `x`, `y`, `zoom`, `units` |
| `foundry_pause` | Pause or unpause the game for everyone. | `paused` |
| `foundry_notify` | Show a message to the GM in the Foundry interface. | `message`, `type` |
| `foundry_run_macro` | Run a world macro by id, name or uuid. | `id`, `name`, `uuid`, `args` |
| `foundry_call_method` | Call a method on a document or game object, e.g. system-specific rolls such as target {collection: 'actors', name: 'Gandalf'}, method rollSkill. The arguments depend on the system's version; anything that opens a dialog waits for a click nobody gives. | `target`, `method`, `args` |
| `foundry_eval` | Run JavaScript inside the GM client: full access to the Foundry API of the running core (11 or 14) including the game system. game, canvas, ui, Hooks, foundry, CONST and arg are in scope and await works. Use for anything the other tools do not cover. | `code`, `arg` |
| `foundry_screenshot` | Capture what the GM currently sees on the canvas as an image. | `width`, `format`, `quality` |
| `foundry_wait_event` | Block until the next matching world event and return it, to react to the game in real time. Returns [] when nothing matching happens within timeout seconds (default 25); call again to keep waiting. for: comma separated chat, roll, token, actor, item, journal, combat, scene, user, game, any or a document kind. | `for`, `since`, `timeout` |

## How a call behaves

- The result is the operation's data, as JSON text in `content[0].text`.
- `foundry_screenshot` returns an image block plus a short text block naming the scene and size.
- A failed call returns `isError: true` and the reason as text, for example
  `foundry_move_token failed: Token not found in Tavern: Goblin`.
- All parameters are optional in the schemas. The module itself says what a call is missing.
  Every tool also accepts `_timeout` (seconds, default 60) for how long one call may take.
- The server connects to the game on its first tool call and keeps that connection for as long as
  the client keeps the server running. Calls then answer in milliseconds, where every separate
  command-line command costs 0.3–0.5 s.
- If the world reloads, a call waits for the game to come back — never longer than its own
  timeout — and then runs. A call that gave up is never run later.
- Several clients can be connected at once. Each starts its own server process; they share one
  bridge to the game.

## Waiting for the game

`foundry_wait_event` blocks until something happens in the world, so the agent can react in real
time: to a chat message, a roll, a token that moved, a new combat round.

| Parameter | Meaning |
| --- | --- |
| `for` | Comma-separated list: `chat`, `roll`, `token`, `actor`, `item`, `journal`, `combat`, `scene`, `user`, `game`, `any`, or a document kind such as `chatmessage` |
| `since` | Ignore events up to this number. Default: now |
| `timeout` | Seconds to wait. Default: 25 |

It returns the matching events, or `[]` when nothing matched in time: call again to keep waiting.
If your client limits how long one call may take, keep `timeout` below that limit.

`foundry_status` returns the current event number as `events.lastSeq`, and `foundry_get_events`
returns everything after a number.

## Settings and environment variables

- With the module setting **Allow code execution** switched off, `foundry_eval`,
  `foundry_call_method` and `foundry_run_macro` answer that they are disabled.
- `FVTT_BRIDGE_DIR`: the module folder, for when the tool is not run from inside it.
- `FVTT_CONNECT_WAIT`: seconds to wait for the game on the first call (default 20).
- `FVTT_ALLOW_ANY_ORIGIN`: set to `1` when Foundry is reached through a hostname rather than an
  address.

## For client authors

- Transport: stdio, one JSON-RPC message per line on stdin and stdout. Nothing else is written to
  stdout.
- Protocol versions: `2024-11-05`, `2025-03-26`, `2025-06-18`; the server echoes the requested one.
- Methods: `initialize`, `notifications/*` (ignored), `ping`, `tools/list`, `tools/call`.
  An unknown tool gets `-32602`, an unknown method `-32601`.
- When stdin closes, the server shuts its bridge down and exits.

The repository also carries the instructions an agent needs to use the tools well, as a skill:
[`skills/foundry-bridge/SKILL.md`](../skills/foundry-bridge/SKILL.md).
