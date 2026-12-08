# Setup Guide #1: Altium Designer 26 (Primary Recommended)

Altium Designer 26 paired with `mcps/altium` + `pcbtwin` is the primary production workflow in `pcb-agent-kit`, capable of handling complex 6–10 layer BGA flight controllers and high-voltage industrial boards.

## Prerequisites

- Windows 10/11 (x64)
- Altium Designer 24 / 25 / **26** installed (default path: `C:\Program Files\Altium\AD26\X2.EXE`)
- Python 3.11+ (`python --version`)
- Your own component libraries (`.SchLib` / `.PcbLib` / `.IntLib` / manufacturer portals)

## 1. Install via One-Click Script

```powershell
.\install.ps1 -Platform altium -Clients claude,codex,antigravity
```

This creates `.venv`, installs both `pcbtwin` and our patched `eda-agent` v0.7.1 from `mcps/altium`, links `skills/pcb-design`, and writes `mcp-config.generated.json`.

## 2. What Is Already Patched in `mcps/altium/`

Unlike stock upstream `eda-agent`, `mcps/altium/` already includes all field-tested AD26 fixes out of the box (full details in [mcps/altium/MODIFICATIONS.md](../mcps/altium/MODIFICATIONS.md)):

1. **Background Focus-Free Capture & Zoom (`ui/windows.py`, `tools/uiauto.py`, `tools/generic.py`)**: `app_screenshot` and `obj_zoom` temporarily restore minimized Altium windows at the bottom of the z-order (`SW_SHOWNOACTIVATE`) without ever stealing keyboard/mouse focus.
2. **AD26 Footprint Access-Violation Fix (`Library.pas`)**: Eliminates the `ScriptingSystem.DLL` crash when adding pads/arcs/texts/bodies/designators to footprints, and replaces missing AD26 `GetPCBLibraryByPath` / `LoadPCBLibraryByPath` with `PcbLibByPath`.
3. **AD26 Safe Component Iteration & TrueType Silkscreen (`PCB.pas`)**: Prevents 100% CPU hangs when toggling designator visibility, and adds `PCB_GetTextFont`, `PCB_SetTextFont`, `PCB_PlaceTTFTexts`, and `PCB_SetOrigin`.
4. **Multi-Instance PID Self-Defense Guard (`Dispatcher.pas` & `process_manager.py`)**: Prevents `X2.EXE -R` from hijacking the wrong Altium instance when two boards are open simultaneously.

## 3. Attach the DelphiScript Bridge to Altium Designer

### Option A — Background Minimized Daemon (Recommended for Autonomous Writeback)

Launches Altium minimized without stealing desktop focus and attaches the patched DelphiScript bridge:

```powershell
.\.venv\Scripts\python.exe mcps\altium\helpers\launch_ad_bg.py `
  --project "path\to\your_board.PrjPcb"
```

### Option B — Manual Attach Inside an Open Altium Window

1. In Altium Designer, run **File → Run Script… → Browse…**
2. Select `<repo>\mcps\altium\scripts\altium\Altium_API.PrjScr`
3. Execute `Dispatcher.pas → StartMCPServer`
4. Verify the green `EDA Agent MCP` status panel appears, then call `app_ping` from your AI client.

## 4. Dual-Instance Mode (e.g., Core Board + Baseboard Side-by-Side)

To run two isolated Altium instances (`altium` + `altium-core`) without workspace or status-window collisions:

```powershell
.\.venv\Scripts\python.exe mcps\altium\helpers\setup_dual_instance.py --name core --title "EDA Agent CORE"
```

Or pass `-WithDualAltium` to `install.ps1`. Merge both `altium` and `altium-core` blocks from `mcp-config.generated.json` into your AI client's MCP configuration.

## 5. Headless Crash Recovery

If an Altium script action ever triggers a modal dialog or Access Violation popup:

```powershell
.\.venv\Scripts\python.exe mcps\altium\helpers\recover_ad.py
```

This screenshots all active dialogs into `~/EDA Agent/crashes`, closes them safely via `OK` or `WM_CLOSE` (never clicking crash-report "Send"), stops the halted script runner, and relaunches the bridge until `app_ping` succeeds.

## 6. Recommended Production Discipline

- Keep **all heavy routing, checking, arcification, solid-Region generation, and per-net auditing offline in `pcbtwin`**.
- Use the live Altium MCP strictly for: (1) reading board rules/primitives/stackup, (2) library/3D linking, (3) single-transaction atomic writeback (`pcbtwin sync plan`), (4) polygon repour (positive power nets first, then `Repour Selected` GND), and (5) final native DRC sign-off + `diff = (0, 0)` readback verification.
