"""Offline EasyEDA Pro / JLCEDA Pro PCB parser -> canonical pcbtwin `board.json`.

Supports all 4 EasyEDA Pro input formats transparently:
  1. `.eprj3` folder project (`.epcb2`/`.epcb` + `.efoo2`/`.efoo` footprints)
  2. `.epro2` ZIP archive (multi-document `.epru` stream with embedded FOOTPRINT + PCB docs)
  3. Standalone `.epcb` / `.epcb2` JSON-lines file (with optional `--footprints-dir`)
  4. Live editor snapshot JSON exported via `lceda-pro invoke` (works for cloud projects too)

Coordinate & unit conventions (verified against JLCEDA Pro 4.1.126 `doc format` & real boards):
  - EasyEDA PCB domain stores coordinates & widths in `1 mil = 0.0254 mm`, angles in CCW degrees.
  - TOP component (`layerId == 1`): abs = (cx, cy) + R(+angle) * (+lx, +ly), arot = (angle + padAngle) % 360.
  - BOT component (`layerId == 2`): abs = (cx, cy) + R(+angle) * (+lx, -ly), arot = (angle - padAngle) % 360.
  - Output `board.json` uses the exact pcbtwin canonical contract: board outline bbox center as (0, 0),
    units mm, Y-up, with component-local `(lx, ly, lrot)` normalized to pcbtwin's universal `vrot / mirror`
    transform so `route_check`, `padfix`, `arcify`, `finalize`, `region_taper`, `audit`, `hv_creepage`,
    `body_3d`, and `gnd_solve` work identically across Altium and EasyEDA Pro.
"""
from __future__ import annotations

import collections
import json
import math
import os
import zipfile
from pathlib import Path
from typing import Any

MIL = 0.0254  # 1 mil -> mm

# EasyEDA Pro ELayerCode constants
LAYER_TOP = 1
LAYER_BOT = 2
LAYER_TOP_SILK = 3
LAYER_BOT_SILK = 4
LAYER_OUTLINE = 11
LAYER_MULTI = 12
LAYER_INNER_START = 15
LAYER_INNER_END = 46


def _r4(v: float) -> float:
    return round(float(v), 4)


def parse_json_lines_records(text: str) -> list[tuple[dict, dict]]:
    """Parse EasyEDA Pro `{"type":...}||{...}` lines into `(header, body)` pairs."""
    out: list[tuple[dict, dict]] = []
    for raw_line in text.splitlines():
        if "||" not in raw_line:
            continue
        h_str, b_str = raw_line.split("||", 1)
        idx = b_str.rfind("}")
        if idx == -1:
            continue
        try:
            h = json.loads(h_str)
            b = json.loads(b_str[: idx + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(h, dict) and isinstance(b, dict):
            out.append((h, b))
    return out


def split_multi_doc_stream(text: str) -> list[dict]:
    """Split a `.epru` multi-document stream into `[{"head": ..., "records": [(h, b), ...]}]`."""
    docs: list[dict] = []
    cur: dict | None = None
    for h, b in parse_json_lines_records(text):
        if h.get("type") == "DOCHEAD":
            cur = {"head": b, "records": []}
            docs.append(cur)
        elif cur is not None:
            cur["records"].append((h, b))
    return docs


def arc_endpoints_to_center(
    sx: float, sy: float, ex: float, ey: float, angle_deg: float
) -> tuple[float, float, float, float, float] | None:
    """Convert EasyEDA two-point arc `(sx, sy, ex, ey, angle_deg)` to `(cx, cy, r, sa_ccw, ea_ccw)`.

    `angle_deg` is CCW positive, CW negative, `0 < |angle_deg| < 360`.
    Returns CCW start/end angles in `[0, 360)` matching `pcbtwin`'s canonical arc convention.
    """
    if not angle_deg or abs(angle_deg) >= 360.0 - 1e-6:
        return None
    dx, dy = ex - sx, ey - sy
    chord = math.hypot(dx, dy)
    if chord < 1e-9:
        return None
    half = math.radians(angle_deg) / 2.0
    sin_h = math.sin(half)
    if abs(sin_h) < 1e-9:
        return None
    rad = chord / (2.0 * abs(sin_h))
    mx, my = (sx + ex) / 2.0, (sy + ey) / 2.0
    # Left unit normal to chord vector (dx, dy)
    nx, ny = -dy / chord, dx / chord
    h = (chord / 2.0) / math.tan(half)
    cx = mx + nx * h
    cy = my + ny * h
    a0 = math.degrees(math.atan2(sy - cy, sx - cx)) % 360.0
    a1 = math.degrees(math.atan2(ey - cy, ex - cx)) % 360.0
    if angle_deg > 0:
        return (cx, cy, rad, a0, a1)
    return (cx, cy, rad, a1, a0)


def _sample_arc_points(
    sx: float, sy: float, ex: float, ey: float, angle_deg: float, step_deg: float = 12.0
) -> list[tuple[float, float]]:
    """Return intermediate points (excluding start, including end) along a two-point arc."""
    info = arc_endpoints_to_center(sx, sy, ex, ey, angle_deg)
    if info is None:
        return [(ex, ey)]
    cx, cy, rad, _, _ = info
    a0 = math.atan2(sy - cy, sx - cx)
    sw = math.radians(angle_deg)
    n = max(2, int(math.ceil(abs(angle_deg) / step_deg)))
    pts = [
        (cx + rad * math.cos(a0 + sw * k / n), cy + rad * math.sin(a0 + sw * k / n))
        for k in range(1, n)
    ]
    pts.append((ex, ey))
    return pts


def decode_single_polygon(poly: list, *, arc_scale: float = 1.0) -> list[tuple[float, float]]:
    """Decode an EasyEDA `TPcbSinglePolygon` flat array (mil) into a list of `(x, y)` points (mil).

    `arc_scale` converts stored `ARC`/`CARC` sweep angles to degrees (default ``1.0``
    for `POURED`/`FILL`/`POLY`/`REGION`; negative-plane `LAYER_FILL` stores tenths of
    a degree and passes ``arc_scale=0.1``).
    """
    if not isinstance(poly, list) or not poly:
        return []
    head = poly[0]
    if head == "R" and len(poly) >= 5:
        # ["R", x, y, width, height, rot?, cornerRadius?] (x, y is top-left in EasyEDA)
        x, y, w, h = float(poly[1]), float(poly[2]), float(poly[3]), float(poly[4])
        rot = float(poly[5]) if len(poly) >= 6 and poly[5] is not None else 0.0
        cr_raw = float(poly[6]) if len(poly) >= 7 and poly[6] is not None else 0.0
        # Local corners relative to top-left (y goes downward by h in EasyEDA R spec)
        if cr_raw > 1e-6 and abs(w) > 1e-9 and abs(h) > 1e-9:
            sx = 1.0 if w >= 0.0 else -1.0
            sy = -1.0 if h >= 0.0 else 1.0
            aw, ah = abs(w), abs(h)
            rr = min(cr_raw, aw / 2.0, ah / 2.0)
            segs_per_corner = 8
            corners = (
                (aw - rr, rr, -math.pi / 2.0, 0.0),
                (aw - rr, ah - rr, 0.0, math.pi / 2.0),
                (rr, ah - rr, math.pi / 2.0, math.pi),
                (rr, rr, math.pi, 1.5 * math.pi),
            )
            raw = []
            for ccx, ccy, a_start, a_end in corners:
                for k in range(segs_per_corner + 1):
                    ang = a_start + (a_end - a_start) * k / segs_per_corner
                    pt = (sx * (ccx + rr * math.cos(ang)), sy * (ccy + rr * math.sin(ang)))
                    if not raw or math.hypot(pt[0] - raw[-1][0], pt[1] - raw[-1][1]) > 1e-9:
                        raw.append(pt)
            if len(raw) >= 2 and math.hypot(raw[0][0] - raw[-1][0], raw[0][1] - raw[-1][1]) <= 1e-9:
                raw.pop()
        else:
            raw = [(0.0, 0.0), (w, 0.0), (w, -h), (0.0, -h)]
        if abs(rot) < 1e-6:
            return [(x + px, y + py) for px, py in raw]
        rad = math.radians(rot)
        c, s = math.cos(rad), math.sin(rad)
        return [(x + px * c - py * s, y + px * s + py * c) for px, py in raw]
    if head == "CIRCLE" and len(poly) >= 4:
        cx, cy, r = float(poly[1]), float(poly[2]), float(poly[3])
        n = 24
        return [
            (cx + r * math.cos(2.0 * math.pi * k / n), cy + r * math.sin(2.0 * math.pi * k / n))
            for k in range(n)
        ]

    # Standard flat sequence: [x0, y0, "L"|"ARC"|"CARC", ...]
    if len(poly) < 2 or not isinstance(poly[0], (int, float)):
        return []
    pts: list[tuple[float, float]] = [(float(poly[0]), float(poly[1]))]
    i = 2
    mode = "L"
    while i < len(poly):
        tok = poly[i]
        if isinstance(tok, str):
            mode = tok.upper()
            i += 1
            continue
        if mode == "L":
            if i + 1 >= len(poly):
                break
            pts.append((float(poly[i]), float(poly[i + 1])))
            i += 2
        elif mode in ("ARC", "CARC"):
            if i + 2 >= len(poly):
                break
            ang = float(poly[i]) * arc_scale
            ex, ey = float(poly[i + 1]), float(poly[i + 2])
            sx, sy = pts[-1]
            pts.extend(_sample_arc_points(sx, sy, ex, ey, ang))
            i += 3
        elif mode == "C":
            # Cubic bezier: x2, y2, x3, y3, x4, y4
            if i + 5 >= len(poly):
                break
            x1, y1 = pts[-1]
            x2, y2, x3, y3, x4, y4 = (float(poly[i + k]) for k in range(6))
            for step in range(1, 9):
                t = step / 8.0
                mt = 1.0 - t
                bx = mt**3 * x1 + 3 * mt**2 * t * x2 + 3 * mt * t**2 * x3 + t**3 * x4
                by = mt**3 * y1 + 3 * mt**2 * t * y2 + 3 * mt * t**2 * y3 + t**3 * y4
                pts.append((bx, by))
            i += 6
        else:
            i += 1
    if len(pts) > 1 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4:
        pts.pop()
    return pts


def _decode_stroke_segments(poly: list) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Decode an EasyEDA stroke path (`fill=False`) into raw-unit line segments.

    Preserves open polylines, closing edges of closed loops (`R`, `CIRCLE`, or
    matching start/end vertices), and sampled `ARC`/`CARC`/`C` segments.
    """
    if not isinstance(poly, list) or not poly:
        return []
    head = poly[0]
    if head in ("R", "CIRCLE"):
        pts = decode_single_polygon(poly)
        if len(pts) < 2:
            return []
        return [(pts[i], pts[(i + 1) % len(pts)]) for i in range(len(pts))]

    if len(poly) < 2 or not isinstance(poly[0], (int, float)):
        return []
    pts = [(float(poly[0]), float(poly[1]))]
    i = 2
    mode = "L"
    while i < len(poly):
        tok = poly[i]
        if isinstance(tok, str):
            mode = tok.upper()
            i += 1
            continue
        if mode == "L":
            if i + 1 >= len(poly):
                break
            pts.append((float(poly[i]), float(poly[i + 1])))
            i += 2
        elif mode in ("ARC", "CARC"):
            if i + 2 >= len(poly):
                break
            ang = float(poly[i])
            ex, ey = float(poly[i + 1]), float(poly[i + 2])
            sx, sy = pts[-1]
            pts.extend(_sample_arc_points(sx, sy, ex, ey, ang))
            i += 3
        elif mode == "C":
            if i + 5 >= len(poly):
                break
            x1, y1 = pts[-1]
            x2, y2, x3, y3, x4, y4 = (float(poly[i + k]) for k in range(6))
            for step in range(1, 9):
                t = step / 8.0
                mt = 1.0 - t
                bx = mt**3 * x1 + 3 * mt**2 * t * x2 + 3 * mt * t**2 * x3 + t**3 * x4
                by = mt**3 * y1 + 3 * mt**2 * t * y2 + 3 * mt * t**2 * y3 + t**3 * y4
                pts.append((bx, by))
            i += 6
        else:
            i += 1

    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for k in range(len(pts) - 1):
        p1, p2 = pts[k], pts[k + 1]
        if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-6:
            segs.append((p1, p2))
    return segs


def _clean_pad_poly_ring(pts_mm: list[tuple[float, float]]) -> list[list[float]] | None:
    """Validate and close-strip a board-mm custom polygon pad ring."""
    clean = _normalize_poly_ring(pts_mm)
    if len(clean) < 3:
        return None
    try:
        from shapely.geometry import Polygon

        poly = Polygon(clean)
        if not poly.is_valid:
            poly = poly.buffer(0)
        parts = _iter_polygons(poly)
        if not parts:
            return None
        best = max(parts, key=lambda g: g.area)
        if best.area <= 1e-6:
            return None
        ring = [[_r4(x), _r4(y)] for x, y in list(best.exterior.coords)[:-1]]
        return ring if len(ring) >= 3 else None
    except Exception:
        return [[_r4(x), _r4(y)] for x, y in clean]


def _extract_pad_dims(fb: dict) -> tuple[str, float, float, float, bool]:
    """Return `(shape, w_mm, h_mm, hole_mm, is_th)` from a `TPcbPad` dict."""
    dp = fb.get("defaultPad") or {}
    ptype = str(dp.get("padType", "RECT")).upper()
    w_mil = float(dp.get("width", 0.0) or 0.0)
    h_mil = float(dp.get("height", 0.0) or 0.0)
    if ptype == "POLYGON" and dp.get("path"):
        poly = decode_single_polygon(dp["path"])
        if poly:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            w_mil = max(xs) - min(xs)
            h_mil = max(ys) - min(ys)
    w_mm = w_mil * MIL
    h_mm = h_mil * MIL
    if ptype == "ELLIPSE":
        shp = "circle" if abs(w_mm - h_mm) < 1e-3 else "oval"
    elif ptype == "OVAL":
        shp = "oval"
    else:
        shp = "rect"
    hole = fb.get("hole") or {}
    hw = float(hole.get("width", 0.0) or 0.0)
    hh = float(hole.get("height", 0.0) or 0.0)
    hole_mm = max(hw, hh) * MIL
    is_plated = fb.get("plated") is not False
    is_th = is_plated and (hole_mm > 1e-6 or fb.get("layerId") == LAYER_MULTI)
    return shp, w_mm, h_mm, hole_mm, is_th


def _append_npth_hole(
    npth_holes: list[dict[str, Any]],
    seen_npth: list[tuple[float, float, float, str, float, float]],
    *,
    ref: str,
    x_mm: float,
    y_mm: float,
    hole_mm: float,
    source: str,
    slot_meta: dict[str, Any] | None = None,
) -> bool:
    """Append a round or slotted NPTH hole record with geometric deduplication."""
    if slot_meta is not None:
        h_shape = "slot"
        s_len = float(slot_meta["slot_length"])
        s_wid = float(slot_meta["slot_width"])
        s_rot = float(slot_meta["slot_rot"]) % 180.0
        r_mm = s_wid / 2.0
    else:
        h_shape = "round"
        s_len = 0.0
        s_wid = 0.0
        s_rot = 0.0
        r_mm = hole_mm / 2.0
    if r_mm <= 1e-6:
        return False
    for ex, ey, er, eshp, eslen, esrot in seen_npth:
        if math.hypot(x_mm - ex, y_mm - ey) > 1e-3 or eshp != h_shape:
            continue
        if abs(r_mm - er) > 1e-3:
            continue
        if h_shape == "slot":
            ang_diff = abs(((s_rot - esrot) + 90.0) % 180.0 - 90.0)
            if abs(s_len - eslen) > 1e-3 or ang_diff > 0.5:
                continue
        return False
    seen_npth.append((x_mm, y_mm, r_mm, h_shape, s_len, s_rot))
    rec: dict[str, Any] = {
        "ref": ref,
        "x": _r4(x_mm),
        "y": _r4(y_mm),
        "r": _r4(r_mm),
        "dia": _r4(2.0 * r_mm),
        "kind": "npth_hole",
        "source": source,
    }
    if slot_meta is not None:
        rec.update(slot_meta)
    npth_holes.append(rec)
    return True


def _extract_slot_meta(fb: dict, arot_deg: float, mir: bool) -> dict[str, Any] | None:
    """Return exact slot capsule metadata ``{hole_shape, slot_length, slot_width, slot_rot}`` if slotted."""
    hole = fb.get("hole") or {}
    if not isinstance(hole, dict):
        return None
    hole_type = str(hole.get("holeType") or "").upper()
    hw_mm = float(hole.get("width", 0.0) or 0.0) * MIL
    hh_mm = float(hole.get("height", 0.0) or 0.0) * MIL
    if hw_mm <= 1e-6 or hh_mm <= 1e-6:
        return None
    slot_len = max(hw_mm, hh_mm)
    slot_wid = min(hw_mm, hh_mm)
    if (hole_type != "SLOT" and abs(hw_mm - hh_mm) <= 1e-3) or (slot_len - slot_wid) <= 1e-3:
        return None
    rel_ang = float(fb.get("relativeAngle", 0.0) or 0.0)
    local_hole_ang = rel_ang + (0.0 if hw_mm >= hh_mm else 90.0)
    slot_rot = ((arot_deg - local_hole_ang) if mir else (arot_deg + local_hole_ang)) % 180.0
    return {
        "hole_shape": "slot",
        "slot_length": _r4(slot_len),
        "slot_width": _r4(slot_wid),
        "slot_rot": _r4(slot_rot),
    }


def _layer_stack_from_records(records: list[tuple[dict, dict]]) -> list[tuple[int, str, str]]:
    """Return `[(easyeda_layer_id, easyeda_layer_name, twin_layer_name)]` in top-to-bottom order."""
    used_layers: dict[int, str] = {}
    for h, b in records:
        if h.get("type") != "LAYER":
            continue
        lid = b.get("layerId")
        if lid is None:
            try:
                lid = int(json.loads(h.get("id", "[]"))[1])
            except Exception:
                continue
        lid = int(lid)
        if not b.get("use", True):
            continue
        if lid in (LAYER_TOP, LAYER_BOT) or (LAYER_INNER_START <= lid <= LAYER_INNER_END):
            used_layers[lid] = str(b.get("layerName") or b.get("layerType") or f"Layer{lid}")

    # Fallback: scan copper primitives if LAYER records are absent
    if LAYER_TOP not in used_layers:
        used_layers[LAYER_TOP] = "Top Layer"
    if LAYER_BOT not in used_layers:
        used_layers[LAYER_BOT] = "Bottom Layer"
    for h, b in records:
        if h.get("type") in ("LINE", "ARC", "FILL", "POUR"):
            lid = int(b.get("layerId", 0) or 0)
            if LAYER_INNER_START <= lid <= LAYER_INNER_END and lid not in used_layers:
                used_layers[lid] = f"Inner{lid - LAYER_INNER_START + 1}"

    inners = sorted(lid for lid in used_layers if LAYER_INNER_START <= lid <= LAYER_INNER_END)
    ordered = [LAYER_TOP] + inners + [LAYER_BOT]
    stack: list[tuple[int, str, str]] = []
    for idx, lid in enumerate(ordered):
        if lid == LAYER_TOP:
            tname = "TOP"
        elif lid == LAYER_BOT:
            tname = "BOT"
        else:
            tname = f"L{idx + 1}"
        stack.append((lid, used_layers[lid], tname))
    return stack


def _layer_types_from_records(records: list[tuple[dict, dict]]) -> dict[int, str]:
    """Return `{easyeda_layer_id: layer_type_upper}` for active copper `LAYER` records."""
    layer_types: dict[int, str] = {}
    for h, b in records:
        if h.get("type") != "LAYER":
            continue
        lid = b.get("layerId")
        if lid is None:
            try:
                lid = int(json.loads(h.get("id", "[]"))[1])
            except Exception:
                continue
        lid = int(lid)
        if not b.get("use", True):
            continue
        if lid in (LAYER_TOP, LAYER_BOT) or (LAYER_INNER_START <= lid <= LAYER_INNER_END):
            lt = str(b.get("layerType") or "").strip().upper()
            if lt:
                layer_types[lid] = lt
    return layer_types


def _poly_area_abs(pts: list[tuple[float, float]]) -> float:
    if len(pts) < 3:
        return 0.0
    acc = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + [pts[0]]):
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def _decode_poly_open_closed_mm(
    poly: list,
    *,
    closed_tol_mm: float = 0.005,
) -> tuple[bool, list[tuple[float, float]]]:
    """Decode an EasyEDA `POLY` path into mm vertices while reporting whether it is self-closed."""
    if not isinstance(poly, list) or not poly:
        return False, []
    head = poly[0]
    if head in ("R", "CIRCLE"):
        pts_mil = decode_single_polygon(poly)
        return len(pts_mil) >= 3, [(x * MIL, y * MIL) for x, y in pts_mil]
    segs_mil = _decode_stroke_segments(poly)
    if not segs_mil:
        return False, []
    pts_mm: list[tuple[float, float]] = [(segs_mil[0][0][0] * MIL, segs_mil[0][0][1] * MIL)]
    for _, p2 in segs_mil:
        pts_mm.append((p2[0] * MIL, p2[1] * MIL))
    gap = math.hypot(pts_mm[0][0] - pts_mm[-1][0], pts_mm[0][1] - pts_mm[-1][1])
    if len(pts_mm) >= 4 and gap <= closed_tol_mm:
        return True, pts_mm[:-1]
    return False, pts_mm


def _stitch_segments_to_rings(
    segs_mm: list[tuple[bool, tuple[float, float], tuple[float, float]]],
    *,
    tol_mm: float = 0.05,
) -> list[tuple[bool, list[tuple[float, float]]]]:
    """Chain open outline fragments into closed rings by endpoint proximity."""
    if not segs_mm:
        return []

    nodes: list[tuple[float, float]] = []

    def _node_id(pt: tuple[float, float]) -> int:
        px, py = pt
        best_i = -1
        best_d = tol_mm
        for idx, (nx, ny) in enumerate(nodes):
            d = math.hypot(px - nx, py - ny)
            if d <= best_d:
                best_d = d
                best_i = idx
        if best_i >= 0:
            return best_i
        nodes.append((px, py))
        return len(nodes) - 1

    edges: list[tuple[int, int, bool]] = []
    seen_undir: dict[tuple[int, int], int] = {}
    for is_bo, p1, p2 in segs_mm:
        u = _node_id(p1)
        v = _node_id(p2)
        if u == v:
            continue
        key = (u, v) if u < v else (v, u)
        if key in seen_undir:
            if is_bo and not edges[seen_undir[key]][2]:
                ei = seen_undir[key]
                edges[ei] = (edges[ei][0], edges[ei][1], True)
            continue
        seen_undir[key] = len(edges)
        edges.append((u, v, is_bo))

    if not edges:
        return []

    adj: dict[int, list[int]] = collections.defaultdict(list)
    for ei, (u, v, _) in enumerate(edges):
        adj[u].append(ei)
        adj[v].append(ei)

    def _other(ei: int, u: int) -> int:
        a, b, _ = edges[ei]
        return b if u == a else a

    def _turn_score(prev_u: int, cur_u: int, nxt_v: int) -> float:
        px, py = nodes[prev_u]
        cx, cy = nodes[cur_u]
        nx, ny = nodes[nxt_v]
        dx1, dy1 = cx - px, cy - py
        dx2, dy2 = nx - cx, ny - cy
        a1 = math.atan2(dy1, dx1)
        a2 = math.atan2(dy2, dx2)
        # Prefer rightmost/smallest exterior turn to hug outer boundary consistently.
        return (a1 - a2) % (2.0 * math.pi)

    used_edges: set[int] = set()
    rings: list[tuple[bool, list[tuple[float, float]]]] = []

    for start_ei in range(len(edges)):
        if start_ei in used_edges:
            continue
        u0, v0, _ = edges[start_ei]
        path_nodes = [u0, v0]
        path_edges = [start_ei]
        used_edges.add(start_ei)
        pos: dict[int, int] = {u0: 0, v0: 1}
        closed = False

        while True:
            cur = path_nodes[-1]
            cands = [ei for ei in adj[cur] if ei not in used_edges]
            if not cands:
                break
            if len(cands) == 1:
                pick_ei = cands[0]
            else:
                prev_u = path_nodes[-2]
                pick_ei = min(cands, key=lambda ei: _turn_score(prev_u, cur, _other(ei, cur)))
            nxt = _other(pick_ei, cur)
            used_edges.add(pick_ei)
            path_edges.append(pick_ei)
            if nxt in pos:
                cut = pos[nxt]
                ring_nodes = path_nodes[cut:]
                ring_edges = path_edges[cut:]
                ring_pts = [nodes[nid] for nid in ring_nodes]
                if len(ring_pts) >= 3 and _poly_area_abs(ring_pts) > 1e-4:
                    ring_is_bo = any(edges[ei][2] for ei in ring_edges)
                    rings.append((ring_is_bo, ring_pts))
                closed = True
                break
            pos[nxt] = len(path_nodes)
            path_nodes.append(nxt)

        # Fallback: single open chain whose remaining gap sits within tol_mm.
        if not closed and len(path_nodes) >= 3:
            p_start, p_end = nodes[path_nodes[0]], nodes[path_nodes[-1]]
            if math.hypot(p_start[0] - p_end[0], p_start[1] - p_end[1]) <= tol_mm:
                ring_pts = [nodes[nid] for nid in path_nodes]
                if _poly_area_abs(ring_pts) > 1e-4:
                    ring_is_bo = any(edges[ei][2] for ei in path_edges)
                    rings.append((ring_is_bo, ring_pts))

    return rings


def _dedupe_outline_and_cutouts(
    outer: list[tuple[float, float]],
    candidates: list[list[tuple[float, float]]],
) -> list[list[tuple[float, float]]]:
    """Filter out duplicate board-outline polygons and duplicate cutouts via Shapely overlap."""
    from shapely.geometry import Polygon
    from pcbtwin.checks._geom import is_duplicate_outline_polygon

    def _to_poly(ring: list[tuple[float, float]]) -> Any:
        try:
            g = Polygon(ring)
            if not g.is_valid:
                g = g.buffer(0)
            parts = _iter_polygons(g)
            return max(parts, key=lambda p: p.area) if parts else None
        except Exception:
            return None

    outer_g = _to_poly(outer)
    if outer_g is None:
        return [c for c in candidates if c is not outer and _poly_area_abs(c) > 1e-4]

    kept: list[list[tuple[float, float]]] = []
    kept_geoms: list[Any] = []
    for cand in candidates:
        if cand is outer or _poly_area_abs(cand) <= 1e-4:
            continue
        cg = _to_poly(cand)
        if cg is None:
            continue
        if is_duplicate_outline_polygon(outer_g, cg):
            continue
        if any(is_duplicate_outline_polygon(kg, cg) for kg in kept_geoms):
            continue
        kept.append(cand)
        kept_geoms.append(cg)
    return kept


def _count_dangling_endpoints(
    segs_mm: list[tuple[bool, tuple[float, float], tuple[float, float]]],
    *,
    tol_mm: float = 0.05,
) -> int:
    """Count degree-1 endpoints (open gaps) after merging vertices within ``tol_mm``."""
    if not segs_mm:
        return 0
    nodes: list[tuple[float, float]] = []

    def _node_id(pt: tuple[float, float]) -> int:
        px, py = pt
        best_i = -1
        best_d = tol_mm
        for idx, (nx, ny) in enumerate(nodes):
            d = math.hypot(px - nx, py - ny)
            if d <= best_d:
                best_d = d
                best_i = idx
        if best_i >= 0:
            return best_i
        nodes.append((px, py))
        return len(nodes) - 1

    deg: dict[int, int] = collections.Counter()
    seen_undir: set[tuple[int, int]] = set()
    for _, p1, p2 in segs_mm:
        u = _node_id(p1)
        v = _node_id(p2)
        if u == v:
            continue
        key = (u, v) if u < v else (v, u)
        if key in seen_undir:
            continue
        seen_undir.add(key)
        deg[u] += 1
        deg[v] += 1
    return sum(1 for d in deg.values() if d == 1)


def _filter_strictly_contained_cutouts(
    outer: list[tuple[float, float]],
    candidates: list[tuple[bool, list[tuple[float, float]]]],
) -> list[tuple[bool, list[tuple[float, float]]]]:
    """Keep only closed footprint polygons strictly contained inside ``outer``."""
    if not candidates:
        return []
    from shapely.geometry import Polygon

    def _to_poly(ring: list[tuple[float, float]]) -> Any:
        try:
            g = Polygon(ring)
            if not g.is_valid:
                g = g.buffer(0)
            parts = _iter_polygons(g)
            return max(parts, key=lambda p: p.area) if parts else None
        except Exception:
            return None

    outer_g = _to_poly(outer)
    if outer_g is None or outer_g.area <= 1e-4:
        return []
    outer_buf = outer_g.buffer(1e-3)
    kept: list[tuple[bool, list[tuple[float, float]]]] = []
    for is_bo, ring in candidates:
        if len(ring) < 3 or _poly_area_abs(ring) <= 1e-4:
            continue
        cg = _to_poly(ring)
        if cg is None or cg.area >= outer_g.area * 0.99:
            continue
        if outer_buf.contains(cg):
            kept.append((is_bo, ring))
    return kept


def _resolve_footprint_doc(
    ca: dict[str, str],
    footprints: dict[str, dict],
    devices: dict[str, dict] | None,
    fps_by_title: dict[str, dict],
) -> tuple[dict | None, str]:
    """Resolve a placed component's footprint document and footprint UUID consistently."""
    fpu = (ca.get("Footprint") or "").strip()
    dev_id = (ca.get("Device") or "").strip()
    fp_doc = footprints.get(fpu) if fpu else None
    if fp_doc is None and dev_id and devices and dev_id in devices:
        dev_info = devices[dev_id]
        dev_fp = str(dev_info.get("footprint") or "").strip()
        dev_title = str(dev_info.get("title") or "").strip()
        if dev_fp:
            fp_doc = footprints.get(dev_fp)
            if fp_doc is not None:
                fpu = dev_fp
            elif not fpu:
                fpu = dev_fp
        if fp_doc is None and dev_title:
            fp_doc = footprints.get(dev_title) or fps_by_title.get(dev_title)
    return fp_doc, fpu


def _collect_placed_footprint_outline_prims(
    raw_comps: list[tuple[str, dict]],
    attrs_by_comp: dict[str, dict[str, str]],
    footprints: dict[str, dict],
    devices: dict[str, dict] | None,
    fps_by_title: dict[str, dict],
) -> tuple[
    list[tuple[bool, list[tuple[float, float]]]],
    list[tuple[bool, tuple[float, float], tuple[float, float]]],
]:
    """Extract transformed layer-11 ``POLY(polyType='BOARD_OUTLINE')`` primitives from placed footprints.

    Only placed components with ``footprintPrimitives is True`` are included; unplaced library
    footprints and non-``BOARD_OUTLINE`` primitives (e.g. ``polyType='NORMAL'``) are ignored.
    Because local ``ARC``/``CARC`` paths are sampled before applying the isometric component
    transform (``CANVAS`` origin, rotation, and bottom-side Y mirror), mirrored arc sweep signs
    flip accurately to board coordinates.
    """
    fp_closed: list[tuple[bool, list[tuple[float, float]]]] = []
    fp_open_segs: list[tuple[bool, tuple[float, float], tuple[float, float]]] = []
    for cid, cb in raw_comps:
        if cb.get("footprintPrimitives") is not True:
            continue
        ca = attrs_by_comp.get(cid, {})
        fp_doc, _ = _resolve_footprint_doc(ca, footprints, devices, fps_by_title)
        if fp_doc is None:
            continue
        fp_ox_mil = 0.0
        fp_oy_mil = 0.0
        for fh, fb in fp_doc["records"]:
            if fh.get("type") == "CANVAS":
                fp_ox_mil = float(fb.get("originX", 0.0) or 0.0)
                fp_oy_mil = float(fb.get("originY", 0.0) or 0.0)
                break
        fp_ox_mm = fp_ox_mil * MIL
        fp_oy_mm = fp_oy_mil * MIL
        mir = int(cb.get("layerId", LAYER_TOP)) == LAYER_BOT
        ang = float(cb.get("angle", 0.0)) % 360.0
        cx_mm = float(cb.get("x", 0.0)) * MIL
        cy_mm = float(cb.get("y", 0.0)) * MIL
        rad_e = math.radians(ang)
        ce, se = math.cos(rad_e), math.sin(rad_e)
        sy = -1.0 if mir else 1.0

        for fh, fb in fp_doc["records"]:
            if fh.get("type") != "POLY":
                continue
            if int(fb.get("layerId", 0) or 0) != LAYER_OUTLINE:
                continue
            if str(fb.get("polyType", "")).upper() != "BOARD_OUTLINE":
                continue
            path = fb.get("path")
            if not path:
                continue
            is_closed, pts_mm = _decode_poly_open_closed_mm(path, closed_tol_mm=0.005)
            if not pts_mm:
                continue
            pts_abs = [
                (
                    cx_mm + (px - fp_ox_mm) * ce - (sy * (py - fp_oy_mm)) * se,
                    cy_mm + (px - fp_ox_mm) * se + (sy * (py - fp_oy_mm)) * ce,
                )
                for px, py in pts_mm
            ]
            if is_closed and len(pts_abs) >= 3 and _poly_area_abs(pts_abs) > 1e-4:
                fp_closed.append((True, pts_abs))
            elif len(pts_abs) >= 2:
                for p1, p2 in zip(pts_abs, pts_abs[1:]):
                    if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-5:
                        fp_open_segs.append((True, p1, p2))
    return fp_closed, fp_open_segs


def _extract_outline_and_cutouts(
    records: list[tuple[dict, dict]],
    *,
    fp_closed_polys: list[tuple[bool, list[tuple[float, float]]]] | None = None,
    fp_open_segs: list[tuple[bool, tuple[float, float], tuple[float, float]]] | None = None,
) -> tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]:
    """Extract board outline (mm) and interior milled slots/cutouts (mm) from layer 11."""
    closed_polys: list[tuple[bool, list[tuple[float, float]]]] = []
    open_segs: list[tuple[bool, tuple[float, float], tuple[float, float]]] = []
    fallback_pts: list[tuple[float, float]] = []

    for h, b in records:
        t = h.get("type")
        lid = int(b.get("layerId", 0) or 0)
        if lid != LAYER_OUTLINE:
            continue
        if t == "POLY" and b.get("path"):
            is_bo = str(b.get("polyType", "")).upper() == "BOARD_OUTLINE"
            is_closed, pts_mm = _decode_poly_open_closed_mm(b["path"], closed_tol_mm=0.005)
            if is_closed and len(pts_mm) >= 3 and _poly_area_abs(pts_mm) > 1e-4:
                closed_polys.append((is_bo, pts_mm))
            elif len(pts_mm) >= 2:
                fallback_pts.extend(pts_mm)
                for p1, p2 in zip(pts_mm, pts_mm[1:]):
                    if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-5:
                        open_segs.append((is_bo, p1, p2))
        elif t == "LINE":
            p1 = (b["startX"] * MIL, b["startY"] * MIL)
            p2 = (b["endX"] * MIL, b["endY"] * MIL)
            fallback_pts.extend([p1, p2])
            if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) > 1e-5:
                open_segs.append((False, p1, p2))
        elif t == "ARC":
            spts = _sample_arc_points(b["startX"], b["startY"], b["endX"], b["endY"], b.get("angle", 0.0))
            prev = (b["startX"] * MIL, b["startY"] * MIL)
            fallback_pts.append(prev)
            for px, py in spts:
                cur = (px * MIL, py * MIL)
                fallback_pts.append(cur)
                if math.hypot(cur[0] - prev[0], cur[1] - prev[1]) > 1e-5:
                    open_segs.append((False, prev, cur))
                prev = cur

    board_stitched = _stitch_segments_to_rings(open_segs, tol_mm=0.05) if open_segs else []
    board_closed = list(closed_polys) + board_stitched

    fp_closed = list(fp_closed_polys or [])
    fp_segs = list(fp_open_segs or [])
    if fp_closed or fp_segs:
        if not board_closed:
            combined_segs = list(open_segs) + fp_segs
            combined_stitched = _stitch_segments_to_rings(combined_segs, tol_mm=0.05) if combined_segs else []
            combined_closed = list(closed_polys) + fp_closed + combined_stitched
            if combined_closed:
                closed_polys = combined_closed
            else:
                closed_polys = []
                for _, ring in fp_closed:
                    fallback_pts.extend(ring)
                for _, p1, p2 in fp_segs:
                    fallback_pts.extend([p1, p2])
        else:
            stitched_use = board_stitched
            spliced = False
            if open_segs and fp_segs and (
                not board_stitched or _count_dangling_endpoints(open_segs, tol_mm=0.05) > 0
            ):
                combined_segs = list(open_segs) + fp_segs
                combined_stitched = _stitch_segments_to_rings(combined_segs, tol_mm=0.05)
                board_max = max((_poly_area_abs(p) for _, p in board_stitched), default=0.0)
                comb_max = max((_poly_area_abs(p) for _, p in combined_stitched), default=0.0)
                board_dang = _count_dangling_endpoints(open_segs, tol_mm=0.05)
                comb_dang = _count_dangling_endpoints(combined_segs, tol_mm=0.05)
                if combined_stitched and (
                    not board_stitched
                    or comb_max > board_max + 1e-3
                    or (len(combined_stitched) > len(board_stitched) and comb_dang <= board_dang)
                    or (comb_dang < board_dang and comb_max >= board_max - 1e-3)
                ):
                    stitched_use = combined_stitched
                    spliced = True
            closed_polys = list(closed_polys) + stitched_use
            if not any(is_bo for is_bo, _ in closed_polys) and any(is_bo for is_bo, _ in fp_closed):
                closed_polys.extend(fp_closed)
            else:
                bo_polys = [p for is_bo, p in closed_polys if is_bo]
                pool = bo_polys if bo_polys else [p for _, p in closed_polys]
                outer_cand = max(pool, key=_poly_area_abs)
                fp_cutout_cands = list(fp_closed)
                if not spliced and fp_segs:
                    fp_cutout_cands.extend(_stitch_segments_to_rings(fp_segs, tol_mm=0.05))
                closed_polys.extend(_filter_strictly_contained_cutouts(outer_cand, fp_cutout_cands))
    else:
        closed_polys = board_closed

    if closed_polys:
        bo_polys = [p for is_bo, p in closed_polys if is_bo]
        pool = bo_polys if bo_polys else [p for _, p in closed_polys]
        outer = max(pool, key=_poly_area_abs)
        raw_cutouts = [p for _, p in closed_polys if p is not outer and _poly_area_abs(p) > 1e-4]
        cutouts = _dedupe_outline_and_cutouts(outer, raw_cutouts)
        return outer, cutouts

    if fallback_pts:
        xs = [p[0] for p in fallback_pts]
        ys = [p[1] for p in fallback_pts]
        return [(min(xs), min(ys)), (max(xs), min(ys)), (max(xs), max(ys)), (min(xs), max(ys))], []

    return [], []


def _extract_keepouts(
    pcb_records: list[tuple[dict, dict]],
    cu_map: dict[int, str],
    ox: float,
    oy: float,
) -> list[dict[str, Any]]:
    """Extract EasyEDA Pro ``REGION(regionType='PROHIBIT')`` keepout polygons in board mm."""
    keepouts: list[dict[str, Any]] = []
    for h, b in pcb_records:
        if h.get("type") != "REGION":
            continue
        if str(b.get("regionType", "")).upper() != "PROHIBIT":
            continue
        lid = int(b.get("layerId", 0) or 0)
        if lid == LAYER_MULTI:
            layer_name = "MULTI"
        elif lid in cu_map:
            layer_name = cu_map[lid]
        else:
            continue
        raw_pt = b.get("prohibitType")
        if isinstance(raw_pt, list):
            p_types = [str(x).upper() for x in raw_pt if str(x).strip()]
        elif isinstance(raw_pt, str) and raw_pt.strip():
            p_types = [raw_pt.strip().upper()]
        else:
            p_types = []
        base_id = str(h.get("id") or f"ko_{len(keepouts)}")
        name = str(b.get("name") or "")
        subs = _extract_subpaths(b.get("path"))
        for s_idx, sub in enumerate(subs):
            pts_mil = decode_single_polygon(sub)
            if len(pts_mil) < 3:
                continue
            pts_mm = [[_r4(x * MIL - ox), _r4(y * MIL - oy)] for x, y in pts_mil]
            if _poly_area_abs([(p[0], p[1]) for p in pts_mm]) <= 1e-5:
                continue
            xs = [p[0] for p in pts_mm]
            ys = [p[1] for p in pts_mm]
            keepouts.append(
                {
                    "id": base_id if len(subs) == 1 else f"{base_id}#{s_idx}",
                    "layer": layer_name,
                    "layer_id": lid,
                    "kind": "PROHIBIT",
                    "prohibit_types": p_types,
                    "name": name,
                    "poly": pts_mm,
                    "bounds": [_r4(min(xs)), _r4(min(ys)), _r4(max(xs)), _r4(max(ys))],
                }
            )
    return keepouts


def _normalize_poly_ring(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Strip closing duplicate vertex if present."""
    if len(pts) > 1 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-5:
        return pts[:-1]
    return pts


def _extract_subpaths(raw_path: Any) -> list[list]:
    """Normalize an EasyEDA `path` field into a list of flat `TPcbSinglePolygon` arrays."""
    if not isinstance(raw_path, list) or not raw_path:
        return []
    if isinstance(raw_path[0], list):
        out: list[list] = []
        for item in raw_path:
            out.extend(_extract_subpaths(item))
        return out
    return [raw_path]


def _iter_polygons(geom: Any) -> list[Any]:
    """Flatten a Shapely geometry into non-empty Polygon parts."""
    if geom is None or geom.is_empty:
        return []
    gt = geom.geom_type
    if gt == "Polygon":
        return [geom] if geom.area > 1e-6 else []
    if gt in ("MultiPolygon", "GeometryCollection"):
        out: list[Any] = []
        for sub in geom.geoms:
            out.extend(_iter_polygons(sub))
        return out
    return []


def _classify_rings_to_regions(
    rings_mm: list[list[tuple[float, float]]],
    layer: str,
    net: str,
) -> list[list]:
    """Classify decoded planar rings into `[layer, net, outer_mm, holes_mm]` regions.

    Uses Shapely area-ordered containment depth parity so multiple outer islands,
    interior holes, and islands nested inside holes are separated accurately
    regardless of clockwise/counter-clockwise winding order.
    """
    from shapely.geometry import Polygon

    polys: list[Any] = []
    for ring in rings_mm:
        clean = _normalize_poly_ring(ring)
        if len(clean) < 3:
            continue
        try:
            poly = Polygon(clean)
            if not poly.is_valid:
                poly = poly.buffer(0)
        except Exception:
            continue
        for part in _iter_polygons(poly):
            if part.area > 1e-6:
                polys.append(part)

    if not polys:
        return []

    # Largest rings first so any enclosing shell precedes rings inside it.
    polys.sort(key=lambda g: g.area, reverse=True)
    parents: list[int | None] = [None] * len(polys)
    depths: list[int] = [0] * len(polys)
    for i in range(len(polys)):
        rep = polys[i].representative_point()
        area_i = polys[i].area
        # Search backwards from i-1 (smallest enclosing candidate first? No, sorted desc,
        # so iterate all j < i from smallest area to largest area -> reversed range(i)).
        for j in range(i - 1, -1, -1):
            if polys[j].area <= area_i * (1.0 + 1e-6):
                continue
            if polys[j].contains(rep):
                parents[i] = j
                depths[i] = depths[j] + 1
                break

    holes_by_shell: dict[int, list[list[list[float]]]] = {}
    for i in range(len(polys)):
        if depths[i] % 2 == 0:
            holes_by_shell[i] = []
        else:
            p_idx = parents[i]
            if p_idx is not None and p_idx in holes_by_shell:
                ring_pts = [[_r4(x), _r4(y)] for x, y in list(polys[i].exterior.coords)[:-1]]
                if len(ring_pts) >= 3:
                    holes_by_shell[p_idx].append(ring_pts)

    out: list[list] = []
    for i, holes in holes_by_shell.items():
        outer_pts = [[_r4(x), _r4(y)] for x, y in list(polys[i].exterior.coords)[:-1]]
        if len(outer_pts) >= 3:
            out.append([layer, net, outer_pts, holes])
    return out


def _detect_pour_scale_mm(pour_body: dict, poured_body: dict) -> float:
    """Detect whether `POURED` coordinates are `10 * mil` (~0.1x of `POUR`) or `1 * mil`."""
    pr_pts: list[tuple[float, float]] = []
    for sub in _extract_subpaths(pour_body.get("path")):
        pr_pts.extend(decode_single_polygon(sub))

    pd_pts: list[tuple[float, float]] = []
    spoke_pts: list[tuple[float, float]] = []
    for fill in poured_body.get("pourFill") or []:
        if not isinstance(fill, dict):
            continue
        if fill.get("fill") is False:
            try:
                sw = float(fill.get("strokeWidth") or 0.0)
            except (TypeError, ValueError):
                sw = 0.0
            if sw > 0.0:
                for sub in _extract_subpaths(fill.get("path")):
                    for p1, p2 in _decode_stroke_segments(sub):
                        spoke_pts.append(p1)
                        spoke_pts.append(p2)
            continue
        for sub in _extract_subpaths(fill.get("path")):
            pd_pts.extend(decode_single_polygon(sub))

    if not pd_pts:
        pd_pts = spoke_pts

    if pr_pts and pd_pts:
        pr_span = max(
            max(x for x, _ in pr_pts) - min(x for x, _ in pr_pts),
            max(y for _, y in pr_pts) - min(y for _, y in pr_pts),
        )
        pd_span = max(
            max(x for x, _ in pd_pts) - min(x for x, _ in pd_pts),
            max(y for _, y in pd_pts) - min(y for _, y in pd_pts),
        )
        if pr_span > 1e-3 and pd_span > 1e-3:
            ratio = pd_span / pr_span
            if ratio <= 0.25:
                return 10.0 * MIL
            return MIL
    return 10.0 * MIL


def _extract_sch_attrs_by_ref(sch_doc_records_list: list[list[tuple[dict, dict]]]) -> dict[str, dict[str, str]]:
    """Index schematic per-component ``ATTR`` records by ``Designator`` across all ``SCH_PAGE`` docs."""
    by_ref: dict[str, dict[str, str]] = {}
    for recs in sch_doc_records_list:
        by_pid: dict[str, dict[str, str]] = {}
        for h, b in recs:
            if h.get("type") == "ATTR":
                pid = str(b.get("parentId") or "")
                k = str(b.get("key") or "").strip()
                if pid and k:
                    by_pid.setdefault(pid, {})[k] = str(b.get("value") or "")
        for attrs in by_pid.values():
            ref = (attrs.get("Designator") or "").strip()
            if ref:
                dst = by_ref.setdefault(ref, {})
                for k, v in attrs.items():
                    if v != "" or k not in dst:
                        dst[k] = v
    return by_ref


def build_from_records(
    pcb_records: list[tuple[dict, dict]],
    footprints: dict[str, dict],
    *,
    devices: dict[str, dict] | None = None,
    sch_attrs_by_ref: dict[str, dict[str, str]] | None = None,
    source: str = "",
) -> dict:
    """Build canonical pcbtwin `board.json` from parsed EasyEDA PCB records & footprint map."""
    stack = _layer_stack_from_records(pcb_records)
    cu_map = {lid: tname for lid, _, tname in stack}
    layers = [tname for _, _, tname in stack]

    # Index footprints by title for fallback resolution via DEVICE.META.title
    fps_by_title: dict[str, dict] = {}
    for fp_val in footprints.values():
        ftitle = str(fp_val.get("title") or "").strip()
        if ftitle and ftitle not in fps_by_title:
            fps_by_title[ftitle] = fp_val

    # Index ATTR & PAD_NET & COMPONENT & POUR & POURED & silkscreen STRING
    attrs_by_comp: dict[str, dict[str, str]] = {}
    des_attr_by_comp: dict[str, dict[str, Any]] = {}
    raw_silk_strings: list[tuple[str, dict[str, Any]]] = []
    pad_nets: dict[tuple[str, str], str] = {}
    raw_comps: list[tuple[str, dict]] = []
    pours_by_id: dict[str, dict] = {}
    poured_records: list[tuple[str, dict]] = []
    for h, b in pcb_records:
        t = h.get("type")
        if t == "ATTR":
            pid = b.get("parentId")
            if pid:
                spid = str(pid)
                skey = str(b.get("key", ""))
                attrs_by_comp.setdefault(spid, {})[skey] = str(b.get("value", ""))
                if skey == "Designator":
                    des_attr_by_comp[spid] = b
        elif t in ("STRING", "TEXT"):
            slid = int(b.get("layerId", 0) or 0)
            if slid in (LAYER_TOP_SILK, LAYER_BOT_SILK):
                raw_silk_strings.append((str(h.get("id", "")), b))
        elif t == "PAD_NET":
            try:
                parts = json.loads(str(h.get("id", "[]")))
                if len(parts) >= 3:
                    pad_nets[(str(parts[1]), str(parts[2]))] = str(b.get("padNet") or "")
            except Exception:
                pass
        elif t == "COMPONENT":
            raw_comps.append((str(h.get("id", "")), b))
        elif t == "POUR":
            pours_by_id[str(h.get("id", ""))] = b
        elif t == "POURED":
            poured_records.append((str(h.get("id", "")), b))

    fp_outline_closed, fp_outline_open_segs = _collect_placed_footprint_outline_prims(
        raw_comps, attrs_by_comp, footprints, devices, fps_by_title
    )
    outline_abs, cutouts_abs = _extract_outline_and_cutouts(
        pcb_records,
        fp_closed_polys=fp_outline_closed,
        fp_open_segs=fp_outline_open_segs,
    )

    # Determine origin (board outline bbox center; fallback to component bbox center)
    if outline_abs:
        xs = [p[0] for p in outline_abs]
        ys = [p[1] for p in outline_abs]
        ox, oy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
    elif raw_comps:
        xs = [float(b.get("x", 0.0)) * MIL for _, b in raw_comps]
        ys = [float(b.get("y", 0.0)) * MIL for _, b in raw_comps]
        ox, oy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
        outline_abs = [
            (min(xs) - 2.0, min(ys) - 2.0),
            (max(xs) + 2.0, min(ys) - 2.0),
            (max(xs) + 2.0, max(ys) + 2.0),
            (min(xs) - 2.0, max(ys) + 2.0),
        ]
    else:
        ox, oy = 0.0, 0.0

    # Build components and expand footprint pads using empirically verified TOP/BOT transforms
    comps: dict[str, dict] = {}
    npth_holes: list[dict[str, Any]] = []
    seen_npth: list[tuple[float, float, float, str, float, float]] = []
    used_refs: set[str] = set()
    missing_fps = 0
    for idx, (cid, cb) in enumerate(raw_comps):
        ca = attrs_by_comp.get(cid, {})
        ref = ca.get("Designator") or ca.get("Name") or f"COMP_{idx + 1}"
        if ref in used_refs:
            k = 2
            while f"{ref}_{k}" in used_refs:
                k += 1
            ref = f"{ref}_{k}"
        used_refs.add(ref)

        mir = int(cb.get("layerId", LAYER_TOP)) == LAYER_BOT
        ang = float(cb.get("angle", 0.0)) % 360.0
        cx_mm = float(cb.get("x", 0.0)) * MIL - ox
        cy_mm = float(cb.get("y", 0.0)) * MIL - oy

        # Map EasyEDA rotation into pcbtwin canonical (rot, vrot, mirror)
        vrot = (-ang if mir else ang) % 360.0
        dev_id = (ca.get("Device") or "").strip()
        fp_doc, fpu = _resolve_footprint_doc(ca, footprints, devices, fps_by_title)
        pkg = ca.get("FootprintName") or (fp_doc.get("title") if fp_doc else fpu) or ""
        sa = (sch_attrs_by_ref or {}).get(ref, {})
        dev_meta_obj = (devices or {}).get(dev_id, {}) if dev_id else {}
        da = dev_meta_obj.get("attributes") if isinstance(dev_meta_obj.get("attributes"), dict) else {}

        def _pick_attr(*keys: str) -> str:
            for src_map in (ca, sa, da):
                if not src_map:
                    continue
                for k in keys:
                    val = str(src_map.get(k) or "").strip()
                    if val and val.upper() not in {"NONE", "NULL", "N/A", "-"}:
                        return val
            return ""

        mpn_val = _pick_attr("Manufacturer Part", "ManufacturerId", "MPN")
        bom_flag = _pick_attr("Add into BOM", "BOM").lower()
        is_dnp = bom_flag in {"no", "false", "0"}
        # In EasyEDA Pro, fitted & DNP instances often share one library DEVICE whose META carries
        # Supplier Part, while per-instance SCH_PAGE `Add into BOM = no` suppresses BOM/CPL export.
        # Only retain part_code on a DNP instance if PCB-level ATTR explicitly set an active code.
        if is_dnp:
            part_code_val = ""
            for k in ("Supplier Part", "LCSC Part Name", "LCSC_Ref", "LCSC"):
                val = str(ca.get(k) or "").strip()
                if val and val.upper() not in {"NONE", "NULL", "N/A", "-", "DNP"}:
                    part_code_val = val
                    break
        else:
            part_code_val = _pick_attr("Supplier Part", "LCSC Part Name", "LCSC_Ref", "LCSC")
        merged_params: dict[str, str] = {}
        for src_map in (da, sa, ca):
            if src_map:
                for pk, pv in src_map.items():
                    sval = str(pv).strip()
                    if sval:
                        merged_params[str(pk)] = sval
        if is_dnp and not part_code_val:
            for k_rm in ("Supplier Part", "LCSC Part Name", "LCSC_Ref", "LCSC"):
                merged_params.pop(k_rm, None)

        comp_entry: dict[str, Any] = {
            "pkg": pkg,
            "comment": ca.get("Value") or ca.get("Name") or _pick_attr("Value", "Name") or "",
            "mpn": mpn_val,
            "part_code": part_code_val,
            "dnp": is_dnp,
            "params": merged_params,
            "side": "BOT" if mir else "TOP",
            "x": _r4(cx_mm),
            "y": _r4(cy_mm),
            "rot": _r4(ang),
            "mirror": mir,
            "vrot": _r4(vrot),
            "easyeda_id": cid,
            "easyeda_angle": _r4(ang),
            "locked": bool(cb.get("locked", False)),
            "pads": [],
            "outline": [],
            "aoutline": [],
        }
        if cid in des_attr_by_comp:
            ab = des_attr_by_comp[cid]
            dlid = int(ab.get("layerId", LAYER_BOT_SILK if mir else LAYER_TOP_SILK) or (LAYER_BOT_SILK if mir else LAYER_TOP_SILK))
            comp_entry["designator_label"] = {
                "text": str(ab.get("value") or ref),
                "visible": bool(ab.get("valueVisible", True)),
                "side": "BOT" if dlid == LAYER_BOT_SILK else "TOP",
                "layer_id": dlid,
                "x": _r4(float(ab.get("x", 0.0) or 0.0) * MIL - ox),
                "y": _r4(float(ab.get("y", 0.0) or 0.0) * MIL - oy),
                "rot": _r4(float(ab.get("angle", 0.0) or 0.0) % 360.0),
                "font_size_mm": _r4(float(ab.get("fontSize", 32.0) or 32.0) * MIL),
                "stroke_width_mm": _r4(float(ab.get("strokeWidth", 6.0) or 6.0) * MIL),
                "origin": str(ab.get("origin") or "CENTER_MIDDLE"),
                "mirror": bool(ab.get("mirror", False)),
            }

        if fp_doc is None:
            if fpu or dev_id:
                missing_fps += 1
            comps[ref] = comp_entry
            continue

        # Subtract footprint CANVAS origin (stored in mil) from local coordinates
        fp_ox_mil = 0.0
        fp_oy_mil = 0.0
        for fh, fb in fp_doc["records"]:
            if fh.get("type") == "CANVAS":
                fp_ox_mil = float(fb.get("originX", 0.0) or 0.0)
                fp_oy_mil = float(fb.get("originY", 0.0) or 0.0)
                break

        # Empirically verified EasyEDA transform:
        # TOP: (+lx, +ly) rotated by +ang; BOT: (+lx, -ly) rotated by +ang
        rad_e = math.radians(ang)
        ce, se = math.cos(rad_e), math.sin(rad_e)
        sy = -1.0 if mir else 1.0

        # Inverse transform to pcbtwin canonical local coords: abs = pos + R(vrot) * (sx_twin * lx, ly)
        vr = math.radians(vrot)
        cv, sv = math.cos(vr), math.sin(vr)
        sx_twin = -1.0 if mir else 1.0

        silk_abs: list[tuple[float, float]] = []
        pad_corners_abs: list[tuple[float, float]] = []

        for fh, fb in fp_doc["records"]:
            ft = fh.get("type")
            if ft == "PAD":
                pin = str(fb.get("num", ""))
                lx_mm = (float(fb.get("centerX", 0.0)) - fp_ox_mil) * MIL
                ly_mm = (float(fb.get("centerY", 0.0)) - fp_oy_mil) * MIL
                ax = cx_mm + lx_mm * ce - (sy * ly_mm) * se
                ay = cy_mm + lx_mm * se + (sy * ly_mm) * ce
                p_ang = float(fb.get("padAngle", 0.0))
                arot = ((ang - p_ang) if mir else (ang + p_ang)) % 360.0

                shp, w_mm, h_mm, hole_mm, is_th = _extract_pad_dims(fb)
                net = pad_nets.get((cid, pin), "") or str(fb.get("netName") or "")
                is_plated = fb.get("plated") is not False
                if not is_plated and hole_mm > 1e-6 and not net.strip():
                    slot_meta = _extract_slot_meta(fb, arot, mir)
                    _append_npth_hole(
                        npth_holes,
                        seen_npth,
                        ref=ref,
                        x_mm=ax,
                        y_mm=ay,
                        hole_mm=hole_mm,
                        source="footprint_pad_npth",
                        slot_meta=slot_meta,
                    )
                    continue
                dp = fb.get("defaultPad") or {}
                ptype = str(dp.get("padType", "RECT")).upper()
                pad_poly_ring: list[list[float]] | None = None
                if ptype == "POLYGON" and dp.get("path"):
                    subpaths = _extract_subpaths(dp["path"])
                    raw_pts_mil = decode_single_polygon(subpaths[0]) if subpaths else []
                    if len(raw_pts_mil) >= 3:
                        # EasyEDA Pro footprint PAD.defaultPad.path uses footprint-local coords
                        # relative to CANVAS.originX/Y (not relative to pad centerX/Y).
                        pts_abs_mm: list[tuple[float, float]] = []
                        for vx_mil, vy_mil in raw_pts_mil:
                            vlx_mm = (vx_mil - fp_ox_mil) * MIL
                            vly_mm = (vy_mil - fp_oy_mil) * MIL
                            vax = cx_mm + vlx_mm * ce - (sy * vly_mm) * se
                            vay = cy_mm + vlx_mm * se + (sy * vly_mm) * ce
                            pts_abs_mm.append((vax, vay))
                        pad_poly_ring = _clean_pad_poly_ring(pts_abs_mm)

                plid = int(fb.get("layerId", LAYER_TOP))
                if is_th or (is_plated and plid == LAYER_MULTI):
                    p_layers = list(layers)
                elif plid == LAYER_BOT:
                    p_layers = ["TOP" if mir else "BOT"]
                else:
                    p_layers = ["BOT" if mir else "TOP"]

                # Canonical pcbtwin local coordinates (so route_check.effective_pads moves pads accurately)
                dx, dy = ax - cx_mm, ay - cy_mm
                lx0 = dx * cv + dy * sv
                ly0 = -dx * sv + dy * cv
                lrot = ((ang - arot) if mir else (arot - ang)) % 360.0

                pad_rec: dict[str, Any] = {
                    "pin": pin,
                    "net": net,
                    "layers": p_layers,
                    "th": is_th,
                    "hole": _r4(hole_mm) if is_th else 0.0,
                    "ax": _r4(ax),
                    "ay": _r4(ay),
                    "arot": _r4(arot),
                    "shape": shp,
                    "w": _r4(w_mm),
                    "h": _r4(h_mm),
                    "lx": _r4(sx_twin * lx0),
                    "ly": _r4(ly0),
                    "lrot": _r4(lrot),
                }
                if not is_plated:
                    pad_rec["plated"] = False
                if is_th:
                    slot_meta = _extract_slot_meta(fb, arot, mir)
                    if slot_meta is not None:
                        pad_rec.update(slot_meta)
                if pad_poly_ring is not None:
                    pad_rec["poly"] = pad_poly_ring
                    pad_corners_abs.extend((pt[0], pt[1]) for pt in pad_poly_ring)
                else:
                    ar = math.radians(arot)
                    ca_r, sa_r = math.cos(ar), math.sin(ar)
                    for kx, ky in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                        u, v = kx * w_mm / 2.0, ky * h_mm / 2.0
                        pad_corners_abs.append((ax + u * ca_r - v * sa_r, ay + u * sa_r + v * ca_r))
                comp_entry["pads"].append(pad_rec)
            elif ft == "LINE" and int(fb.get("layerId", 0)) in (LAYER_TOP_SILK, LAYER_BOT_SILK):
                for px_k, py_k in (("startX", "startY"), ("endX", "endY")):
                    lx_mm = (float(fb.get(px_k, 0.0)) - fp_ox_mil) * MIL
                    ly_mm = (float(fb.get(py_k, 0.0)) - fp_oy_mil) * MIL
                    silk_abs.append(
                        (cx_mm + lx_mm * ce - (sy * ly_mm) * se, cy_mm + lx_mm * se + (sy * ly_mm) * ce)
                    )
            elif (
                ft == "FILL"
                and int(fb.get("layerId", 0) or 0) == LAYER_MULTI
                and str(fb.get("fillStyle", "SOLID")).upper() == "SOLID"
                and not str(fb.get("netName") or "").strip()
            ):
                # EasyEDA Pro footprints encode circular NPTH locating/mounting peg holes
                # as net-less SOLID FILL circles on LAYER_MULTI (12), radius in mil.
                for sub in _extract_subpaths(fb.get("path")):
                    if (
                        isinstance(sub, list)
                        and len(sub) >= 4
                        and str(sub[0]).upper() == "CIRCLE"
                    ):
                        try:
                            hx_mil, hy_mil, hr_mil = float(sub[1]), float(sub[2]), float(sub[3])
                        except (TypeError, ValueError):
                            continue
                        if hr_mil <= 1e-6:
                            continue
                        lx_mm = (hx_mil - fp_ox_mil) * MIL
                        ly_mm = (hy_mil - fp_oy_mil) * MIL
                        hx_mm = cx_mm + lx_mm * ce - (sy * ly_mm) * se
                        hy_mm = cy_mm + lx_mm * se + (sy * ly_mm) * ce
                        r_mm = hr_mil * MIL
                        _append_npth_hole(
                            npth_holes,
                            seen_npth,
                            ref=ref,
                            x_mm=hx_mm,
                            y_mm=hy_mm,
                            hole_mm=2.0 * r_mm,
                            source="footprint_fill_multi",
                        )

        allp = silk_abs + pad_corners_abs
        if len(allp) >= 3:
            from shapely.geometry import MultiPoint

            hull = MultiPoint(allp).convex_hull.buffer(0.05, 1)
            loc, ab = [], []
            for x, y in list(hull.exterior.coords)[:-1]:
                dx, dy = x - cx_mm, y - cy_mm
                loc.append([_r4(sx_twin * (dx * cv + dy * sv)), _r4(-dx * sv + dy * cv)])
                ab.append([_r4(x), _r4(y)])
            comp_entry["outline"] = loc
            comp_entry["aoutline"] = ab

        comps[ref] = comp_entry

    # Free board pads (e.g. mounting holes)
    stray_pads = 0
    free_pads = []
    for h, b in pcb_records:
        if h.get("type") == "PAD":
            shp, w_mm, h_mm, hole_mm, is_th = _extract_pad_dims(b)
            free_net = str(b.get("netName") or "")
            is_plated = b.get("plated") is not False
            free_ax = float(b.get("centerX", 0.0)) * MIL - ox
            free_ay = float(b.get("centerY", 0.0)) * MIL - oy
            free_arot = float(b.get("padAngle", 0.0)) % 360.0
            if not is_plated and hole_mm > 1e-6 and not free_net.strip():
                slot_meta = _extract_slot_meta(b, free_arot, False)
                pin_lbl = str(b.get("num") or "").strip("\x00 ")
                _append_npth_hole(
                    npth_holes,
                    seen_npth,
                    ref=pin_lbl or str(h.get("id") or "npth"),
                    x_mm=free_ax,
                    y_mm=free_ay,
                    hole_mm=hole_mm,
                    source="board_pad_npth",
                    slot_meta=slot_meta,
                )
                continue
            stray_pads += 1
            dp = b.get("defaultPad") or {}
            ptype = str(dp.get("padType", "RECT")).upper()
            free_poly_ring: list[list[float]] | None = None
            if ptype == "POLYGON" and dp.get("path"):
                subpaths = _extract_subpaths(dp["path"])
                raw_pts_mil = decode_single_polygon(subpaths[0]) if subpaths else []
                if len(raw_pts_mil) >= 3:
                    # Board-level free PAD.defaultPad.path is already in PCB mil coordinates.
                    free_poly_ring = _clean_pad_poly_ring(
                        [(vx_mil * MIL - ox, vy_mil * MIL - oy) for vx_mil, vy_mil in raw_pts_mil]
                    )
            plid = int(b.get("layerId", LAYER_MULTI))
            p_layers = (
                list(layers)
                if (is_th or (is_plated and plid == LAYER_MULTI))
                else [cu_map.get(plid, "TOP")]
            )
            free_rec: dict[str, Any] = {
                "pin": str(b.get("num", str(stray_pads))),
                "net": free_net,
                "layers": p_layers,
                "th": is_th,
                "hole": _r4(hole_mm) if is_th else 0.0,
                "ax": _r4(free_ax),
                "ay": _r4(free_ay),
                "arot": _r4(free_arot),
                "shape": shp,
                "w": _r4(w_mm),
                "h": _r4(h_mm),
                "lx": 0.0,
                "ly": 0.0,
                "lrot": 0.0,
            }
            if not is_plated:
                free_rec["plated"] = False
            if is_th:
                slot_meta = _extract_slot_meta(b, free_arot, False)
                if slot_meta is not None:
                    free_rec.update(slot_meta)
            if free_poly_ring is not None:
                free_rec["poly"] = free_poly_ring
            free_pads.append(free_rec)
    if free_pads:
        comps["_FREE_PADS"] = {
            "pkg": "FREE_PADS",
            "comment": "",
            "mechanical": True,
            "side": "TOP",
            "x": 0.0,
            "y": 0.0,
            "rot": 0.0,
            "mirror": False,
            "vrot": 0.0,
            "locked": True,
            "pads": free_pads,
            "outline": [],
            "aoutline": [],
        }

    # Copper primitives: LINE, ARC, VIA, FILL (solid regions & LAYER_MULTI slots/NPTH)
    tracks = []
    arcs = []
    vias = []
    regions = []
    multi_cutouts_abs: list[list[tuple[float, float]]] = []
    dropped_zero_len_tracks = 0
    for h, b in pcb_records:
        t = h.get("type")
        if t == "LINE":
            lid = int(b.get("layerId", 0) or 0)
            if lid not in cu_map:
                continue
            tx1 = _r4(float(b["startX"]) * MIL - ox)
            ty1 = _r4(float(b["startY"]) * MIL - oy)
            tx2 = _r4(float(b["endX"]) * MIL - ox)
            ty2 = _r4(float(b["endY"]) * MIL - oy)
            if math.hypot(tx2 - tx1, ty2 - ty1) <= 1e-5:
                dropped_zero_len_tracks += 1
                continue
            tracks.append(
                [
                    cu_map[lid],
                    str(b.get("netName") or ""),
                    tx1,
                    ty1,
                    tx2,
                    ty2,
                    _r4(float(b.get("width", 10.0)) * MIL),
                ]
            )
        elif t == "ARC":
            lid = int(b.get("layerId", 0) or 0)
            if lid not in cu_map:
                continue
            sx = float(b["startX"]) * MIL - ox
            sy = float(b["startY"]) * MIL - oy
            ex = float(b["endX"]) * MIL - ox
            ey = float(b["endY"]) * MIL - oy
            info = arc_endpoints_to_center(sx, sy, ex, ey, float(b.get("angle", 0.0)))
            if info is not None:
                cx, cy, rad, sa, ea = info
                arcs.append(
                    [
                        cu_map[lid],
                        str(b.get("netName") or ""),
                        _r4(cx),
                        _r4(cy),
                        _r4(rad),
                        _r4(sa),
                        _r4(ea),
                        _r4(float(b.get("width", 10.0)) * MIL),
                    ]
                )
        elif t == "VIA":
            vias.append(
                [
                    _r4(float(b["centerX"]) * MIL - ox),
                    _r4(float(b["centerY"]) * MIL - oy),
                    _r4(float(b.get("viaDiameter", 24.0)) * MIL),
                    _r4(float(b.get("holeDiameter", 12.0)) * MIL),
                    str(b.get("netName") or ""),
                    "TOP",
                    "BOT",
                ]
            )
        elif t == "FILL":
            lid = int(b.get("layerId", 0) or 0)
            if str(b.get("fillStyle", "SOLID")).upper() != "SOLID":
                continue
            net = str(b.get("netName") or "").strip()
            if lid == LAYER_MULTI and not net:
                # Board-level net-less SOLID FILL circles on LAYER_MULTI (12) encode
                # standalone NPTH mounting/locating holes (center and radius in mil);
                # non-circle shapes (R, POLY, POLY+ARC) encode milled slots/cutouts.
                rec_id = str(h.get("id") or "")
                for sub in _extract_subpaths(b.get("path")):
                    if not isinstance(sub, list) or not sub:
                        continue
                    head_tok = str(sub[0]).upper() if isinstance(sub[0], str) else ""
                    if head_tok == "CIRCLE":
                        if len(sub) < 4:
                            continue
                        try:
                            hx_mil, hy_mil, hr_mil = float(sub[1]), float(sub[2]), float(sub[3])
                        except (TypeError, ValueError):
                            continue
                        if hr_mil <= 1e-6:
                            continue
                        hx_mm = hx_mil * MIL - ox
                        hy_mm = hy_mil * MIL - oy
                        r_mm = hr_mil * MIL
                        _append_npth_hole(
                            npth_holes,
                            seen_npth,
                            ref=rec_id,
                            x_mm=hx_mm,
                            y_mm=hy_mm,
                            hole_mm=2.0 * r_mm,
                            source="board_fill_multi",
                        )
                    else:
                        pts_mil = decode_single_polygon(sub)
                        if len(pts_mil) >= 3:
                            pts_mm = [(x * MIL, y * MIL) for x, y in pts_mil]
                            if _poly_area_abs(pts_mm) > 1e-4:
                                multi_cutouts_abs.append(pts_mm)
                continue
            if lid not in cu_map:
                continue
            for sub in b.get("path") or []:
                pts_mil = decode_single_polygon(sub)
                if len(pts_mil) >= 3:
                    pts_mm = [[_r4(x * MIL - ox), _r4(y * MIL - oy)] for x, y in pts_mil]
                    regions.append([cu_map[lid], net, pts_mm, []])

    if multi_cutouts_abs:
        cutouts_abs = _dedupe_outline_and_cutouts(outline_abs, cutouts_abs + multi_cutouts_abs)

    # Decode POUR / POURED solid copper regions and thermal-relief spoke strokes
    pours_decoded = 0
    thermal_spokes_decoded = 0
    thermal_spoke_indices: list[int] = []
    for hid, pb in poured_records:
        pour_id = ""
        try:
            parts = json.loads(hid)
            if isinstance(parts, list) and len(parts) >= 2 and str(parts[0]) == "POURED":
                pour_id = str(parts[1])
        except Exception:
            pour_id = ""
        pr = pours_by_id.get(pour_id)
        if pr is None:
            continue
        lid = int(pr.get("layerId", 0) or 0)
        if lid not in cu_map:
            continue
        pt_raw = pr.get("pourType")
        pt_name = str(pt_raw.get("pourType") if isinstance(pt_raw, dict) else (pt_raw or "SOLID")).upper()
        if pt_name != "SOLID":
            continue
        net = str(pr.get("netName") or "")
        scale_mm = _detect_pour_scale_mm(pr, pb)
        lay_name = cu_map[lid]
        found_any = False
        for fill in pb.get("pourFill") or []:
            if not isinstance(fill, dict):
                continue
            if fill.get("fill") is False:
                try:
                    stroke_w = float(fill.get("strokeWidth") or 0.0)
                except (TypeError, ValueError):
                    stroke_w = 0.0
                if stroke_w > 0.0:
                    w_mm = _r4(stroke_w * scale_mm)
                    for sub in _extract_subpaths(fill.get("path")):
                        for (x1, y1), (x2, y2) in _decode_stroke_segments(sub):
                            tx1, ty1 = _r4(x1 * scale_mm - ox), _r4(y1 * scale_mm - oy)
                            tx2, ty2 = _r4(x2 * scale_mm - ox), _r4(y2 * scale_mm - oy)
                            if math.hypot(tx2 - tx1, ty2 - ty1) <= 1e-5:
                                continue
                            thermal_spoke_indices.append(len(tracks))
                            tracks.append([lay_name, net, tx1, ty1, tx2, ty2, w_mm])
                            thermal_spokes_decoded += 1
                            found_any = True
                continue
            rings_mm: list[list[tuple[float, float]]] = []
            for sub in _extract_subpaths(fill.get("path")):
                pts_raw = decode_single_polygon(sub)
                if len(pts_raw) >= 3:
                    rings_mm.append([(x * scale_mm - ox, y * scale_mm - oy) for x, y in pts_raw])
            if rings_mm:
                classified = _classify_rings_to_regions(rings_mm, lay_name, net)
                if classified:
                    regions.extend(classified)
                    found_any = True
        if found_any:
            pours_decoded += 1

    # Decode negative-plane LAYER_FILL records (outer polygon + antipad holes + thermal islands).
    # EasyEDA Pro stores LAYER_FILL coordinates in mil and ARC/CARC angles in tenths of a degree (0.1 deg).
    layer_fills_decoded = 0
    layer_fill_regions_decoded = 0
    for h, b in pcb_records:
        if h.get("type") != "LAYER_FILL":
            continue
        fills_raw = b.get("fill")
        if not isinstance(fills_raw, list) or not fills_raw:
            continue
        header_lid: int | None = None
        try:
            parts = json.loads(str(h.get("id") or "[]"))
            if isinstance(parts, list) and len(parts) >= 2 and str(parts[0]) == "LAYER_FILL":
                header_lid = int(parts[1])
        except Exception:
            header_lid = None
        rec_found = False
        for item in fills_raw:
            if not isinstance(item, dict) or item.get("fill") is False:
                continue
            raw_lid = item.get("layerId")
            lid = int(raw_lid) if raw_lid is not None and int(raw_lid or 0) != 0 else (header_lid or 0)
            if lid not in cu_map:
                continue
            net = str(item.get("netName") or "")
            lay_name = cu_map[lid]
            rings_mm: list[list[tuple[float, float]]] = []
            for sub in _extract_subpaths(item.get("path")):
                pts_mil = decode_single_polygon(sub, arc_scale=0.1)
                if len(pts_mil) >= 3:
                    rings_mm.append([(x * MIL - ox, y * MIL - oy) for x, y in pts_mil])
            if rings_mm:
                classified = _classify_rings_to_regions(rings_mm, lay_name, net)
                if classified:
                    regions.extend(classified)
                    layer_fill_regions_decoded += len(classified)
                    rec_found = True
        if rec_found:
            layer_fills_decoded += 1

    nets: dict[str, list] = {}
    for ref, c in comps.items():
        for i, p in enumerate(c["pads"]):
            if p["net"]:
                nets.setdefault(p["net"], []).append([ref, p["pin"], i])

    keepouts = _extract_keepouts(pcb_records, cu_map, ox, oy)
    layer_types = _layer_types_from_records(pcb_records)

    stats = {
        "tracks_by_layer": dict(collections.Counter(t[0] for t in tracks)),
        "arcs_by_layer": dict(collections.Counter(a[0] for a in arcs)),
        "regions_by_layer": dict(collections.Counter(g[0] for g in regions)),
        "pours_decoded": pours_decoded,
        "layer_fills_decoded": layer_fills_decoded,
        "layer_fill_regions_decoded": layer_fill_regions_decoded,
        "thermal_spokes_decoded": thermal_spokes_decoded,
        "dropped_zero_len_tracks": dropped_zero_len_tracks,
        "cutouts": len(cutouts_abs),
        "npth_holes": len(npth_holes),
        "keepouts": len(keepouts),
        "stray_pads": stray_pads,
        "missing_footprints": missing_fps,
    }
    parse_warnings: list[str] = []
    if dropped_zero_len_tracks:
        parse_warnings.append(
            f"dropped {dropped_zero_len_tracks} degenerate zero-length LINE track(s) (<= 1e-5 mm)"
        )

    from pcbtwin.checks.stackup import parse_easyeda_pcb_records_stackup

    board_out: dict[str, Any] = {
        "source": os.path.abspath(source).replace("\\", "/") if source else "",
        "eda": "easyeda-pro",
        "units": "mm",
        "origin_note": "board centre = outline bbox centre (EasyEDA mil origin in origin_mil)",
        "origin_mil": [_r4(ox / MIL), _r4(oy / MIL)],
        "outline": [[_r4(x - ox), _r4(y - oy)] for x, y in outline_abs],
        "cutouts": [[[_r4(x - ox), _r4(y - oy)] for x, y in cut] for cut in cutouts_abs],
        "layers": layers,
        "layer_info": [
            {
                "name": tname,
                "easyeda_id": lid,
                "easyeda_name": ename,
                **({"layer_type": layer_types[lid]} if lid in layer_types else {}),
            }
            for lid, ename, tname in stack
        ],
        "comps": comps,
        "nets": nets,
        "tracks": tracks,
        "arcs": arcs,
        "vias": vias,
        "regions": regions,
        "compregions": [],
        "stats": stats,
    }
    if thermal_spoke_indices:
        board_out["thermal_spoke_indices"] = thermal_spoke_indices
    if parse_warnings:
        board_out["warnings"] = parse_warnings
    if keepouts:
        board_out["keepouts"] = keepouts
    if npth_holes:
        board_out["npth_holes"] = npth_holes
    if raw_silk_strings:
        silk_texts_out: list[dict[str, Any]] = []
        for sid, sb in raw_silk_strings:
            slid = int(sb.get("layerId", LAYER_TOP_SILK) or LAYER_TOP_SILK)
            stxt = str(sb.get("text") if sb.get("text") is not None else (sb.get("value") or ""))
            silk_texts_out.append(
                {
                    "id": sid,
                    "text": stxt,
                    "visible": bool(sb.get("visible", True)),
                    "side": "BOT" if slid == LAYER_BOT_SILK else "TOP",
                    "layer_id": slid,
                    "x": _r4(float(sb.get("x", 0.0) or 0.0) * MIL - ox),
                    "y": _r4(float(sb.get("y", 0.0) or 0.0) * MIL - oy),
                    "rot": _r4(float(sb.get("angle", 0.0) or 0.0) % 360.0),
                    "font_size_mm": _r4(float(sb.get("fontSize", 40.0) or 40.0) * MIL),
                    "stroke_width_mm": _r4(float(sb.get("strokeWidth", 6.0) or 6.0) * MIL),
                    "origin": str(sb.get("origin") or "CENTER_MIDDLE"),
                    "mirror": bool(sb.get("mirror", False)),
                }
            )
        board_out["silk_texts"] = silk_texts_out
    parsed_stackup = parse_easyeda_pcb_records_stackup(pcb_records, source=board_out["source"])
    if parsed_stackup is not None:
        board_out["stackup"] = parsed_stackup
    return board_out


def build_from_live_snapshot(snap: dict, *, source: str = "easyeda-live") -> dict:
    """Convert a live snapshot JSON produced by `easyeda_sync.build_readback_js()` into `board.json`."""
    # Map live layers
    raw_layers = snap.get("layers") or []
    used: dict[int, str] = {}
    for L in raw_layers:
        lid = int(L.get("id", 0) or 0)
        if not L.get("layerStatus", 1):
            continue
        if lid in (LAYER_TOP, LAYER_BOT) or (LAYER_INNER_START <= lid <= LAYER_INNER_END):
            used[lid] = str(L.get("name") or f"Layer{lid}")
    used.setdefault(LAYER_TOP, "Top Layer")
    used.setdefault(LAYER_BOT, "Bottom Layer")
    inners = sorted(lid for lid in used if LAYER_INNER_START <= lid <= LAYER_INNER_END)
    ordered = [LAYER_TOP] + inners + [LAYER_BOT]
    stack = [
        (lid, used[lid], "TOP" if lid == LAYER_TOP else ("BOT" if lid == LAYER_BOT else f"L{i + 1}"))
        for i, lid in enumerate(ordered)
    ]
    cu_map = {lid: tname for lid, _, tname in stack}
    layers = [tname for _, _, tname in stack]

    outline_abs = [(float(p[0]) * MIL, float(p[1]) * MIL) for p in snap.get("outline", [])]
    cutouts_abs = [
        [(float(p[0]) * MIL, float(p[1]) * MIL) for p in cut] for cut in snap.get("cutouts", [])
    ]
    if outline_abs:
        xs = [p[0] for p in outline_abs]
        ys = [p[1] for p in outline_abs]
        ox, oy = (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0
    else:
        ox, oy = 0.0, 0.0

    comps: dict[str, dict] = {}
    npth_holes: list[dict[str, Any]] = []
    seen_npth: list[tuple[float, float, float, str, float, float]] = []
    for c in snap.get("components", []):
        ref = str(c.get("designator") or c.get("id") or "")
        mir = int(c.get("layer", LAYER_TOP)) == LAYER_BOT
        ang = float(c.get("rotation", 0.0)) % 360.0
        vrot = (-ang if mir else ang) % 360.0
        cx_mm = float(c.get("x", 0.0)) * MIL - ox
        cy_mm = float(c.get("y", 0.0)) * MIL - oy
        vr = math.radians(vrot)
        cv, sv = math.cos(vr), math.sin(vr)
        sx_twin = -1.0 if mir else 1.0
        pads = []
        for p in c.get("pads", []):
            ax = float(p["x"]) * MIL - ox
            ay = float(p["y"]) * MIL - oy
            arot = float(p.get("rotation", 0.0)) % 360.0
            dx, dy = ax - cx_mm, ay - cy_mm
            lx0 = dx * cv + dy * sv
            ly0 = -dx * sv + dy * cv
            plid = int(p.get("layer", LAYER_TOP))
            hole_mm = float(p.get("hole", 0.0)) * MIL
            is_plated = p.get("plated") is not False
            p_net = str(p.get("net", ""))
            if not is_plated and hole_mm > 1e-6 and not p_net.strip():
                _append_npth_hole(
                    npth_holes,
                    seen_npth,
                    ref=ref,
                    x_mm=ax,
                    y_mm=ay,
                    hole_mm=hole_mm,
                    source="snapshot_pad_npth",
                )
                continue
            is_th = is_plated and (hole_mm > 1e-6 or plid == LAYER_MULTI)
            p_layers = list(layers) if is_th else [cu_map.get(plid, "BOT" if mir else "TOP")]
            pad_item: dict[str, Any] = {
                "pin": str(p.get("pin", "")),
                "net": p_net,
                "layers": p_layers,
                "th": is_th,
                "hole": _r4(hole_mm) if is_th else 0.0,
                "ax": _r4(ax),
                "ay": _r4(ay),
                "arot": _r4(arot),
                "shape": str(p.get("shape", "rect")),
                "w": _r4(float(p.get("w", 0.0)) * MIL),
                "h": _r4(float(p.get("h", 0.0)) * MIL),
                "lx": _r4(sx_twin * lx0),
                "ly": _r4(ly0),
                "lrot": _r4(((ang - arot) if mir else (arot - ang)) % 360.0),
            }
            if not is_plated:
                pad_item["plated"] = False
            pads.append(pad_item)
        comps[ref] = {
            "pkg": str(c.get("footprint", "")),
            "comment": str(c.get("comment", "")),
            "mpn": str(c.get("mpn", "")),
            "part_code": str(c.get("part_code", "")),
            "dnp": bool(c.get("dnp", False)),
            "side": "BOT" if mir else "TOP",
            "x": _r4(cx_mm),
            "y": _r4(cy_mm),
            "rot": _r4(ang),
            "mirror": mir,
            "vrot": _r4(vrot),
            "easyeda_id": str(c.get("id", "")),
            "locked": bool(c.get("locked", False)),
            "pads": pads,
            "outline": [],
            "aoutline": [],
        }

    tracks = [
        [
            cu_map[int(t["layer"])],
            str(t.get("net", "")),
            _r4(float(t["x1"]) * MIL - ox),
            _r4(float(t["y1"]) * MIL - oy),
            _r4(float(t["x2"]) * MIL - ox),
            _r4(float(t["y2"]) * MIL - oy),
            _r4(float(t["w"]) * MIL),
        ]
        for t in snap.get("lines", [])
        if int(t.get("layer", 0)) in cu_map
    ]
    arcs = []
    for a in snap.get("arcs", []):
        lid = int(a.get("layer", 0))
        if lid not in cu_map:
            continue
        info = arc_endpoints_to_center(
            float(a["x1"]) * MIL - ox,
            float(a["y1"]) * MIL - oy,
            float(a["x2"]) * MIL - ox,
            float(a["y2"]) * MIL - oy,
            float(a["angle"]),
        )
        if info:
            cx, cy, rad, sa, ea = info
            arcs.append([cu_map[lid], str(a.get("net", "")), _r4(cx), _r4(cy), _r4(rad), _r4(sa), _r4(ea), _r4(float(a["w"]) * MIL)])
    vias = [
        [
            _r4(float(v["x"]) * MIL - ox),
            _r4(float(v["y"]) * MIL - oy),
            _r4(float(v["d"]) * MIL),
            _r4(float(v["h"]) * MIL),
            str(v.get("net", "")),
            "TOP",
            "BOT",
        ]
        for v in snap.get("vias", [])
    ]
    regions = []
    for r in snap.get("fills", []):
        lid = int(r.get("layer", 0))
        if lid not in cu_map:
            continue
        pts = [[_r4(float(p[0]) * MIL - ox), _r4(float(p[1]) * MIL - oy)] for p in r.get("pts", [])]
        if len(pts) >= 3:
            regions.append([cu_map[lid], str(r.get("net", "")), pts, []])

    nets: dict[str, list] = {}
    for ref, c in comps.items():
        for i, p in enumerate(c["pads"]):
            if p["net"]:
                nets.setdefault(p["net"], []).append([ref, p["pin"], i])

    snap_out: dict[str, Any] = {
        "source": source,
        "eda": "easyeda-pro",
        "units": "mm",
        "origin_note": "board centre = outline bbox centre (EasyEDA mil origin in origin_mil)",
        "origin_mil": [_r4(ox / MIL), _r4(oy / MIL)],
        "outline": [[_r4(x - ox), _r4(y - oy)] for x, y in outline_abs],
        "cutouts": [[[_r4(x - ox), _r4(y - oy)] for x, y in cut] for cut in cutouts_abs],
        "layers": layers,
        "layer_info": [{"name": tn, "easyeda_id": lid, "easyeda_name": en} for lid, en, tn in stack],
        "comps": comps,
        "nets": nets,
        "tracks": tracks,
        "arcs": arcs,
        "vias": vias,
        "regions": regions,
        "compregions": [],
        "stats": {
            "tracks_by_layer": dict(collections.Counter(t[0] for t in tracks)),
            "arcs_by_layer": dict(collections.Counter(a[0] for a in arcs)),
            "regions_by_layer": dict(collections.Counter(g[0] for g in regions)),
            "cutouts": len(cutouts_abs),
            "npth_holes": len(npth_holes),
            "stray_pads": 0,
            "missing_footprints": 0,
        },
    }
    if npth_holes:
        snap_out["npth_holes"] = npth_holes
    return snap_out


def build(src: str | Path, *, footprints_dir: str | Path | None = None, pcb_index: int = 0) -> dict:
    """Parse `.eprj3` folder, `.epro2` zip, `.epcb`/`.epcb2` file, or live snapshot `.json` -> `board.json`."""
    p = Path(src)
    if not p.exists():
        raise FileNotFoundError(f"EasyEDA Pro source not found: {src}")

    if p.is_file() and p.suffix.lower() == ".json":
        snap = json.loads(p.read_text(encoding="utf-8"))
        return build_from_live_snapshot(snap, source=str(p))

    if p.is_file() and p.suffix.lower() == ".epro2":
        with zipfile.ZipFile(p) as zf:
            epru_entries = [n for n in zf.namelist() if n.lower().endswith(".epru")]
            if not epru_entries:
                raise ValueError(f"No .epru stream found inside {p}")
            text = zf.read(epru_entries[0]).decode("utf-8", errors="replace")
        docs = split_multi_doc_stream(text)
        fps: dict[str, dict] = {}
        devs: dict[str, dict] = {}
        sch_pages: list[list[tuple[dict, dict]]] = []
        pcbs: list[dict] = []
        for d in docs:
            dt = d["head"].get("docType")
            if dt == "FOOTPRINT":
                uuid = str(d["head"].get("uuid") or "")
                title = ""
                for h, b in d["records"]:
                    if h.get("type") == "META":
                        title = str(b.get("title") or "")
                        break
                if uuid:
                    fps[uuid] = {"title": title, "records": d["records"]}
            elif dt == "DEVICE":
                uuid = str(d["head"].get("uuid") or "")
                title = ""
                fp_ref = ""
                dev_attrs: dict[str, Any] = {}
                for h, b in d["records"]:
                    if h.get("type") == "META":
                        title = str(b.get("title") or "")
                        attrs = b.get("attributes") or {}
                        if isinstance(attrs, dict):
                            dev_attrs = dict(attrs)
                            fp_ref = str(attrs.get("Footprint") or "")
                        break
                if uuid:
                    devs[uuid] = {"title": title, "footprint": fp_ref, "attributes": dev_attrs}
            elif dt in {"SCH_PAGE", "SCHEMATIC_PAGE"}:
                sch_pages.append(d["records"])
            elif dt == "PCB":
                pcbs.append(d)
        if not pcbs:
            raise ValueError(f"No PCB document found inside {p}")
        sch_attrs = _extract_sch_attrs_by_ref(sch_pages)
        return build_from_records(
            pcbs[pcb_index]["records"],
            fps,
            devices=devs,
            sch_attrs_by_ref=sch_attrs,
            source=str(p),
        )

    if p.is_dir():
        # .eprj3 folder project
        pcb_files = sorted(list(p.rglob("*.epcb2")) + list(p.rglob("*.epcb")))
        if not pcb_files:
            raise ValueError(f"No .epcb2/.epcb file found inside folder project {p}")
        fp_files = sorted(list(p.rglob("*.efoo2")) + list(p.rglob("*.efoo")))
        fps = {}
        for fpf in fp_files:
            recs = parse_json_lines_records(fpf.read_text(encoding="utf-8", errors="replace"))
            uuid = fpf.stem
            title = fpf.stem
            for h, b in recs:
                if h.get("type") == "DOCHEAD" and b.get("uuid"):
                    uuid = str(b["uuid"])
                elif h.get("type") == "META" and b.get("title"):
                    title = str(b["title"])
            fps[uuid] = {"title": title, "records": recs}
            fps[fpf.stem] = fps[uuid]
        devs: dict[str, dict] = {}
        for df in sorted(list(p.rglob("*.edev2")) + list(p.rglob("*.edev"))):
            recs = parse_json_lines_records(df.read_text(encoding="utf-8", errors="replace"))
            uuid = df.stem
            title = ""
            fp_ref = ""
            dev_attrs = {}
            for h, b in recs:
                if h.get("type") == "DOCHEAD" and b.get("uuid"):
                    uuid = str(b["uuid"])
                elif h.get("type") == "META":
                    title = str(b.get("title") or "")
                    attrs = b.get("attributes") or {}
                    if isinstance(attrs, dict):
                        dev_attrs = dict(attrs)
                        fp_ref = str(attrs.get("Footprint") or "")
            devs[uuid] = {"title": title, "footprint": fp_ref, "attributes": dev_attrs}
            devs[df.stem] = devs[uuid]
        sch_pages = [
            parse_json_lines_records(sf.read_text(encoding="utf-8", errors="replace"))
            for sf in sorted(list(p.rglob("*.esch2")) + list(p.rglob("*.esch")))
        ]
        sch_attrs = _extract_sch_attrs_by_ref(sch_pages)
        pcb_recs = parse_json_lines_records(pcb_files[pcb_index].read_text(encoding="utf-8", errors="replace"))
        return build_from_records(
            pcb_recs,
            fps,
            devices=devs,
            sch_attrs_by_ref=sch_attrs,
            source=str(pcb_files[pcb_index]),
        )

    # Standalone .epcb / .epcb2 file
    fps = {}
    if footprints_dir:
        fdir = Path(footprints_dir)
        for fpf in sorted(list(fdir.rglob("*.efoo2")) + list(fdir.rglob("*.efoo"))):
            recs = parse_json_lines_records(fpf.read_text(encoding="utf-8", errors="replace"))
            uuid = fpf.stem
            title = fpf.stem
            for h, b in recs:
                if h.get("type") == "DOCHEAD" and b.get("uuid"):
                    uuid = str(b["uuid"])
                elif h.get("type") == "META" and b.get("title"):
                    title = str(b["title"])
            fps[uuid] = {"title": title, "records": recs}
            fps[fpf.stem] = fps[uuid]
    pcb_recs = parse_json_lines_records(p.read_text(encoding="utf-8", errors="replace"))
    return build_from_records(pcb_recs, fps, source=str(p))
