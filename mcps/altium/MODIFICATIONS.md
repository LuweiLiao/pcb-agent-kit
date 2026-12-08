# Modifications to Upstream `eda-agent` (v0.7.1)

This directory contains a patched copy of upstream [`eda-agent`](https://github.com/salitronic/eda-agent) v0.7.1 (Copyright (c) 2026 George Saliba, licensed under Apache-2.0; see `LICENSE` and `NOTICE`), incorporating field-proven patches for **Altium Designer 26 (AD26)** stability, background focus-free capture, and dual-instance isolation.

## Python Server Modifications (`src/eda_agent/`)

1. **`ui/windows.py` — Background Capture Without Stealing Focus**
   - Added `drawn_without_focus(hwnd, settle=1.0)` context manager using Win32 `SetWindowPos(HWND_BOTTOM | SWP_NOACTIVATE)` + `ShowWindowAsync(SW_SHOWNOACTIVATE)` / `SW_SHOWMINNOACTIVE`.
   - Allows capturing and zooming a minimized Altium window at full viewport resolution without moving the user's foreground window or keyboard focus.
2. **`tools/uiauto.py` — Non-Intrusive `app_screenshot(..., fit=False)`**
   - Wrapped screenshot capture in `drawn_without_focus`, added optional `fit=True` parameter so full-board fit runs while the window is restored at the bottom of the z-order, and returns `was_minimized`.
3. **`tools/generic.py` — Minimized-Safe `obj_zoom`**
   - Wrapped `obj_zoom` in `drawn_without_focus` so zoom-to-fit / zoom-to-point calculations do not collapse onto a minimized `199×34` Win32 stub viewport.
4. **`bridge/process_manager.py` — Multi-Instance Status Window Title Isolation**
   - Made `STATUS_FORM_TITLE` configurable via `EDA_AGENT_STATUS_TITLE` (default `"EDA Agent MCP"`), allowing two Altium Designer instances (e.g., primary board + companion module board) to run simultaneously with separate MCP servers (`altium` and `altium-core`).

## Altium DelphiScript Modifications (`scripts/altium/`)

1. **`Dispatcher.pas` — Multi-Instance PID Self-Defense Guard**
   - Before starting the command pump in `StartMCPServer`, checks for `attach_target.txt` inside the workspace directory.
   - If present and the current `Application.Handle` does not match the target handle, records `attach_reject.txt` and exits immediately instead of hijacking the wrong Altium instance when `X2.EXE -R` is forwarded by Windows.
2. **`Library.pas` — AD26 Access-Violation Fix & Missing API Replacement**
   - Removed the redundant `PCBServer.SendMessageToRobots(Footprint.I_ObjectAddress, c_Broadcast, PCBM_BoardRegisteration, ...)` broadcast that triggers an Access Violation in AD 26.1.1 `ScriptingSystem.DLL` when adding pads, arcs, texts, fills, bodies, or designators (broadcasting to `PcbLib.Board.I_ObjectAddress` registers and persists objects cleanly across save/reopen).
   - Added `PcbLibByPath(LibPath)` helper replacing `PCBServer.GetPCBLibraryByPath` / `LoadPCBLibraryByPath` (absent in AD26), opening/focusing via `WorkspaceManager:OpenObject` and verifying `PCBServer.GetCurrentPCBLibrary`.
3. **`PCB.pas` — AD26 Iterator Crash Fix & TrueType / Board-Origin Tools**
   - Fixed component text visibility loop (`CollectTextComps` first, then `BeginModify`/`EndModify` per component) preventing a 100% CPU hang during live board iteration.
   - Added `PCB_GetTextFont`, `PCB_SetTextFont` (TrueType font/justification with bounding-box center preservation), `PCB_PlaceTTFTexts` (single-transaction batch TrueType silkscreen placement), and `PCB_SetOrigin` (board origin in absolute mils).
4. **`Generic.pas` — Sheet Symbol Label Positioning Fix**
   - Positioned newly created sheet symbol filename and sheet name labels neatly above the sheet symbol top-left corner instead of stacking them at the sheet origin.

## Additional Operational Helpers (`helpers/`)

- `launch_ad_bg.py`: Launches or attaches to AD26 minimized in the background (`SW_SHOWMINNOACTIVE`), loads the DelphiScript bridge cleanly, and supports background screenshot requests without interrupting desktop work.
- `recover_ad.py`: Headless crash recovery that archives screenshots of any modal error/AV dialogs, dismisses them safely via `OK` or `WM_CLOSE` (never clicking "Send Report"), executes `X2.EXE -REditScript:Stop`, and relaunches/pings the bridge.
- `setup_dual_instance.py`: Generates an isolated secondary workspace and custom-captioned DelphiScript folder for parallel two-board Altium sessions.
