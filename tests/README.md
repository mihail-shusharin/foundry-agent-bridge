# Tests

These run against a **throwaway** copy of Foundry (a "sandbox"). They delete actors, scenes and
combats in whichever world they are pointed at, and `session_test.py` reloads the game page several
times. Never point them at a real world.

The module supports Foundry 11 and 14, and the suites have to pass on **both** before a release. Set up
one sandbox per core; they can run side by side.

## What is here

| File | What it covers |
| --- | --- |
| `sandbox/launcher.cjs`, `sandbox/electron-stub.cjs` | Runs the server half of an installed Foundry build (11 or 14) without a window, against a throw-away data folder |
| `ops_test.py` | Every bridge operation against the sandbox world (81 checks); wipes actors and scenes first |
| `combat_test.py` | All combat actions, including rolling initiative (29 checks) |
| `session_test.py` | A bridge that stays up through a world reload, a client that vanishes silently, frozen page timers, and commands nobody fetched (17 checks) |
| `cli_smoke.py` | Every `fvtt.py` subcommand, called the way an agent calls it (48 checks) |
| `move_race.py` | Back-to-back token moves inside one session; run it right after `ops_test.py` |
| `mcp_driver.py` | Talks to `fvtt.py mcp` over stdio like an MCP client: `mcp_driver.py <fvtt.py> <module dir> <tool> ['{json}']` |

They assume **dnd5e**: the SRD heroes and the `dnd5e.monsters` / `dnd5e.spells` compendiums. Foundry 11
needs dnd5e 3.x, Foundry 14 needs dnd5e 5.x. The scripts read the system version from `status` where
the two differ (for instance `rollSkill`, which dnd5e 4 rewrote).

## Set up a sandbox once (per core)

1. Make a data folder `<sandbox>/user` containing:
   - `Config/options.json` — `"port"` (30010 for the 11 sandbox, 30011 for the 14 one), `"upnp": false`,
     `"telemetry": false`; Foundry 11 also knows `"deleteNEDB": false`;
   - `Data/systems/dnd5e` — a copy of the right dnd5e for that core;
   - `Data/worlds/bridge-test/` — an empty dnd5e world: a `world.json` with `id`, `title`,
     `description`, `system`, `coreVersion` and `systemVersion`, next to empty `data/` and `scenes/`
     folders (Foundry creates the databases itself), for example:

     ```json
     {"id": "bridge-test", "title": "Bridge Test", "description": "Throw-away world for the tests.",
      "system": "dnd5e", "coreVersion": "14.366", "systemVersion": "5.3.3", "version": "1.0.0",
      "compatibility": {"minimum": "14", "verified": "14", "maximum": "14"}}
     ```

   - `Data/modules/foundry-agent-bridge` — a copy of this module folder.
2. Start the server (Git Bash; `FVTT` is the folder that holds `Foundry Virtual Tabletop.exe`; the
   launcher finds the right bootstrap files for either core):

   ```bash
   FVTT="<where Foundry is installed>"
   ELECTRON_RUN_AS_NODE=1 "$FVTT/Foundry Virtual Tabletop.exe" \
     tests/sandbox/launcher.cjs "$FVTT/resources/app" "<sandbox>/user" \
     --port=30011 --noupnp --noupdate --noipdiscovery --adminPassword=<any throw-away password> --world=bridge-test
   ```

   `GET http://127.0.0.1:30011/api/status` says `active: true` once the world is up. Foundry 11 ignores
   `--world`; launch it with `POST /setup` `{"action": "launchWorld", "world": "bridge-test"}` after
   `POST /auth` `{"adminPassword": …}`.
3. Open `http://127.0.0.1:30011/` in a browser, join as **Gamemaster** (the join button ignores
   automation; a `POST /join` from the page with `{"action": "join", "userId": …, "password": ""}` works,
   spelled `userid` on Foundry 11),
   then enable the module: Game Settings → Manage Modules → tick **Foundry Agent Bridge** → Save → Yes.
   From the page's console the same setting is
   `game.settings.set("core", "moduleConfiguration", {...game.settings.get("core", "moduleConfiguration"), "foundry-agent-bridge": true})`
   followed by a reload. Leave that tab open: the module only runs inside the Gamemaster's page.
4. After changing the module, copy `module.js`, `watcher.js`, `module.json` and `tools/fvtt.py` into the
   sandbox's module folder and reload the tab. Foundry 14 reads the manifest only when the server starts,
   so restart the sandbox after a manifest change.
5. For two sandboxes in one browser, reach one as `127.0.0.1` and the other as `localhost`: the session
   cookie is not port-specific and the two worlds would otherwise log each other out.

## Run

```
SB=<sandbox>/user/Data/modules/foundry-agent-bridge     # the module copy inside the sandbox
python tests/ops_test.py     "$SB" <somewhere to put screenshots>
python tests/move_race.py    "$SB"                      # right after ops_test.py: it reuses its scene
python tests/combat_test.py  "$SB"
python tests/session_test.py "$SB"
python tests/cli_smoke.py    tools/fvtt.py "$SB" <somewhere to put screenshots>
```

Each prints one line per check and exits non-zero if anything failed.

## Things that will confuse you

- A browser pane that is hidden or covered gets its page timers slowed down to about one wake-up per
  second and draws no frames. Reloads then take 10–25 s, and `session_test.py` waits for them.
  Its timings are generous on purpose.
- `session_test.py` blocks the farewell on purpose and backdates the beacon; afterwards the bridge
  needs about 25 s of silence to recover. That is the path being tested.
- dnd5e replaces any formula handed to `rollInitiative` with the actor's own initiative roll, so the
  combat suite cannot check a reroll's value, only that it happened.
