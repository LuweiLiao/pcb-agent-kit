# KiCad PCB MCP (`kicad-pcb`) + KiCad 10.99 C++ Patches

Tertiary EDA backend (**Priority #3**, after Altium Designer and EasyEDA Pro).

## Architecture

- **`kicad_mcp/`**: Self-contained 41-tool MCP server enforcing a 10-stage design gate (`.kicad_agent/`), persistent warning ledger (`warnings()` / `waive()`), impedance & current calculators, reference-plane continuity checks, and stage-8 `gnd_stitch`.
- **`tools/`**: Supporting KiCad Python & CLI scripts (`rulecheck.py`, `principles.py`, `pads.py`, `view.py`, `near.py`, `maze.py`, `freespace.py`, `place.py`, `fab.sh`, `check.sh`, and `kapi/` protobuf bindings).
- **`kicad-src-patches/`**: 7 clean `git format-patch` C++ patches against KiCad 10.99 (`kicad-source-mirror`) that expose:
  1. `RouteTracks` PNS push-and-shove router API (single-ended & differential pairs)
  2. Single via-in-pad support & explicit via placement failure diagnostics
  3. Preserve existing parallel segments between identical endpoints during API routing
  4. `MoveFootprints` IPC API
  5. `SetAgentFlow` / `GetAgentFlow` + GUI **Agent Flow** progress dock panel

## Configuration Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `KICAD_PYTHON` | Path to KiCad's bundled Python (with `pcbnew`) | `C:\Program Files\KiCad\10.0\bin\python.exe` |
| `KICAD_CLI` | Path to `kicad-cli` executable | Auto-detected via `PATH` |
| `KICAD_API_SOCKET` | KiCad IPC API socket (`gui` for live GUI or socket path) | `gui` |
| `KICAD_WORK_DIR` | Default workspace directory for shell helpers | `.` |

## Applying the KiCad C++ Patches (Optional, Required for Live PNS `route` / `fanout`)

```bash
git clone https://gitlab.com/kicad/code/kicad.git kicad_src
cd kicad_src
git am /path/to/pcb-agent-kit/mcps/kicad/kicad-src-patches/*.patch
```

See [docs/setup-kicad.md](../../docs/setup-kicad.md) for full build and MCP registration instructions.
