# Setup Guide #3: KiCad 10.99 (Tertiary Backend)

KiCad is the tertiary backend in `pcb-agent-kit`, featuring a strict 10-stage gated MCP server (`mcps/kicad/kicad_mcp/`) and 7 C++ source patches for KiCad 10.99 exposing the native PNS push-and-shove router over IPC.

## Prerequisites

- KiCad 10.x installed (or built from source with our 7 C++ patches applied)
- Python 3.11+ (`install.ps1 -Platform kicad`)

## 1. Install Python Dependencies & Skill

```powershell
.\install.ps1 -Platform kicad -Clients claude,codex,antigravity
```

## 2. Configure Environment Variables

Set these in your MCP server `env` block if your KiCad installation is in a non-default location:

```json
{
  "mcpServers": {
    "kicad-pcb": {
      "command": "<repo>/.venv/Scripts/python.exe",
      "args": ["<repo>/mcps/kicad/kicad_mcp/server.py"],
      "env": {
        "PYTHONIOENCODING": "utf-8",
        "KICAD_PYTHON": "C:\\Program Files\\KiCad\\10.0\\bin\\python.exe",
        "KICAD_CLI": "C:\\Program Files\\KiCad\\10.0\\bin\\kicad-cli.exe",
        "KICAD_API_SOCKET": "gui"
      }
    }
  }
}
```

## 3. Applying the 7 KiCad 10.99 C++ Source Patches (Required for Live PNS `route` / `fanout`)

Stock KiCad 10 does not expose PNS interactive push-and-shove track/diff-pair routing or `MoveFootprints` / `AgentFlow` over IPC. Apply the 7 patches in `mcps/kicad/kicad-src-patches/`:

```bash
git clone https://gitlab.com/kicad/code/kicad.git kicad_src
cd kicad_src
git am /path/to/pcb-agent-kit/mcps/kicad/kicad-src-patches/*.patch
```

Patch summary:
1. `0001`: Expose PNS router IPC API (`RouteTracks`)
2. `0002`: Clear diagnostic errors when a layer-transition via cannot fit
3. `0003`: Support single via-in-pad placement in `RouteTracks`
4. `0004`: Expose `MoveFootprints` IPC API
5. `0005`: Add `SetAgentFlow` / `GetAgentFlow` IPC API + PCB Editor **Agent Flow** dock panel
6. `0006`: Stop PNS redundant-track removal from silently deleting parallel segments on other layers
7. `0007`: Support differential-pair routing (`diff_pair`, `diff_pair_gap`) in `RouteTracks`

## 4. Ten-Stage Gate Workflow

All KiCad mutations pass through `.kicad_agent/` stage gates and the persistent warning ledger (`warnings()` / `waive()`). Note the KiCad-specific GND rule in [`skills/pcb-design/references/eda-kicad.md`](../skills/pcb-design/references/eda-kicad.md): stage 7 skips manual GND traces, and stage 8 invokes `gnd_stitch` directly under the gate checks.
