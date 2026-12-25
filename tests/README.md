# Tests

These run against a **throwaway** copy of Foundry (a "sandbox"). They delete actors, scenes and
combats in whichever world they are pointed at, and `session_test.py` reloads the game page several
times. Never point them at a real world.

## What is here

| File | What it covers |
| --- | --- |
| `sandbox/launcher.cjs`, `sandbox/electron-stub.cjs` | Runs the server half of the installed Foundry build without a window, against a throw-away data folder |
| `ops_test.py` | Every bridge operation against the sandbox world (81 checks); wipes actors and scenes first |
| `combat_test.py` | All combat actions, including rolling initiative (29 checks) |
| `session_test.py` | A bridge that stays up through a world reload, a client that vanishes silently, frozen page timers, and commands nobody fetched (17 checks) |
| `cli_smoke.py` | Every `fvtt.py` subcommand, called the way an agent calls it (48 checks) |
| `move_race.py` | Back-to-back token moves inside one session; run it after `ops_test.py` |
| `mcp_driver.py` | Talks to `fvtt.py mcp` over stdio like an MCP client: `mcp_driver.py <fvtt.py> <module dir> <tool> ['{json}']` |

They assume **dnd5e**: the SRD heroes and the `dnd5e.monsters` / `dnd5e.spells` compendiums.

## Set up a sandbox once

1. Make a data folder `<sandbox>/user` containing:
   - `Config/options.json` — copy the real one and set `"port": 30010`, `"upnp": false`,
     `"telemetry": false`, `"deleteNEDB": false`;
   - `Data/systems/dnd5e` — a copy of the real one;
   - `Data/worlds/bridge-test` — an empty dnd5e world (create it through Foundry's own Setup screen
     started with `--dataPath=<sandbox>/user`, or any other way);
   - `Data/modules/foundry-agent-bridge` — a copy of this module folder.
2. Start the server (Git Bash; `FVTT` is the folder that holds `Foundry Virtual Tabletop.exe`):

   ```bash
   FVTT="<where Foundry is installed>"
   ELECTRON_RUN_AS_NODE=1 "$FVTT/Foundry Virtual Tabletop.exe" \
     tests/sandbox/launcher.cjs "$FVTT/resources/app" "<sandbox>/user" \
     --port=30010 --noupnp --noupdate --noipdiscovery --adminPassword=<any throw-away password> --world=bridge-test
   ```

3. Open `http://127.0.0.1:30010/` in a browser, join as **Gamemaster**, then in Game Settings →
   Manage Modules tick **Foundry Agent Bridge** and let the world reload. Leave that tab open: the
   module only runs inside the Gamemaster's page.
4. After changing the module, copy `module.js`, `watcher.js` and `tools/fvtt.py` into the sandbox's
   module folder and reload the tab.

## Run

```
SB=<sandbox>/user/Data/modules/foundry-agent-bridge     # the module copy inside the sandbox
python tests/ops_test.py     "$SB" <somewhere to put screenshots>
python tests/combat_test.py  "$SB"
python tests/session_test.py "$SB"
python tests/cli_smoke.py    tools/fvtt.py "$SB" <somewhere to put screenshots>
python tests/move_race.py    "$SB"
```

Each prints one line per check and exits non-zero if anything failed.

## Things that will confuse you

- A browser pane that is hidden or covered gets its page timers slowed down to about one wake-up per
  second and draws no frames. Reloads then take 10–25 s, and `session_test.py` waits for them.
  Its timings are generous on purpose.
- `session_test.py` blocks the farewell on purpose and backdates the beacon; afterwards the bridge
  needs about 25 s of silence to recover. That is the path being tested.
