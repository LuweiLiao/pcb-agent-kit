# pcb-agent-kit

**Full-stack AI PCB engineering toolkit: unified `pcb-design` agent skill + offline `pcbtwin` digital twin & hand-craftsmanship CLI + patched Altium Designer 26 MCP + native EasyEDA Pro built-in CLI tooling + KiCad 10.99 MCP & patches + LCSC 3D STEP fitter.**

**面向 AI Coding Agent（Claude Code / Codex / Antigravity）的全栈硬件 PCB 设计套件**：集成了统一脱敏的 `pcb-design` 工程方法论技能、离线数字孪生与手画工艺 CLI（`pcbtwin`）、最新热修版 **Altium Designer 26 MCP**、**嘉立创 EDA Pro 原生内置 CLI 零依赖接入**、**KiCad 10.99 源码补丁与阶段门 MCP** 以及 **立创 3D STEP 自动拟合 MCP**。

> **No component libraries bundled / 不绑定任何器件库**：器件封装与原理图库由用户按自身习惯选用或自行绘制；本仓库提供的是从原理图审核、布局规划、逐束手画布线、实心铜皮与圆弧工艺到无损回写与制造验收的完整工具链与方法论。

---

## Supported EDA Priority / EDA 适配优先级

| Priority | EDA Platform | Included in `pcb-agent-kit` | Best For |
|---|---|---|---|
| **#1 Primary（首选）** | **Altium Designer 26** | Complete patched `eda-agent` v0.7.1 MCP (`mcps/altium/`) + AD26 crash/API hotfixes + background no-focus capture + multi-instance PID guard + `pcbtwin` offline `.PcbDoc` digital twin & incremental sync | 6–10 layer high-density BGA flight controllers, high-voltage power boards, production multi-board systems |
| **#2 Secondary（次选）** | **EasyEDA Pro（嘉立创 EDA 专业版）** | **Zero-MCP native built-in CLI** (`lceda-pro` / `easyeda-pro`, v4.1.70+, recommended v4.1.118+) + **full `pcbtwin` offline digital twin & bidirectional sync** (`parse-easyeda` for `.eprj3`/`.epro2`/`.epcb2`/live snapshot + `sync-easyeda patch-epcb --validate` / `invoke` batch JS) | 2–8 layer boards, rapid prototyping, JLCPCB/LCSC native workflows, and multi-layer BGA hand-craftsmanship via `pcbtwin` |
| **#3 Tertiary（备选）** | **KiCad 10.99** | Self-contained 41-tool 10-stage gated MCP (`mcps/kicad/kicad_mcp/`) + 7 C++ source patches (`RouteTracks` PNS & diff-pair API, `MoveFootprints`, Agent Flow panel) | Open-source cross-platform PCB workflows and strict stage-gated engineering verification |
| **Universal 3D** | **LCSC / STEP 3D** | `mcps/lcsc-3d/` — queries LCSC 3D STEP models and mathematically aligns them to your footprint pads (`z = 0`, `residual_mm` verification) | Any EDA (Altium / KiCad / EasyEDA) |

---

## Repository Architecture / 仓库结构

```text
pcb-agent-kit/
├── install.ps1                        # One-click Windows setup (venv + pcbtwin + MCPs + Skill symlinks + optional Orca bot)
├── scripts/
│   ├── create-orca-pcb-bot.ps1        # One-click Windows Orca Hardware PCB Assistant creator & Bot Package v1 exporter
│   └── create-orca-pcb-bot.sh         # One-click macOS/Linux/Git Bash Orca Hardware PCB Assistant creator & exporter
├── pyproject.toml                     # Python package & `pcbtwin` CLI entry point
├── skills/
│   └── pcb-design/                    # Single canonical AI PCB skill (SKILL.md, references/, playbook/, scripts/)
├── pcbtwin/                           # Offline PCB digital twin & hand-craftsmanship CLI
│   ├── cli.py                         # Unified CLI: parse / serve / pt / check / padfix / arcify / finalize / region / taper / audit / detour-audit / b2b-check / cutout-check / fab-check / bom-audit / stackup-audit / gerber-audit / mech-fit / sch-contract / toolchain-sync / portfolio-check / init-orca-bot / gnd-solve / hv-check / body-check / sync / sync-easyeda / sch-audit / sch-easyeda
│   ├── bot_setup.py                   # Portable Orca Hardware PCB Assistant bot hydrator, manifest builder & Bot Package v1 exporter
│   ├── core/                          # Offline OLE .PcbDoc & EasyEDA Pro (.eprj3/.epro2/.epcb2) parsers, board builder, web server, pt CLI
│   ├── web/                           # Dark-theme interactive Web review workbench (SSE + 4-stage sign-off + 3D preview)
│   ├── craft/                         # padfix, concentric arcify, zone finalize, solid Region + C1 tangent taper, opt-in multi-layer GND island solver
│   ├── checks/                        # Per-net highlight montage, pretzel/detour & 45° Y/T scanner, 3D B2B pad-mating verifier, IEC 60664-1 creepage, 3D body collision, 11-rule schematic auditor & red-pen overlays
│   └── sync/                          # Bidirectional Altium & EasyEDA Pro PCB sync + EasyEDA Pro two-pass schematic engine/polisher/dumper JS generators
├── mcps/
│   ├── altium/                        # [#1] Patched eda-agent 0.7.1 + AD26 DelphiScript fixes + bg launcher & headless crash recovery
│   ├── easyeda/                       # [#2] Cross-platform native EasyEDA Pro CLI detector (lceda-pro / easyeda-pro, zero MCP)
│   ├── kicad/                         # [#3] 10-stage gated KiCad MCP + tools + 7 KiCad 10.99 C++ patches
│   └── lcsc-3d/                       # [3D] LCSC STEP search, download, and pad-based rigid alignment MCP
├── docs/                              # Platform setup guides & 8-layer BGA production workflow
└── tests/                             # Automated tests for pcbtwin core/craft/checks/sync & repo hygiene
```

---

## Quick Start (Windows) / 快速上手

### 1. Clone and Run One-Click Installer

```powershell
git clone https://github.com/LuweiLiao/pcb-agent-kit.git
cd pcb-agent-kit

# Primary recommended setup: Altium Designer 26 + pcbtwin + LCSC 3D + unified pcb-design skill
.\install.ps1 -Platform altium

# Or install all three EDA backends (Altium + EasyEDA Pro + KiCad) and link into Claude / Codex / Antigravity:
.\install.ps1 -Platform all -Clients claude,codex,antigravity
```

The installer:
1. Creates `.venv` and installs `pcbtwin` (`python -m pcbtwin` / `pcbtwin` CLI).
2. Installs the selected MCP servers (`mcps/altium`, `mcps/easyeda`, `mcps/kicad`, `mcps/lcsc-3d`).
3. Symlinks (or NTFS-junctions) `skills/pcb-design` into `~/.claude/skills/pcb-design`, `~/.codex/skills/pcb-design`, and `~/.gemini/config/skills/pcb-design` so all AI clients share **one canonical skill with zero duplication**.
4. Generates `mcp-config.generated.json` ready to merge into your AI client configuration.

### 2. Platform Setup Guides

- **#1 Altium Designer 26 (Recommended)**: [docs/setup-altium.md](docs/setup-altium.md)
- **#2 EasyEDA Pro**: [docs/setup-easyeda.md](docs/setup-easyeda.md)
- **#3 KiCad 10.99**: [docs/setup-kicad.md](docs/setup-kicad.md)
- **Orca Hardware PCB Assistant Bot（一键复刻同款 Orca 硬件 PCB 助手）**: [docs/setup-orca-bot.md](docs/setup-orca-bot.md)
- **PCBTwin Web multi-agent write lock（多 Agent 轮流布线）**: [docs/pcbtwin-write-lock.md](docs/pcbtwin-write-lock.md)
- **End-to-End 8-Layer BGA Flight-Controller SOP**: [docs/workflow-flight-controller.md](docs/workflow-flight-controller.md)

---

## `pcbtwin` Unified CLI Reference

```bash
# 1. Offline parse -> board.json (auto-detects Altium .PcbDoc OR EasyEDA Pro .eprj3/.epro2/.epcb2/snapshot .json)
pcbtwin parse path/to/board.PcbDoc board.json
pcbtwin parse-easyeda path/to/project.eprj3 board.json

# 2. Launch interactive dark-theme Web digital twin review server
pcbtwin serve path/to/board_dir --port 8796

# With PT_BOARD set to the absolute board directory, in another terminal
pcbtwin pt lock status
pcbtwin pt lock run worker-A --wait 120 -- pcbtwin pt ls work

# 3. Connectivity & ratsnest check (honors component placement overrides)
pcbtwin check board.json scenario.json

# 4. Craftsmanship derivation pipeline (orthogonal pad exit -> concentric native arcs -> BGA zone widening)
pcbtwin padfix   board.json scenario.json -o scenario_pf.json
pcbtwin arcify   board.json scenario_pf.json -o scenario_arc.json
pcbtwin finalize board.json scenario_arc.json --zones zones.json -o scenario_final.json

# 5. Solid Region power transitions & C1 tangent width tapers (eliminates nibbling vias & width bulges)
pcbtwin region --net +3V3 --layers TOP L6 --pt-a 1.0,2.0 --pt-b 1.0,2.6 --pad-half 0.18
pcbtwin taper  --net +3V3 --layer TOP --p1 0,0 --w1 0.50 --p2 0.8,0 --w2 0.20

# 6. Microscope-grade audits (detour-ratio, U-turns, short-span S-curve 'pretzel' branches, 45° Y/T acid traps, V-spikes, nibbling vias, width bulges, per-net highlight montages)
pcbtwin detour-audit board.json scenario.json -o detour_report.json
pcbtwin audit board.json scenario_final.json --include-gnd --strict-45 --montage-dir ./net_montages

# 7. High-voltage IEC 60664-1 creepage, internal cutout milling keepout, raw-geometry pre-fab DFM, three-way BOM/PCB sync, true 3D body/pad clearances & cross-board 3D B2B pad-mating check
pcbtwin hv-check     board.json scenario_final.json --hv-config hv_nets.json --grade basic
pcbtwin cutout-check board.json scenario_final.json --min-cutout 0.50 --min-outline 0.50
pcbtwin fab-check    board.json scenario_final.json --min-hole-gap 0.20 --mask-exp 0.1016 --min-mask-web 0.075 --min-pad-edge 0.20
pcbtwin bom-audit    board.json --bom single_board_bom.csv --min-hole-clearance 0.08
pcbtwin body-check   board.json --bodies-dir ./fp_bodies --clearance 0.20 --pad-clearance 0.15 --tolerance-expand 0.02
pcbtwin b2b-check    carrier_board.json core_board.json --pair CN1:CN3 CN2:CN2 --mount top-to-bottom

# 8. Multi-layer GND pour simulation & opt-in island stitching solver (GND is protected by default!)
pcbtwin gnd-solve board.json scenario_final.json --sim-only
pcbtwin gnd-solve board.json scenario_final.json --authorize-gnd -o scenario_gnd.json

# 9a. Bidirectional Altium sync (freeze manual user AD edits, plan atomic writeback, verify diff=(0,0) readback)
pcbtwin sync detect-overrides baseline_board.json live_board.json -o overrides.json
pcbtwin sync plan             live_board.json scenario_final.json --overrides overrides.json -o writeback_plan.json
pcbtwin sync verify           scenario_final.json readback_board.json

# 9b. Bidirectional EasyEDA Pro sync (.epcb2 direct patch + official `lceda-pro format validate`, or live `invoke` JS)
pcbtwin sync-easyeda patch-epcb main.epcb2 live_board.json scenario_final.json -o main_out.epcb2 --validate
pcbtwin sync-easyeda plan       live_board.json scenario_final.json --js-out writeback.js
pcbtwin sync-easyeda verify     scenario_final.json readback_board.json

# 10. Zero-collision schematic workflow (11-rule geometry collision audit + red-pen PNG overlays + EasyEDA Pro polisher/engine JS)
pcbtwin sch-easyeda engine-js -o sch_engine.js
pcbtwin sch-easyeda polish-js -o sch_polish.js
pcbtwin sch-easyeda dump-js   -o sch_dump.js
pcbtwin sch-audit sch_geom.json -o sch_audit.json --png-dir ./renders/sch --redpen-dir ./renders/audit_redpen

# 11. Offline stackup symmetry & impedance, polarity-merged Gerber/DRL, OCP 3D enclosure & laser DXF, firmware contract & multi-agent toolchain unification
pcbtwin stackup-audit  board.PcbDoc --nominal-thickness 1.60 --check-trace BOT:0.145:0.150:90
pcbtwin gerber-audit   ./fab_gerbers --copper-oz 2.0 --min-drill-gap 0.20 --min-castellated-ring 0.18
pcbtwin mech-fit       --pcba-step pcba.step --shell top_lid.step bottom_cover.step --z-offsets -0.16,0,0.16 --laser-dxf marking.dxf
pcbtwin sch-contract   board.json --expected firmware_contract.json
pcbtwin toolchain-sync --manifest toolchain-manifest.json --apply --upgrade-pypi
pcbtwin portfolio-check ./hardware_projects

# 12. Spin up an identical Orca Hardware PCB Assistant bot (hydrate local bot home or export shareable Bot Package v1 ZIP)
pcbtwin init-orca-bot --name "硬件pcb助手" --hw-roots ./hardware_projects --sync-toolchain --enable-patrol
pcbtwin init-orca-bot --export-package ./hardware-pcb-assistant.orcabot.zip
```

---

## Core Engineering Methodology (`skills/pcb-design/`)

Built from hundreds of real board iterations across 2-to-10 layer designs:

- **Modular Zero-Collision Schematics**: Follow [`skills/pcb-design/references/schematic-style.md`](skills/pcb-design/references/schematic-style.md) (standard A4 frames, `#C83232` module boxes, true orthogonal intra-module topology, 100% upright `rot=0` blue GND & Power flags, `RC-1`~`RC-5` clearances) and gate every sheet with `pcbtwin sch-audit` (`0 issues`) + 1:1 visual crop sign-off.
- **Zero Programmatic / Algorithmic Autorouting — Explicit AI Hand-Routing Only**: Never deliver A\*/PathFinder/Freerouting/`route_job`/custom-pathfinder spaghetti; the AI inspects the board and explicitly hand-authors every trace's layer, corridor, and `(x, y)` waypoints in the offline digital twin, followed by layer-by-layer & net-by-net zoomed visual inspection (scripts are strictly limited to read-only audits and non-topology-changing `padfix → arcify → finalize` / solid `Region` finishing).
- **Visual Inspection > DRC=0**: Passing DRC/ERC never guarantees electrical or craftsmanship quality — inspect every net via per-net highlight montages and fresh-context visual red-pen review, and run `pcbtwin detour-audit` (`RT-20`) before `padfix → arcify → finalize`.
- **Mandatory Stage 9 Release Gates**: Every tape-out must pass both (1) silkscreen polish + real RS-274X `GTO`/`GBO` + copper/soldermask PNG overlay visual inspection (`0` pad/window overlap, `0` collisions, `0` edge overhang) and (2) real multi-angle 3D `.step` rendering + OpenCascade B-Rep collision audit (catching same-net THT-to-SMD pierces, 2D pad vs 3D molded-body overhang, side-entry connector mating-corridor clearance, and exact-coordinate stacked multi-board interference).
- **Solid Copper & Smooth Transitions**: Replace awkward via-nibbling or coarse multi-stub power drops with centered VIPPO + dual-layer aligned solid `Region` copper and `C1`-tangent width tapers.
- **Golden GND Boundary**: Leave GND copper to the board owner by default; only unlock multi-layer GND boolean pour simulation and zero-island stitching via explicit `--authorize-gnd`.
- **Safe Altium Operations**: Background focus-free capture, PID-guarded multi-instance isolation, offline OLE parsing, and readback `diff = (0, 0)` verification after atomic writeback.

---

## Running Tests / 运行测试

```powershell
# Run pcbtwin core, craft, audit/safety/sync, hygiene, and skill script tests
pytest -q

# Optionally run the patched Altium MCP unit tests
pytest -q mcps/altium/tests
```

---

## License & Third-Party Attribution

- Root repository, `skills/pcb-design/`, `pcbtwin/`, `mcps/easyeda/`, `mcps/kicad/kicad_mcp/`, and `mcps/lcsc-3d/` are released under the **MIT License** ([LICENSE](LICENSE)).
- `mcps/altium/` is a patched distribution of [`salitronic/eda-agent`](https://github.com/salitronic/eda-agent) v0.7.1 under **Apache License 2.0** ([mcps/altium/LICENSE](mcps/altium/LICENSE), [mcps/altium/MODIFICATIONS.md](mcps/altium/MODIFICATIONS.md)).
- `mcps/kicad/kicad-src-patches/` targets KiCad under **GPL-3.0-or-later**.
- See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for complete legal attribution.
