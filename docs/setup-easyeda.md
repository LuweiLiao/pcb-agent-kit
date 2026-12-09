# Setup Guide #2: EasyEDA Pro / JLCEDA Pro (Secondary Backend — Native CLI, Zero MCP)

EasyEDA Pro (嘉立创 EDA 专业版) is the secondary EDA backend in `pcb-agent-kit`, ideal for 2–6 layer boards, rapid schematics, and native JLCPCB/LCSC manufacturing workflows.

Starting from desktop client **v4.1.70+** (recommended **v4.1.118+**), EasyEDA Pro drives directly through its **built-in native CLI** (`lceda-pro` / `easyeda-pro`) — **no external MCP server, no Node.js runtime, no Go daemon, and no connector plugin required**.

## Prerequisites

- EasyEDA Pro desktop client installed:
  - Mainland China (`lceda-pro`): https://lceda.cn/page/download
  - International (`easyeda-pro`): https://easyeda.com/page/download
- Version **v4.1.70+** required for CLI; **v4.1.118+ recommended** for full fast async Source APIs and persistence/consistency wait barriers:

| Minimum Version | Unlocked Capability |
|---|---|
| `4.1.70` | Built-in CLI (`doctor`, `open`, `session`, `invoke`, `functions`, `doc`, `--search`, built-in `--mcp`) |
| `4.1.79` | `DMT_Project.waitForReady`, `DMT_EditorControl.waitForDocumentReady` |
| `4.1.83` | Fast async Schematic Source APIs (`SCH_Source*`) |
| `4.1.91` | `SCH_SourcePin.getGeometry` |
| `4.1.106` | `SCH_SourceDocument.waitForPersistReady` (disk barrier for `.eprj3` two-way sync) |
| `4.1.118` *(recommended)* | `SCH_Document.waitForAllDocsConsistent` (netlist/DRC/canvas consistency barrier) |

## 1. Setup & Detection

```powershell
# Links unified skills/pcb-design and runs read-only EasyEDA Pro CLI detection
.\install.ps1 -Platform easyeda -Clients claude,codex,antigravity
```

Or run the cross-platform detector directly:

```powershell
# Windows PowerShell
.\mcps\easyeda\detect-easyeda-cli.ps1 -Doctor

# Git Bash / macOS / Linux
bash ./mcps/easyeda/detect-easyeda-cli.sh --doctor
```

No `mcpServers` entry is needed — AI agents with shell access invoke `lceda-pro` / `easyeda-pro` directly following [`skills/pcb-design/references/eda-easyeda-pro.md`](../skills/pcb-design/references/eda-easyeda-pro.md).

## 2. Critical Operating Rules

1. **Discover commands at runtime**: Always check `<exe> --help` and `<exe> --search <keyword>` on the installed build rather than relying on memorized flags.
2. **Progressive `doc` queries only**: Use `doc api --search <kw>` → `--class-name <Class>` → `--method-name <method>` (and `doc format --search` → `--class-name`). Never run bare `doc api` or `doc format`, which dumps hundreds of types into context.
3. **ONLINE cloud schematic two-pass rule & barriers**:
   - **Critical ONLINE cloud pitfall (verified on v4.1.126)**: `SCH_SourcePrimitiveWire.add` and `SCH_SourcePrimitiveAttribute.addNetLabel` return `ok: true` but **do NOT persist to cloud on `sch_Document.save()`** (they disappear on fresh reload). On cloud projects, always use the two-pass workflow: **Pass 1** `SCH_SourcePrimitiveComponent.add` (with optional native `Reuse Block` / `Group ID` / `Channel ID` properties) + `setNoConnect` + `updateAttribute` → wait for canvas sync (`waitForAllDocsConsistent`) → **Pass 2** pure Canvas `sch_PrimitiveWire.create(coords, net)` + upright `createNetFlag(..., 0, false)` + `pcbtwin sch-easyeda polish-js` → `save()` → fresh reload audit.
   - Do not call `sch_PrimitiveComponent.modify()` on `netflag` objects (delete and recreate with `createNetFlag`).
   - On local `.eprj3` folders, await `SCH_SourceDocument.waitForPersistReady({ projectId })` before reading from disk, and `SCH_Document.waitForAllDocsConsistent({ timeoutMs: 60000 })` before netlist, DRC, or screenshot queries.
   - PCB Source APIs remain alpha — continue using stable `PCB_Primitive*` canvas APIs or `pcbtwin sync-easyeda patch-epcb --validate` for PCB edits.
4. **Windows PowerShell stdout caveat**: Never capture output with `$x = & lceda-pro ...` or `> out.txt` (returns empty on GUI-subsystem binaries). Use Git Bash, Python `subprocess`, PowerShell `| Out-String`, or `Start-Process -RedirectStandardOutput`.
5. **Clean session hygiene**: Always close CLI-created sessions via `session close --session <id> --destroy`; never kill `origin:user` windows or call `stop` / `session abort` / `activate` without explicit user permission.

## 3. Zero-Collision Schematic Workflow (`pcbtwin sch-easyeda` + `pcbtwin sch-audit`)

Follow [`skills/pcb-design/references/schematic-style.md`](../skills/pcb-design/references/schematic-style.md) (standard A4 sheets, `#C83232` module frames, true orthogonal intra-module wiring, 100% upright `rot=0` blue GND & Power flags, and `RC-1`~`RC-5` clearance rules), then gate every sheet with `pcbtwin`:

```bash
# 1. Emit reusable two-pass schematic builder / polisher / geometry dumper JS for `lceda-pro invoke --code-file`
pcbtwin sch-easyeda engine-js -o sch_engine.js
pcbtwin sch-easyeda polish-js -o sch_polish.js
pcbtwin sch-easyeda dump-js   -o sch_dump.js

# 2. Run the 11-rule zero-tolerance schematic geometry collision auditor & generate numbered red-pen PNG overlays
pcbtwin sch-audit sch_geom.json -o sch_audit.json --png-dir ./renders/sch --redpen-dir ./renders/audit_redpen
```

## 4. High-Density 6–8 Layer Mode: Pairing EasyEDA Pro with `pcbtwin`

`pcbtwin` natively supports EasyEDA Pro (`.eprj3` folders, `.epro2` archives, standalone `.epcb2`/`.epcb` files, and live cloud snapshots from `lceda-pro invoke`), unlocking the exact same offline digital twin and hand-craftsmanship pipeline used on Altium Designer:

```bash
# 1. Offline parse EasyEDA Pro project -> standard pcbtwin board.json (TOP/BOT pads, stackup, outline, milled slots)
pcbtwin parse-easyeda MyBoard.eprj3 boards/myboard/board.json
pcbtwin serve boards/myboard --port 8796

# 2. Run the full pcbtwin detour-audit, craft, audit, HV creepage & opt-in GND pipeline
pcbtwin detour-audit boards/myboard/board.json work.json -o detour.json
pcbtwin padfix   boards/myboard/board.json work.json -o work_pf.json
pcbtwin arcify   boards/myboard/board.json work_pf.json -o work_arc.json
pcbtwin finalize boards/myboard/board.json work_arc.json --zones bga_zones.json -o work_final.json
pcbtwin audit    boards/myboard/board.json work_final.json --montage-dir ./audit_nets
pcbtwin hv-check boards/myboard/board.json work_final.json --hv-config hv_nets.json

# 3a. Local .eprj3 writeback (direct delta patch + official `lceda-pro format validate` gate -> two-way hot reload!)
pcbtwin sync-easyeda patch-epcb MyBoard.eprj3/PCB/main.epcb2 boards/myboard/board.json work_final.json \
  -o MyBoard.eprj3/PCB/main.epcb2 --validate

# 3b. Cloud / open-window writeback (emit async `lceda-pro invoke` batch JS for LINE / ARC / VIA / SOLID FILL)
pcbtwin sync-easyeda plan boards/myboard/board.json work_final.json --js-out writeback.js

# 4. Read back and verify diff == (0, 0) (reconciling native EasyEDA line-splitting on intersections)
pcbtwin parse-easyeda MyBoard.eprj3 boards/myboard/readback.json
pcbtwin sync-easyeda verify work_final.json boards/myboard/readback.json
```

## 5. Optional Built-In MCP & Legacy V4.1.60 Fallback

- **Built-in MCP (if a client cannot run shell commands)**: Modern desktop clients expose `lceda-pro --mcp stdio` (or `--mcp http --port 3030`) directly; confirm syntax with `lceda-pro --mcp --help`.
- **Legacy V4.1.60 / browser clients (pre-CLI)**: Use [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent) or the timeout/headless fork [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent).
- **ODB++ export to industrial EM / PDN / CFD (`getOpenDatabaseDoublePlusFile`)**: Before running MATLAB RF PCB, ANSYS SIwave/EDB, or Icepak on an EasyEDA Pro ODB++ `.tgz`, always (1) overwrite the default `1 oz` copper stackup with true fab thicknesses, (2) cross-check and re-bind any unassigned (`""`) `FILL` copper regions against the twin/Gerber, and (3) replace `100%` solid via barrels with real plated-wall metal cross-section fractions (e.g., `25.4 µm` wall on `0.30 mm` drill ≈ `17%`). See [`eda-easyeda-pro.md §2.4`](../skills/pcb-design/references/eda-easyeda-pro.md#24-odb-导出与工业级-em--pdn--热仿真对接避坑).
- **Official reference cases**: [`easyeda/easyeda-cli-skill`](https://github.com/easyeda/easyeda-cli-skill) and [`easyeda/using-easyeda-cli-to-design-pcb-with-ai`](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai).
