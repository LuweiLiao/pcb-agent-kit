# LCSC 3D STEP Alignment MCP (`lcsc-3d`)

EDA-agnostic MCP server that searches LCSC / EasyEDA 3D models by LCSC part number (e.g. `C485916`), downloads raw STEP files, and **automatically fits the STEP geometry onto your custom footprint's pad coordinates** (so pin-1 orientation and `z = 0` seating plane are verified mathematically with `residual_mm`).

## Tools

| Tool | Purpose |
|---|---|
| `lcsc_3d_lookup` | Query footprint pads and 3D transform metadata by LCSC `Cxxxx` ID (no download) |
| `lcsc_3d_download` | Download raw STEP file |
| `lcsc_3d_fit` | Download and align STEP onto your footprint pads by pin number (returns `residual_mm` & warnings) |
| `step_inspect` | Inspect bounding box and orientation of a local STEP file |
| `step_align` | Apply explicit rotation/translation/seating alignment to any STEP file |

## Dependencies

- `mcp>=1.0.0`
- `cadquery-ocp` (or `OCP` / OpenCASCADE Python bindings for STEP rigid transforms)

## MCP Registration

```json
{
  "lcsc-3d": {
    "command": "<venv-python>",
    "args": ["<repo>/mcps/lcsc-3d/server.py"]
  }
}
```
