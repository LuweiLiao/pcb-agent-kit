# EasyEDA Pro MCP Bridge (`easyeda-agent`)

Secondary EDA backend (**Priority #2**, after Altium Designer) for EasyEDA Pro (嘉立创 EDA 专业版).

## What Is Included Here

- **`mcp/`**: Timeout-hardened Node.js MCP bridge (MIT, based on [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent) forked from [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent)), featuring:
  - `easyeda_launch` tool (automatically starts the daemon and EasyEDA Pro if not running)
  - Full CLI bridge (`easyeda_cli`, `easyeda_cli_help`, `easyeda_image`) for batch writes, board readback, and screenshots
  - Extended timeouts (up to 600 s) so full-board polygon repour and native DRC never drop results
  - Background DRC execution without requiring foreground focus
- **`install-easyeda.ps1`**: Installs Node dependencies for `mcp/` and clones/builds the `easyeda` CLI binary from `LuweiLiao/easyeda-agent` (avoiding committing 30+ MB binary executables to Git).

## Quick Setup

```powershell
# From repo root:
.\mcps\easyeda\install-easyeda.ps1
```

Or run manually:

```powershell
cd mcps\easyeda\mcp
npm ci
```

Then register in your MCP client config (Claude Code / Codex / Antigravity):

```json
{
  "easyeda-agent": {
    "command": "node",
    "args": ["<repo>/mcps/easyeda/mcp/src/server.mjs"],
    "env": {
      "EASYEDA_BIN": "<path-to-easyeda.exe>"
    }
  }
}
```
