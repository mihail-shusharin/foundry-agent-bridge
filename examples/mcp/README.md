# Example MCP configurations

Both files register the same server:

```
<python> <module folder>/tools/fvtt.py mcp
```

| File | For | Goes to |
| --- | --- | --- |
| `zcode.config.json` | ZCode | `<workspace>/.zcode/config.json` |
| `mcp-servers.json` | Clients that use the common `mcpServers` shape: Claude Code, Claude Desktop, Cursor and others | Claude Code: `.mcp.json` in the project folder. Claude Desktop: merge the `foundry-bridge` entry into `claude_desktop_config.json`. Cursor: `.cursor/mcp.json` in the project folder. Others: wherever the client keeps its MCP servers. |

The locations are the usual ones. If your client expects something else, its own documentation wins.

## Replace the placeholders

- `<python>`: `python` when it is on the client's `PATH`, otherwise the full path to the interpreter,
  for example `C:/Users/<you>/AppData/Local/Programs/Python/Python312/python.exe` or `/usr/bin/python3`.
- `<module folder>`: the folder that holds the module's `module.json`, inside Foundry's user data
  folder, for example `C:/Users/<you>/AppData/Local/FoundryVTT/Data/modules/foundry-agent-bridge`.

## Notes

- JSON has no comments. In JSON strings, write Windows paths with forward slashes (`C:/...`) or with
  doubled backslashes (`C:\\...`).
- The module has to be installed and ticked for the open world, and that world has to be open with
  you signed in as Gamemaster, on the same computer as the client.
  `python <module folder>/tools/fvtt.py doctor` checks this.
- `python <module folder>/tools/fvtt.py tools` lists the 27 tools without a game.
- The full guide is in [docs/MCP.md](../../docs/MCP.md).
