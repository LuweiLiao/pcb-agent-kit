# Production Workflow: Building an 8-Layer BGA Flight Controller on a New Machine

This guide summarizes the end-to-end 8-step SOP verified on complex 6–10 layer BGA flight controllers and high-voltage power control boards using `pcb-agent-kit`.

## Prerequisites on the Fresh Machine

1. Run `.\install.ps1 -Platform altium -Clients claude,codex,antigravity`
2. Prepare your own schematic/footprint libraries + target MCU/sensor datasheets + board-house stackup table (e.g., 8-layer `JLC08161H-3313` or equivalent).
3. Complete schematic capture and pass **netlist connectivity + pin-by-pin datasheet verification** (never trust `ERC = 0` alone — always verify `Value / Footprint / MPN` consistency and power-domain names).

---

## The 8-Step Closed-Loop Workflow

### S0 — Offline Baseline & Stackup Contract
1. Import netlist into a clean `.PcbDoc` with board outline, cutouts, and stackup configured in Altium.
2. Parse offline into `pcbtwin` (read-only, zero Altium locking):
   ```bash
   pcbtwin parse board.PcbDoc boards/myboard/board.json
   pcbtwin serve boards/myboard --port 8796
   ```
3. Commit a **layer-budget table** and **power-domain partition diagram** before placing a single trace.

### S1 — Semantic Placement & True 3D Verification
1. Place connectors, MCU, power stages, and sensors by functional blocks (never blind automated placement).
2. Align STEP 3D models onto custom footprints via `lcsc_3d_fit` (verify `residual_mm` and `z = 0`).
3. Run true 3D body overhang checks (`pcbtwin body-check`) and — for high-voltage boards — creepage checks (`pcbtwin hv-check`) before locking placement.
4. For severe ratsnest crossings on BGA MCUs or logic arrays, resolve at the root via **pin-swap / gate-swap / optimal rotation** before routing.

### S2 — Single-Brain Bundle-by-Bundle Parameterized Hand Routing
1. **Never use autorouters** (A\*, Freerouting, or grid routers) to produce deliverable copper.
2. Route functional bundles one by one (`SDMMC`, `IMU SPI`, high-speed buses, connector bundles) with clean parallel orthogonal trunks (`lane_x[k] = X0 + k * pitch`) and 45° entry/exit legs.
3. Run `pcbtwin check` after every batch and inspect in the Web digital twin (`http://127.0.0.1:8796`) with human sign-off.

### S3 — Orthogonal Power Skeleton, Solid Regions & C1 Tapers
1. Route main power trunks on dedicated power layers (`L6-PWR` etc.) with orthogonal 90° T-branches.
2. For multi-pin power drops and dual-via layer transitions, generate centered VIPPO + dual-layer aligned solid `Region` copper via `pcbtwin region` (eliminating nibbling vias and single-sided dual-via stress).
3. Wherever a wide power trunk steps down to a narrow pad entry (`w_big / w_small >= 1.6`), bridge with a `C1`-smooth tangent taper via `pcbtwin taper` to eliminate round-cap bulges.

### S4 — Microscope-Grade Per-Net Audit & Fresh-Context Red-Pen QA
```bash
pcbtwin audit boards/myboard/board.json boards/myboard/scenarios/work.json --montage-dir ./audit_nets
```
1. Clear **every** flagged `ACUTE_JUNCTION` (45° Y/T acid trap), `V_SPIKE`, `Z_KINK`, `NIBBLING_VIA`, `WIDTH_BULGE`, and `ASYMMETRIC_DUAL_VIA`.
2. Visually inspect the generated per-net single-highlight montage pages with a fresh-context reviewer before proceeding.

### S5 — Craftsmanship Derivation Pipeline
Run the three deterministic post-processing passes in strict order:
```bash
pcbtwin padfix   board.json work.json -o work_pf.json
pcbtwin arcify   board.json work_pf.json -o work_arc.json
pcbtwin finalize board.json work_arc.json --zones bga_zones.json -o work_final.json
```
- `padfix`: ensures tracks exit rectangular SMD pads orthogonally (never slicing pad corners).
- `arcify`: converts parallel corners into concentric native circular `Arc` primitives (`r_k = r_0 + k * pitch`) with automatic Shapely conflict shrinking.
- `finalize`: splits tracks crossing fine-pitch BGA zone boundaries and widens external segments to standard width.

### S6 — Golden GND Boundary
- **Default**: Leave GND copper to the board owner (`gnd-solve` refuses to modify copper unless `--authorize-gnd` is explicitly supplied).
- **Opt-In Zero-Island Solve**: When explicitly authorized for full-board DRC=0 delivery, run:
  ```bash
  pcbtwin gnd-solve board.json work_final.json --authorize-gnd -o work_gnd.json
  ```
  This simulates conservative multi-layer polygon pours, identifies isolated GND islands and unconnected GND pads, and places fine-grid clearance-verified stitching vias.

### S7 — Freeze User Edits, Atomic Writeback & `diff = (0, 0)` Verification
1. Back up `.PcbDoc` and freeze any manual edits the owner made directly in Altium:
   ```bash
   pcbtwin sync detect-overrides baseline_board.json live_board.json -o overrides.json
   pcbtwin sync plan             live_board.json work_final.json --overrides overrides.json -o writeback_plan.json
   ```
2. Launch Altium minimized via `mcps/altium/helpers/launch_ad_bg.py` and execute the atomic writeback plan.
3. Repour positive power polygons first, then `Repour Selected` GND polygons (never blind `Repour All`), reapply teardrops, run native Altium DRC, and confirm `pcbtwin sync verify` returns `diff = (0, 0)`.
