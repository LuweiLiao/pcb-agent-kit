# Third-Party Notices & License Attribution

`pcb-agent-kit` combines original self-authored software (MIT License) with patched/adapted third-party open-source components. Each third-party component retains its original license and copyright notice:

## 1. `mcps/altium/` — `eda-agent` (Apache License 2.0)

- **Upstream**: [`salitronic/eda-agent`](https://github.com/salitronic/eda-agent) v0.7.1
- **Copyright**: Copyright (c) 2026 George Saliba `<george.saliba@salitronic.com>`
- **License**: Apache License, Version 2.0 (see [`mcps/altium/LICENSE`](mcps/altium/LICENSE) and [`mcps/altium/NOTICE`](mcps/altium/NOTICE))
- **Modifications**: Patched for Altium Designer 26 stability, background focus-free capture/zoom, multi-instance PID guard, and `PcbLibByPath`. All modifications are documented in [`mcps/altium/MODIFICATIONS.md`](mcps/altium/MODIFICATIONS.md) pursuant to Apache-2.0 Section 4(b).

## 2. `mcps/easyeda/` — Native EasyEDA Pro CLI Detector (MIT License)

- Self-authored cross-platform read-only detector scripts (`detect-easyeda-cli.ps1` / `.sh`) targeting EasyEDA Pro's official built-in desktop CLI (`lceda-pro` / `easyeda-pro`, v4.1.70+).
- Workflow documentation references official [`easyeda/easyeda-cli-skill`](https://github.com/easyeda/easyeda-cli-skill) (Apache-2.0) and, for legacy v4.1.60 fallback only, [`zhoushoujianwork/easyeda-agent`](https://github.com/zhoushoujianwork/easyeda-agent) / [`LuweiLiao/easyeda-agent`](https://github.com/LuweiLiao/easyeda-agent) (MIT).

## 3. `mcps/kicad/kicad-src-patches/` — KiCad C++ Source Patches (GPL-3.0-or-later)

- **Target Upstream**: [`KiCad`](https://gitlab.com/kicad/code/kicad) (v10.99 / master)
- **License**: Patches modifying KiCad source files are distributed under GNU General Public License v3.0 or later to remain compatible with KiCad's GPL-3.0-or-later license.
- **Note**: The standalone Python MCP server in `mcps/kicad/kicad_mcp/` communicates with KiCad exclusively via IPC sockets and CLI subprocesses and is licensed under MIT.

## 4. `mcps/lcsc-3d/` — LCSC 3D Model Alignment Tool (MIT License)

- **Reference APIs**: Uses public LCSC / EasyEDA product & STEP endpoints inspired by [`seishinkouki/lceda_step_downloader`](https://github.com/seishinkouki/lceda_step_downloader).
- **License**: MIT License.

## 5. `skills/pcb-design/` — Unified PCB Design Skill (MIT License)

- **Acknowledgments**: Early EasyEDA Pro layout-review methodology drew inspiration from MIT-licensed community skills (`jlceda-pcb` / `easyeda-agent`). All consolidated methodology, 148+ playbook rules, and verification scripts are licensed under MIT.
