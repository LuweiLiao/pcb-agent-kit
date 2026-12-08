# Setup Guide #2: EasyEDA Pro (Secondary Backend)

EasyEDA Pro (嘉立创 EDA 专业版) is the secondary EDA backend in `pcb-agent-kit`, ideal for 2–6 layer boards, rapid schematics, and native JLCPCB/LCSC manufacturing workflows.

## Prerequisites

- EasyEDA Pro desktop client installed (with the `easyeda-agent` connector extension enabled)
- Node.js 20+ (`node --version`)
- Optional: Go 1.22+ (if compiling `easyeda.exe` from source instead of downloading a release binary)

## 1. Install

```powershell
# From repo root (links skill + installs EasyEDA MCP bridge + clones/builds easyeda CLI)
.\install.ps1 -Platform easyeda -Clients claude,codex,antigravity
```

Or install only the EasyEDA MCP component:

```powershell
.\mcps\easyeda\install-easyeda.ps1
```

## 2. Key Enhancements Over Upstream `easyeda-agent`

The bundled Node.js MCP bridge in [`mcps/easyeda/mcp/`](../mcps/easyeda/mcp/) tracks [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent) (MIT fork of [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent)) and includes:

- **`easyeda_launch`**: Automatically starts the local daemon and launches EasyEDA Pro if no window is connected yet.
- **Extended 600 s Timeouts**: Prevents full-board copper pour rebuilds and heavy native DRC checks from timing out prematurely.
- **Background DRC**: Runs native DRC without forcing EasyEDA Pro into the foreground.
- **Full CLI Exposure**: `easyeda_cli`, `easyeda_cli_help`, and `easyeda_image` allow batch writes, full-board readback, Gerber export, and visual inspection directly over MCP.

## 3. MCP Client Configuration

Merge the `easyeda-agent` block from `mcp-config.generated.json` into your client:

```json
{
  "mcpServers": {
    "easyeda-agent": {
      "command": "node",
      "args": ["<repo>/mcps/easyeda/mcp/src/server.mjs"],
      "env": {
        "EASYEDA_BIN": "<LocalAppData>/pcb-agent-kit/easyeda-agent/bin/easyeda.exe"
      }
    }
  }
}
```

## 4. Verification

Ask your AI client to call `easyeda_health`. If EasyEDA Pro is closed, call `easyeda_launch` and confirm a connected window is reported. Refer to [`skills/pcb-design/references/eda-easyeda-pro.md`](../skills/pcb-design/references/eda-easyeda-pro.md) for schematic & PCB workflow rules.
