"""EasyEDA Pro / JLCEDA Pro bidirectional incremental sync adapter for pcbtwin.

Supports BOTH writeback channels for JLCEDA Pro / EasyEDA Pro (>= v4.1.70, recommended v4.1.118+):
  1. Direct `.epcb2` / `.epcb` disk patching (`.eprj3` two-way sync) gated by official
     `lceda-pro format validate --file <path>` before reloading in the editor.
  2. Live `lceda-pro invoke --session <id>` async JavaScript batch writeback + readback dump
     (works for cloud projects as well as local projects).

Preserves the exact same safety contracts as `pcbtwin.sync.adsync`:
  - Freezes user manual edits (`detect_user_overrides` / `overrides.json`)
  - Protects `GND` by default (`protect_gnd=True`, opt-in via `authorize_gnd=True`)
  - Verifies post-writeback readback (`diff == (0, 0)` with collinear split tolerance for EasyEDA
    native segment auto-splitting on intersections).
"""
from __future__ import annotations

import json
import math
import os
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any

from pcbtwin.core.easyeda import (
    LAYER_BOT,
    LAYER_INNER_START,
    LAYER_TOP,
    MIL,
    arc_endpoints_to_center,
    decode_single_polygon,
)
from pcbtwin.sync.adsync import (
    canonical_arc_key,
    canonical_region_key,
    canonical_track_key,
    canonical_via_key,
    plan_writeback,
    verify_readback,
)


def _r4(v: float) -> float:
    return round(float(v), 4)


def _layer_to_easyeda_id(board: dict, layer_name: str) -> int:
    for info in board.get("layer_info", []):
        if info.get("name") == layer_name and "easyeda_id" in info:
            return int(info["easyeda_id"])
    up = layer_name.upper()
    if up == "TOP":
        return LAYER_TOP
    if up == "BOT":
        return LAYER_BOT
    if up.startswith("L") and up[1:].isdigit():
        idx = int(up[1:])
        if idx >= 2:
            return LAYER_INNER_START + (idx - 2)
    raise ValueError(f"Cannot map layer {layer_name!r} to EasyEDA ELayerCode")


def center_arc_to_endpoints(
    cx: float, cy: float, r: float, sa_deg: float, ea_deg: float
) -> list[tuple[float, float, float, float, float]]:
    """Convert CCW arc `(cx, cy, r, sa_deg, ea_deg)` into 1 (or 2 if near-full circle)
    EasyEDA two-point arcs `(sx, sy, ex, ey, angle_deg)` respecting `0 < |angle_deg| < 360`.
    """
    sweep = (ea_deg - sa_deg) % 360.0
    if sweep <= 1e-4:
        return []
    if sweep >= 359.5:
        mid = (sa_deg + 180.0) % 360.0
        return center_arc_to_endpoints(cx, cy, r, sa_deg, mid) + center_arc_to_endpoints(cx, cy, r, mid, ea_deg)
    a0 = math.radians(sa_deg)
    a1 = math.radians(ea_deg)
    sx, sy = cx + r * math.cos(a0), cy + r * math.sin(a0)
    ex, ey = cx + r * math.cos(a1), cy + r * math.sin(a1)
    return [(sx, sy, ex, ey, sweep)]


def encode_single_polygon_mil(pts_mm: list[list[float]], ox_mil: float, oy_mil: float) -> list:
    """Encode mm polygon points into EasyEDA `TPcbSinglePolygon` flat array in mil."""
    if len(pts_mm) < 3:
        return []
    out: list[Any] = [_r4(ox_mil + pts_mm[0][0] / MIL), _r4(oy_mil + pts_mm[0][1] / MIL), "L"]
    for p in pts_mm[1:]:
        out.append(_r4(ox_mil + p[0] / MIL))
        out.append(_r4(oy_mil + p[1] / MIL))
    # Close loop explicitly
    out.append(out[0])
    out.append(out[1])
    return out


def plan_easyeda_writeback(
    live_board: dict,
    target_route: dict,
    *,
    overrides: dict | None = None,
    protect_gnd: bool = True,
    authorize_gnd: bool = False,
    tol_mm: float = 0.005,
) -> dict:
    """Compute minimal atomic EasyEDA Pro writeback plan in both mm and EasyEDA mil coordinates."""
    base_plan = plan_writeback(
        live_board,
        target_route,
        overrides=overrides,
        protect_gnd=protect_gnd,
        authorize_gnd=authorize_gnd,
        tol_mm=tol_mm,
    )
    ox_mil, oy_mil = (float(live_board.get("origin_mil", [0.0, 0.0])[0]), float(live_board.get("origin_mil", [0.0, 0.0])[1]))

    def to_mx(x_mm: float) -> float:
        return _r4(ox_mil + x_mm / MIL)

    def to_my(y_mm: float) -> float:
        return _r4(oy_mil + y_mm / MIL)

    def to_mw(w_mm: float) -> float:
        return _r4(w_mm / MIL)

    add_lines = []
    for mm in base_plan["add_tracks"]:
        add_lines.append(
            {
                "layer": mm["layer"],
                "layerId": _layer_to_easyeda_id(live_board, mm["layer"]),
                "net": mm["net"],
                "startX": to_mx(mm["x1"]),
                "startY": to_my(mm["y1"]),
                "endX": to_mx(mm["x2"]),
                "endY": to_my(mm["y2"]),
                "width": to_mw(mm["w"]),
                "mm": mm,
            }
        )

    add_arcs = []
    for mm in base_plan["add_arcs"]:
        lid = _layer_to_easyeda_id(live_board, mm["layer"])
        for sx, sy, ex, ey, ang in center_arc_to_endpoints(mm["cx"], mm["cy"], mm["r"], mm["sa"], mm["ea"]):
            add_arcs.append(
                {
                    "layer": mm["layer"],
                    "layerId": lid,
                    "net": mm["net"],
                    "startX": to_mx(sx),
                    "startY": to_my(sy),
                    "endX": to_mx(ex),
                    "endY": to_my(ey),
                    "angle": _r4(ang),
                    "width": to_mw(mm["w"]),
                    "mm": mm,
                }
            )

    add_vias = []
    for mm in base_plan["add_vias"]:
        add_vias.append(
            {
                "net": mm["net"],
                "centerX": to_mx(mm["x"]),
                "centerY": to_my(mm["y"]),
                "viaDiameter": to_mw(mm["d"]),
                "holeDiameter": to_mw(mm["h"]),
                "mm": mm,
            }
        )

    add_fills = []
    for mm in base_plan["add_regions"]:
        lid = _layer_to_easyeda_id(live_board, mm["layer"])
        poly = encode_single_polygon_mil(mm["pts"], ox_mil, oy_mil)
        if poly:
            add_fills.append(
                {
                    "layer": mm["layer"],
                    "layerId": lid,
                    "net": mm["net"],
                    "path": [poly],
                    "width": 0.2,
                    "fillStyle": "SOLID",
                    "mm": mm,
                }
            )

    return {
        "eda": "easyeda-pro",
        "origin_mil": [ox_mil, oy_mil],
        "add_lines": add_lines,
        "del_tracks": base_plan["del_tracks"],
        "add_arcs": add_arcs,
        "del_arcs": base_plan["del_arcs"],
        "add_vias": add_vias,
        "del_vias": base_plan["del_vias"],
        "add_fills": add_fills,
        "del_regions": base_plan["del_regions"],
        "skipped_frozen_nets": base_plan["skipped_frozen_nets"],
        "gnd_protected": base_plan.get("gnd_protected", protect_gnd and not authorize_gnd),
    }


def find_easyeda_executable() -> str | None:
    """Locate local `lceda-pro` or `easyeda-pro` desktop CLI executable."""
    for name in ("lceda-pro", "easyeda-pro"):
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in (
        r"C:\Program Files\lceda-pro\lceda-pro.exe",
        r"C:\Program Files\easyeda-pro\easyeda-pro.exe",
        r"C:\Program Files (x86)\lceda-pro\lceda-pro.exe",
        r"C:\Program Files (x86)\easyeda-pro\easyeda-pro.exe",
        "/Applications/lceda-pro.app/Contents/MacOS/lceda-pro",
        "/Applications/easyeda-pro.app/Contents/MacOS/easyeda-pro",
    ):
        if Path(cand).exists():
            return cand
    return None


def validate_epcb_file(epcb_path: str | Path, *, lceda_exe: str | None = None, timeout_s: int = 30) -> dict:
    """Run official `lceda-pro format validate --file <path>` and return parsed JSON result."""
    exe = lceda_exe or find_easyeda_executable()
    if not exe:
        return {"ok": False, "error": "EasyEDA Pro / JLCEDA Pro executable not found"}
    r = subprocess.run(
        [exe, "format", "validate", "--file", str(Path(epcb_path).resolve())],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    raw = (r.stdout or "").strip() or (r.stderr or "").strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    return {"ok": r.returncode == 0, "returncode": r.returncode, "output": raw}


def patch_epcb_file(
    src_epcb: str | Path,
    dst_epcb: str | Path,
    live_board: dict,
    target_route: dict,
    *,
    overrides: dict | None = None,
    protect_gnd: bool = True,
    authorize_gnd: bool = False,
    tol_mm: float = 0.005,
    validate: bool = False,
    lceda_exe: str | None = None,
) -> dict:
    """Apply minimal incremental copper diff directly to a `.epcb2` / `.epcb` JSON-lines file.

    Strictly preserves non-targeted records (components, pads, outline, rules, pours, frozen nets).
    """
    plan = plan_easyeda_writeback(
        live_board,
        target_route,
        overrides=overrides,
        protect_gnd=protect_gnd,
        authorize_gnd=authorize_gnd,
        tol_mm=tol_mm,
    )
    ox_mil, oy_mil = plan["origin_mil"]
    ox_mm, oy_mm = ox_mil * MIL, oy_mil * MIL
    id_to_layer = {int(L["easyeda_id"]): L["name"] for L in live_board.get("layer_info", []) if "easyeda_id" in L}
    id_to_layer.setdefault(LAYER_TOP, "TOP")
    id_to_layer.setdefault(LAYER_BOT, "BOT")

    # Build multiset deletion budgets keyed by canonical geometry
    del_t_counts: dict[tuple, int] = {}
    for m in plan["del_tracks"]:
        k = canonical_track_key(m["layer"], m["net"], m["x1"], m["y1"], m["x2"], m["y2"], m["w"], tol_mm=tol_mm)
        del_t_counts[k] = del_t_counts.get(k, 0) + 1

    del_a_counts: dict[tuple, int] = {}
    for m in plan["del_arcs"]:
        k = canonical_arc_key(m["layer"], m["net"], m["cx"], m["cy"], m["r"], m["sa"], m["ea"], m["w"], tol_mm=tol_mm)
        del_a_counts[k] = del_a_counts.get(k, 0) + 1

    del_v_counts: dict[tuple, int] = {}
    for m in plan["del_vias"]:
        k = canonical_via_key(m["net"], m["x"], m["y"], m["d"], m["h"], tol_mm=tol_mm)
        del_v_counts[k] = del_v_counts.get(k, 0) + 1

    del_r_counts: dict[tuple, int] = {}
    for m in plan["del_regions"]:
        k = canonical_region_key(m["layer"], m["net"], m["pts"], tol_mm=tol_mm)
        del_r_counts[k] = del_r_counts.get(k, 0) + 1

    src_lines = Path(src_epcb).read_text(encoding="utf-8", errors="replace").splitlines()
    kept_lines: list[str] = []
    max_ticket = 1
    used_ids: set[str] = set()
    deleted = {"LINE": 0, "ARC": 0, "VIA": 0, "FILL": 0}

    for ln in src_lines:
        if "||" not in ln:
            kept_lines.append(ln)
            continue
        h_str, b_str = ln.split("||", 1)
        idx = b_str.rfind("}")
        if idx == -1:
            kept_lines.append(ln)
            continue
        try:
            h = json.loads(h_str)
            b = json.loads(b_str[: idx + 1])
        except json.JSONDecodeError:
            kept_lines.append(ln)
            continue

        tkt = h.get("ticket")
        if isinstance(tkt, int) and tkt > max_ticket:
            max_ticket = tkt
        if isinstance(h.get("id"), str):
            used_ids.add(h["id"])

        rtype = h.get("type")
        drop = False
        if rtype == "LINE" and del_t_counts:
            lid = int(b.get("layerId", 0) or 0)
            if lid in id_to_layer:
                k = canonical_track_key(
                    id_to_layer[lid],
                    str(b.get("netName") or ""),
                    float(b["startX"]) * MIL - ox_mm,
                    float(b["startY"]) * MIL - oy_mm,
                    float(b["endX"]) * MIL - ox_mm,
                    float(b["endY"]) * MIL - oy_mm,
                    float(b.get("width", 10.0)) * MIL,
                    tol_mm=tol_mm,
                )
                if del_t_counts.get(k, 0) > 0:
                    del_t_counts[k] -= 1
                    deleted["LINE"] += 1
                    drop = True
        elif rtype == "ARC" and del_a_counts:
            lid = int(b.get("layerId", 0) or 0)
            if lid in id_to_layer:
                info = arc_endpoints_to_center(
                    float(b["startX"]) * MIL - ox_mm,
                    float(b["startY"]) * MIL - oy_mm,
                    float(b["endX"]) * MIL - ox_mm,
                    float(b["endY"]) * MIL - oy_mm,
                    float(b.get("angle", 0.0)),
                )
                if info:
                    cx, cy, rad, sa, ea = info
                    k = canonical_arc_key(
                        id_to_layer[lid],
                        str(b.get("netName") or ""),
                        cx, cy, rad, sa, ea,
                        float(b.get("width", 10.0)) * MIL,
                        tol_mm=tol_mm,
                    )
                    if del_a_counts.get(k, 0) > 0:
                        del_a_counts[k] -= 1
                        deleted["ARC"] += 1
                        drop = True
        elif rtype == "VIA" and del_v_counts:
            k = canonical_via_key(
                str(b.get("netName") or ""),
                float(b["centerX"]) * MIL - ox_mm,
                float(b["centerY"]) * MIL - oy_mm,
                float(b.get("viaDiameter", 24.0)) * MIL,
                float(b.get("holeDiameter", 12.0)) * MIL,
                tol_mm=tol_mm,
            )
            if del_v_counts.get(k, 0) > 0:
                del_v_counts[k] -= 1
                deleted["VIA"] += 1
                drop = True
        elif rtype == "FILL" and del_r_counts and str(b.get("fillStyle", "")).upper() == "SOLID":
            lid = int(b.get("layerId", 0) or 0)
            if lid in id_to_layer and b.get("path"):
                pts_mil = decode_single_polygon(b["path"][0])
                pts_mm = [[x * MIL - ox_mm, y * MIL - oy_mm] for x, y in pts_mil]
                k = canonical_region_key(id_to_layer[lid], str(b.get("netName") or ""), pts_mm, tol_mm=tol_mm)
                if del_r_counts.get(k, 0) > 0:
                    del_r_counts[k] -= 1
                    deleted["FILL"] += 1
                    drop = True

        if not drop:
            kept_lines.append(ln)

    def _new_id() -> str:
        while True:
            cid = secrets.token_hex(8)
            if cid not in used_ids:
                used_ids.add(cid)
                return cid

    def _emit(rtype: str, body: dict) -> str:
        nonlocal max_ticket
        max_ticket += 1
        hdr = {"type": rtype, "ticket": max_ticket, "id": _new_id()}
        return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    added_lines: list[str] = []
    for tr in plan["add_lines"]:
        added_lines.append(
            _emit(
                "LINE",
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": tr["net"],
                    "layerId": tr["layerId"],
                    "startX": tr["startX"],
                    "startY": tr["startY"],
                    "endX": tr["endX"],
                    "endY": tr["endY"],
                    "width": tr["width"],
                    "locked": False,
                    "zIndex": None,
                },
            )
        )
    for ar in plan["add_arcs"]:
        added_lines.append(
            _emit(
                "ARC",
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": ar["net"],
                    "layerId": ar["layerId"],
                    "startX": ar["startX"],
                    "startY": ar["startY"],
                    "endX": ar["endX"],
                    "endY": ar["endY"],
                    "angle": ar["angle"],
                    "width": ar["width"],
                    "arcType": "DOT",
                    "locked": False,
                    "zIndex": None,
                },
            )
        )
    for v in plan["add_vias"]:
        added_lines.append(
            _emit(
                "VIA",
                {
                    "partitionId": "",
                    "groupId": 0,
                    "netName": v["net"],
                    "ruleName": "",
                    "centerX": v["centerX"],
                    "centerY": v["centerY"],
                    "holeDiameter": v["holeDiameter"],
                    "viaDiameter": v["viaDiameter"],
                    "viaType": "NORMAL",
                    "topSolderExpansion": None,
                    "bottomSolderExpansion": None,
                    "locked": False,
                },
            )
        )
    for fl in plan["add_fills"]:
        added_lines.append(
            _emit(
                "FILL",
                {
                    "partitionId": "",
                    "groupId": 0,
                    "layerId": fl["layerId"],
                    "locked": False,
                    "zIndex": None,
                    "netName": fl["net"],
                    "width": fl["width"],
                    "fillStyle": "SOLID",
                    "path": fl["path"],
                    "isBridgingCopper": False,
                    "networkList": [],
                    "refs": [],
                    "specialColor": "",
                },
            )
        )

    out_path = Path(dst_epcb)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text("\n".join(kept_lines + added_lines) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp_path, out_path)

    result: dict[str, Any] = {
        "output": str(out_path.resolve()),
        "deleted": deleted,
        "added": {
            "LINE": len(plan["add_lines"]),
            "ARC": len(plan["add_arcs"]),
            "VIA": len(plan["add_vias"]),
            "FILL": len(plan["add_fills"]),
        },
        "skipped_frozen_nets": plan["skipped_frozen_nets"],
    }
    if validate:
        result["validation"] = validate_epcb_file(out_path, lceda_exe=lceda_exe)
    return result


def build_invoke_writeback_js(plan: dict) -> str:
    """Generate a self-contained async JS body for `lceda-pro invoke --session <id>` batch writeback.

    Executes planned multiset deletions (`del_tracks`, `del_arcs`, `del_vias`, `del_regions`)
    before creating new copper primitives so re-routed cloud/live nets do not leave duplicate
    stale copper behind.
    """
    ox_mil, oy_mil = (
        float((plan.get("origin_mil") or [0.0, 0.0])[0]),
        float((plan.get("origin_mil") or [0.0, 0.0])[1]),
    )

    def to_mx(x_mm: float) -> float:
        return _r4(ox_mil + float(x_mm) / MIL)

    def to_my(y_mm: float) -> float:
        return _r4(oy_mil + float(y_mm) / MIL)

    def to_mw(w_mm: float) -> float:
        return _r4(float(w_mm) / MIL)

    del_lines = [
        {
            "layer": str(m["layer"]),
            "layerId": m.get("layerId"),
            "net": str(m.get("net") or ""),
            "startX": to_mx(m["x1"]),
            "startY": to_my(m["y1"]),
            "endX": to_mx(m["x2"]),
            "endY": to_my(m["y2"]),
            "width": to_mw(m["w"]),
        }
        for m in (plan.get("del_tracks") or [])
    ]
    del_arcs = []
    for m in plan.get("del_arcs") or []:
        for sx, sy, ex, ey, ang in center_arc_to_endpoints(m["cx"], m["cy"], m["r"], m["sa"], m["ea"]):
            del_arcs.append(
                {
                    "layer": str(m["layer"]),
                    "layerId": m.get("layerId"),
                    "net": str(m.get("net") or ""),
                    "startX": to_mx(sx),
                    "startY": to_my(sy),
                    "endX": to_mx(ex),
                    "endY": to_my(ey),
                    "angle": _r4(ang),
                    "width": to_mw(m["w"]),
                }
            )
    del_vias = [
        {
            "net": str(m.get("net") or ""),
            "centerX": to_mx(m["x"]),
            "centerY": to_my(m["y"]),
            "viaDiameter": to_mw(m["d"]),
            "holeDiameter": to_mw(m["h"]),
        }
        for m in (plan.get("del_vias") or [])
    ]
    del_fills = []
    for m in plan.get("del_regions") or []:
        pts_mm = m.get("pts") or []
        if len(pts_mm) >= 3:
            xs = [to_mx(pt[0]) for pt in pts_mm]
            ys = [to_my(pt[1]) for pt in pts_mm]
            del_fills.append(
                {
                    "layer": str(m["layer"]),
                    "layerId": m.get("layerId"),
                    "net": str(m.get("net") or ""),
                    "minX": min(xs),
                    "minY": min(ys),
                    "maxX": max(xs),
                    "maxY": max(ys),
                }
            )

    payload = json.dumps(
        {
            "del_lines": del_lines,
            "del_arcs": del_arcs,
            "del_vias": del_vias,
            "del_fills": del_fills,
            "add_lines": plan.get("add_lines", []),
            "add_arcs": plan.get("add_arcs", []),
            "add_vias": plan.get("add_vias", []),
            "add_fills": plan.get("add_fills", []),
        },
        ensure_ascii=False,
    )
    return f"""const PLAN = {payload};
const deleted = {{ lines: 0, arcs: 0, vias: 0, fills: 0 }};
const created = {{ lines: 0, arcs: 0, vias: 0, fills: 0, deleted, errors: [] }};
const TOL_MIL = 0.4;

const layerNameToId = {{ TOP: 1, BOT: 2 }};
if ((PLAN.del_lines.length || PLAN.del_arcs.length || PLAN.del_fills.length) && eda.pcb_Layer?.getAllLayers) {{
  try {{
    const allL = await eda.pcb_Layer.getAllLayers();
    const inners = allL
      .filter(L => (L.layerStatus ?? 1) && Number(L.id) >= 15 && Number(L.id) <= 46)
      .map(L => Number(L.id))
      .sort((a, b) => a - b);
    inners.forEach((lid, idx) => {{ layerNameToId['L' + (idx + 2)] = lid; }});
  }} catch (_) {{}}
}}
const resolveLayerId = (item) => Number(item.layerId || layerNameToId[item.layer] || 0);
const near = (a, b, tol = TOL_MIL) => Math.abs(Number(a) - Number(b)) <= tol;

if (PLAN.del_lines.length && eda.pcb_PrimitiveLine?.getAll && eda.pcb_PrimitiveLine?.delete) {{
  try {{
    const liveLines = await eda.pcb_PrimitiveLine.getAll();
    const used = new Uint8Array(PLAN.del_lines.length);
    const ids = [];
    for (const l of liveLines) {{
      const lid = Number(l.getState_Layer());
      const net = String(l.getState_Net() || '');
      const x1 = l.getState_StartX(), y1 = l.getState_StartY();
      const x2 = l.getState_EndX(), y2 = l.getState_EndY();
      const w = l.getState_LineWidth();
      for (let i = 0; i < PLAN.del_lines.length; i++) {{
        if (used[i]) continue;
        const d = PLAN.del_lines[i];
        if (resolveLayerId(d) !== lid || d.net !== net || !near(d.width, w)) continue;
        const fwd = near(d.startX, x1) && near(d.startY, y1) && near(d.endX, x2) && near(d.endY, y2);
        const rev = near(d.startX, x2) && near(d.startY, y2) && near(d.endX, x1) && near(d.endY, y1);
        if (fwd || rev) {{
          used[i] = 1;
          ids.push(l.getState_PrimitiveId());
          break;
        }}
      }}
    }}
    if (ids.length) {{
      await eda.pcb_PrimitiveLine.delete(ids);
      deleted.lines = ids.length;
    }}
  }} catch (err) {{
    created.errors.push({{ kind: 'del_lines', error: String(err) }});
  }}
}}

if (PLAN.del_arcs.length && eda.pcb_PrimitiveArc?.getAll && eda.pcb_PrimitiveArc?.delete) {{
  try {{
    const liveArcs = await eda.pcb_PrimitiveArc.getAll();
    const used = new Uint8Array(PLAN.del_arcs.length);
    const ids = [];
    for (const a of liveArcs) {{
      const lid = Number(a.getState_Layer());
      const net = String(a.getState_Net() || '');
      const x1 = a.getState_StartX(), y1 = a.getState_StartY();
      const x2 = a.getState_EndX(), y2 = a.getState_EndY();
      const ang = a.getState_ArcAngle(), w = a.getState_LineWidth();
      for (let i = 0; i < PLAN.del_arcs.length; i++) {{
        if (used[i]) continue;
        const d = PLAN.del_arcs[i];
        if (resolveLayerId(d) !== lid || d.net !== net || !near(d.width, w)) continue;
        const fwd = near(d.startX, x1) && near(d.startY, y1) && near(d.endX, x2) && near(d.endY, y2) && near(d.angle, ang, 1.0);
        const rev = near(d.startX, x2) && near(d.startY, y2) && near(d.endX, x1) && near(d.endY, y1) && near(-d.angle, ang, 1.0);
        if (fwd || rev) {{
          used[i] = 1;
          ids.push(a.getState_PrimitiveId());
          break;
        }}
      }}
    }}
    if (ids.length) {{
      await eda.pcb_PrimitiveArc.delete(ids);
      deleted.arcs = ids.length;
    }}
  }} catch (err) {{
    created.errors.push({{ kind: 'del_arcs', error: String(err) }});
  }}
}}

if (PLAN.del_vias.length && eda.pcb_PrimitiveVia?.getAll && eda.pcb_PrimitiveVia?.delete) {{
  try {{
    const liveVias = await eda.pcb_PrimitiveVia.getAll();
    const used = new Uint8Array(PLAN.del_vias.length);
    const ids = [];
    for (const v of liveVias) {{
      const net = String(v.getState_Net() || '');
      const cx = v.getState_X(), cy = v.getState_Y();
      const vd = v.getState_Diameter(), hd = v.getState_HoleDiameter();
      for (let i = 0; i < PLAN.del_vias.length; i++) {{
        if (used[i]) continue;
        const d = PLAN.del_vias[i];
        if (d.net === net && near(d.centerX, cx) && near(d.centerY, cy) && near(d.viaDiameter, vd) && near(d.holeDiameter, hd)) {{
          used[i] = 1;
          ids.push(v.getState_PrimitiveId());
          break;
        }}
      }}
    }}
    if (ids.length) {{
      await eda.pcb_PrimitiveVia.delete(ids);
      deleted.vias = ids.length;
    }}
  }} catch (err) {{
    created.errors.push({{ kind: 'del_vias', error: String(err) }});
  }}
}}

if (PLAN.del_fills.length && eda.pcb_PrimitiveFill?.getAll && eda.pcb_PrimitiveFill?.delete) {{
  try {{
    const liveFills = await eda.pcb_PrimitiveFill.getAll();
    const used = new Uint8Array(PLAN.del_fills.length);
    const ids = [];
    for (const f of liveFills) {{
      const lid = Number(f.getState_Layer ? f.getState_Layer() : 0);
      const net = String(f.getState_Net ? (f.getState_Net() || '') : '');
      const polyObj = f.getState_ComplexPolygon ? f.getState_ComplexPolygon() : null;
      const src = polyObj && polyObj.getSource ? polyObj.getSource() : null;
      let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
      const walk = (arr) => {{
        if (!Array.isArray(arr)) return;
        for (let k = 0; k < arr.length; k++) {{
          if (Array.isArray(arr[k])) walk(arr[k]);
          else if (typeof arr[k] === 'number' && typeof arr[k + 1] === 'number') {{
            const px = arr[k], py = arr[k + 1];
            if (px < minX) minX = px;
            if (px > maxX) maxX = px;
            if (py < minY) minY = py;
            if (py > maxY) maxY = py;
            k += 1;
          }}
        }}
      }};
      walk(src);
      for (let i = 0; i < PLAN.del_fills.length; i++) {{
        if (used[i]) continue;
        const d = PLAN.del_fills[i];
        if (resolveLayerId(d) !== lid || d.net !== net) continue;
        if (Number.isFinite(minX) && near(d.minX, minX, 0.8) && near(d.minY, minY, 0.8) && near(d.maxX, maxX, 0.8) && near(d.maxY, maxY, 0.8)) {{
          used[i] = 1;
          ids.push(f.getState_PrimitiveId());
          break;
        }}
      }}
    }}
    if (ids.length) {{
      await eda.pcb_PrimitiveFill.delete(ids);
      deleted.fills = ids.length;
    }}
  }} catch (err) {{
    created.errors.push({{ kind: 'del_fills', error: String(err) }});
  }}
}}

for (const t of PLAN.add_lines) {{
  try {{
    await eda.pcb_PrimitiveLine.create(t.net, t.layerId, t.startX, t.startY, t.endX, t.endY, t.width, false);
    created.lines += 1;
  }} catch (err) {{
    created.errors.push({{ kind: 'line', item: t, error: String(err) }});
  }}
}}

for (const a of PLAN.add_arcs) {{
  try {{
    await eda.pcb_PrimitiveArc.create(a.net, a.layerId, a.startX, a.startY, a.endX, a.endY, a.angle, a.width, 1, false);
    created.arcs += 1;
  }} catch (err) {{
    created.errors.push({{ kind: 'arc', item: a, error: String(err) }});
  }}
}}

for (const v of PLAN.add_vias) {{
  try {{
    await eda.pcb_PrimitiveVia.create(v.net, v.centerX, v.centerY, v.holeDiameter, v.viaDiameter, 0, null, null, false);
    created.vias += 1;
  }} catch (err) {{
    created.errors.push({{ kind: 'via', item: v, error: String(err) }});
  }}
}}

for (const f of PLAN.add_fills) {{
  try {{
    const poly = eda.pcb_MathPolygon.createComplexPolygon(f.path);
    await eda.pcb_PrimitiveFill.create(f.layerId, poly, f.net, 0, f.width || 0.2, false);
    created.fills += 1;
  }} catch (err) {{
    created.errors.push({{ kind: 'fill', item: f, error: String(err) }});
  }}
}}

try {{
  if (eda.pcb_Document?.zoomToBoardOutline) {{
    await eda.pcb_Document.zoomToBoardOutline();
  }} else if (eda.dmt_EditorControl?.zoomToAllPrimitives) {{
    await eda.dmt_EditorControl.zoomToAllPrimitives();
  }}
}} catch (_) {{}}

return created;
"""


def build_readback_js() -> str:
    """Generate an async JS body for `lceda-pro invoke --session <id>` that dumps a live PCB snapshot.

    Compatible with EasyEDA Pro / JLCEDA Pro V4.1.128+ (`getState_Pad()`, `getState_Hole()`,
    `getState_Footprint()`, `getState_ManufacturerId()`, `getState_SupplierId()`, `getState_AddIntoBom()`)
    with fallbacks for legacy getters.
    """
    return """const layers = (await eda.pcb_Layer.getAllLayers()).map(L => ({
  id: L.id, name: L.name, layerStatus: L.layerStatus
}));
const parsePadGeom = (p) => {
  let shape = 'rect', w = 0, h = 0;
  if (p.getState_Pad) {
    const ps = p.getState_Pad();
    if (Array.isArray(ps) && ps.length >= 2) {
      const kind = String(ps[0] || '').toUpperCase();
      w = Number(ps[1]) || 0;
      h = Number(ps.length >= 3 && typeof ps[2] === 'number' ? ps[2] : ps[1]) || w;
      if (kind === 'ELLIPSE' || kind === 'ROUND' || kind === 'CIRCLE') {
        shape = Math.abs(w - h) <= 1e-4 ? 'round' : 'oval';
      } else if (kind === 'OVAL') {
        shape = 'oval';
      } else if (kind === 'POLYGON') {
        shape = 'polygon';
      }
    } else if (ps && typeof ps === 'object') {
      w = Number(ps.width ?? ps.w ?? 0) || 0;
      h = Number(ps.height ?? ps.h ?? w) || w;
    }
  }
  if (w <= 0 && p.getState_Width) w = Number(p.getState_Width()) || 0;
  if (h <= 0 && p.getState_Height) h = Number(p.getState_Height()) || w;
  let hole = 0;
  if (p.getState_Hole) {
    const hs = p.getState_Hole();
    if (Array.isArray(hs) && hs.length >= 2) {
      hole = Number(hs[1]) || 0;
    } else if (hs && typeof hs === 'object') {
      hole = Number(hs.diameter ?? hs.width ?? hs.holeDiameter ?? 0) || 0;
    }
  }
  if (hole <= 0 && p.getState_HoleDiameter) hole = Number(p.getState_HoleDiameter()) || 0;
  return { shape, w, h, hole };
};
const rawComps = await eda.pcb_PrimitiveComponent.getAll();
const components = [];
for (const c of rawComps) {
  const cid = c.getState_PrimitiveId();
  const pins = await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cid) || [];
  let fpName = c.getState_FootprintName ? (c.getState_FootprintName() || '') : '';
  if (!fpName && c.getState_Footprint) {
    const fpObj = c.getState_Footprint();
    fpName = (fpObj && (fpObj.title || fpObj.name || fpObj.uuid)) ? String(fpObj.title || fpObj.name || fpObj.uuid) : '';
  }
  const addBom = c.getState_AddIntoBom ? c.getState_AddIntoBom() : true;
  components.push({
    id: cid,
    designator: c.getState_Designator(),
    footprint: fpName,
    comment: c.getState_Name ? (c.getState_Name() || '') : '',
    mpn: c.getState_ManufacturerId ? (c.getState_ManufacturerId() || '') : '',
    part_code: c.getState_SupplierId ? (c.getState_SupplierId() || '') : '',
    dnp: addBom === false || String(addBom).toLowerCase() === 'no',
    layer: c.getState_Layer(),
    x: c.getState_X(),
    y: c.getState_Y(),
    rotation: c.getState_Rotation(),
    locked: Boolean(c.getState_PrimitiveLock && c.getState_PrimitiveLock()),
    pads: pins.map(p => {
      const pg = parsePadGeom(p);
      return {
        pin: String(p.getState_PadNumber ? p.getState_PadNumber() : ''),
        net: String(p.getState_Net ? (p.getState_Net() || '') : ''),
        layer: p.getState_Layer(),
        x: p.getState_X(),
        y: p.getState_Y(),
        rotation: p.getState_Rotation ? p.getState_Rotation() : 0,
        w: pg.w,
        h: pg.h,
        hole: pg.hole,
        shape: pg.shape
      };
    })
  });
}
const lines = (await eda.pcb_PrimitiveLine.getAll()).map(l => ({
  id: l.getState_PrimitiveId(),
  net: l.getState_Net() || '',
  layer: l.getState_Layer(),
  x1: l.getState_StartX(), y1: l.getState_StartY(),
  x2: l.getState_EndX(), y2: l.getState_EndY(),
  w: l.getState_LineWidth()
}));
const arcs = (await eda.pcb_PrimitiveArc.getAll()).map(a => ({
  id: a.getState_PrimitiveId(),
  net: a.getState_Net() || '',
  layer: a.getState_Layer(),
  x1: a.getState_StartX(), y1: a.getState_StartY(),
  x2: a.getState_EndX(), y2: a.getState_EndY(),
  angle: a.getState_ArcAngle(),
  w: a.getState_LineWidth()
}));
const vias = (await eda.pcb_PrimitiveVia.getAll()).map(v => ({
  id: v.getState_PrimitiveId(),
  net: v.getState_Net() || '',
  x: v.getState_X(), y: v.getState_Y(),
  d: v.getState_Diameter(), h: v.getState_HoleDiameter()
}));
return { layers, components, lines, arcs, vias, fills: [], outline: [], cutouts: [] };
"""


def verify_easyeda_readback(
    expected_route: dict,
    readback_board: dict,
    *,
    nets: set[str] | None = None,
    tol_mm: float = 0.01,
) -> dict:
    """Verify EasyEDA post-writeback readback against expected copper.

    Delegates to `verify_readback` and additionally reconciles EasyEDA's documented native
    line-splitting on intersections via Shapely geometric containment when exact segment keys differ.
    """
    res = verify_readback(expected_route, readback_board, nets=nets, tol_mm=tol_mm)
    if res["ok"] or not res["missing"]:
        return res

    # Reconcile tracks that EasyEDA natively split at intersections into collinear sub-segments
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    rb_by_key: dict[tuple[str, str], list] = {}
    for t in readback_board.get("tracks", []):
        lay, net, x1, y1, x2, y2, w = t[:7]
        if nets and net not in nets:
            continue
        rb_by_key.setdefault((lay, net), []).append(LineString([(x1, y1), (x2, y2)]).buffer(w / 2.0 + tol_mm))

    rb_unions = {k: unary_union(geoms) for k, geoms in rb_by_key.items()}
    still_missing = []
    reconciled_splits = 0
    for item in res["missing"]:
        if item.get("kind") == "track":
            lay, net = item["layer"], item["net"]
            u = rb_unions.get((lay, net))
            seg = LineString([(item["x1"], item["y1"]), (item["x2"], item["y2"])])
            if u is not None and u.covers(seg):
                reconciled_splits += 1
                continue
        still_missing.append(item)

    if reconciled_splits == 0:
        return res

    res = dict(res)
    res["missing"] = still_missing
    res["reconciled_split_tracks"] = reconciled_splits
    res["diff"] = (len(still_missing), len(res["extra"]))
    res["ok"] = len(still_missing) == 0 and len(res["extra"]) == 0
    return res
