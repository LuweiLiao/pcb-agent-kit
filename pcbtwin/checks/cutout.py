"""Internal board cutout (``ISBOARDCUTOUT`` / NPTH slot) severance and board-edge milling keepout checker.

Prevents the classic digital-twin blind spot where a trace routed across an internal
mechanical cutout (such as a USB Type-C mounting slot or sensor cutout in ``board["cutouts"]``)
appears 100% connected in centerline connectivity checks yet is physically milled open
on the fabricated PCB.
"""
from __future__ import annotations

import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from pcbtwin.checks._geom import (
    apply_drop_ad,
    arc_polyline,
    iter_merged_primitives,
    region_polygon,
    unwrap_route,
)


def _poly_from_spec(spec: Any) -> Polygon | None:
    pts_raw = spec.get("pts", []) if isinstance(spec, dict) else spec
    if not isinstance(pts_raw, (list, tuple)) or len(pts_raw) < 3:
        return None
    pts = [(float(p[0]), float(p[1])) for p in pts_raw]
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty or poly.area <= 1e-6:
        return None
    return poly


def _track_copper_geom(track: dict[str, Any]):
    w = max(float(track.get("w", 0.1)), 1e-4)
    half_w = w / 2.0
    segs_spec = track.get("segs")
    parts = []
    if segs_spec:
        for sg in segs_spec:
            if not sg:
                continue
            if sg[0] == "L" and len(sg) >= 5:
                p0 = (float(sg[1]), float(sg[2]))
                p1 = (float(sg[3]), float(sg[4]))
                if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-6:
                    parts.append(LineString([p0, p1]).buffer(half_w, quad_segs=8))
            elif sg[0] == "A" and len(sg) >= 6:
                cx, cy, r, a0, a1 = (
                    float(sg[1]),
                    float(sg[2]),
                    float(sg[3]),
                    float(sg[4]),
                    float(sg[5]),
                )
                if max(abs(a0), abs(a1)) <= 2.0 * math.pi + 1e-3:
                    sa_r, ea_r = (a0, a1) if a1 > a0 else (a1, a0)
                    sa_deg, ea_deg = math.degrees(sa_r), math.degrees(ea_r)
                else:
                    sa_deg, ea_deg = a0, a1
                pts = arc_polyline(cx, cy, r, sa_deg, ea_deg)
                if len(pts) >= 2:
                    parts.append(LineString(pts).buffer(half_w, quad_segs=8))
    if not parts:
        pts = track.get("pts", [])
        if len(pts) >= 2:
            parts.append(LineString(pts).buffer(half_w, quad_segs=8))
        elif len(pts) == 1:
            parts.append(Point(pts[0]).buffer(half_w, quad_segs=8))
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else unary_union(parts)


def _is_split_or_destroyed(geom, rem) -> bool:
    if rem.is_empty or rem.area <= 1e-6:
        return True
    if hasattr(rem, "geoms"):
        pieces = [g for g in rem.geoms if g.area > 1e-6]
        if len(pieces) >= 2:
            return True
    # Also treat >90% cross-section loss as effectively severed
    return bool(geom.area > 1e-6 and (rem.area / geom.area) < 0.10)


def check_cutouts(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    *,
    min_cutout_clearance_mm: float = 0.50,
    min_npth_clearance_mm: float = 0.20,
    min_outline_clearance_mm: float = 0.50,
    check_outline: bool = True,
    only_new: bool = False,
    skip_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Check copper primitives against internal board cutouts and outer board outline.

    Parameters
    ----------
    board:
        Board dictionary containing ``cutouts`` (list of polygon point rings) and
        optional ``outline`` (outer board polygon point ring).
    route:
        Optional route or scenario dictionary (supports ``replace_nets`` and ``drop_ad``).
    min_cutout_clearance_mm:
        Required copper-edge to internal cutout milling margin in mm (default ``0.50``).
    min_outline_clearance_mm:
        Required copper-edge to outer board outline margin in mm (default ``0.50``).
    check_outline:
        When ``True`` (default), also checks copper protrusion / edge margin against
        ``board["outline"]``.
    only_new:
        When ``True``, inspects only primitives newly added in ``route`` (skipping
        untouched baseline ``board`` copper).
    skip_nets:
        Optional net names to ignore.

    Returns
    -------
    dict
        Structured report with ``ok``, ``severed_count``, ``protrusion_count``,
        ``clearance_count``, ``violation_count``, and ``findings``.
    """
    skip = set(skip_nets or set())
    cutout_polys: list[tuple[int, Polygon]] = []
    for idx, raw_cut in enumerate(board.get("cutouts", [])):
        poly = _poly_from_spec(raw_cut)
        if poly is not None:
            cutout_polys.append((idx, poly))

    npth_polys: list[tuple[int, str, Polygon]] = []
    for idx, raw_h in enumerate(board.get("npth_holes") or []):
        if not isinstance(raw_h, dict):
            continue
        try:
            hx = float(raw_h["x"])
            hy = float(raw_h["y"])
            if (
                str(raw_h.get("hole_shape") or "").lower() == "slot"
                and raw_h.get("slot_length") is not None
                and raw_h.get("slot_width") is not None
            ):
                slen = float(raw_h["slot_length"])
                swid = float(raw_h["slot_width"])
                srot = math.radians(float(raw_h.get("slot_rot") or 0.0))
                if swid > 1e-6 and slen > 1e-6:
                    half_seg = max(0.0, (slen - swid) / 2.0)
                    if half_seg > 1e-6:
                        dx, dy = half_seg * math.cos(srot), half_seg * math.sin(srot)
                        npoly = LineString([(hx - dx, hy - dy), (hx + dx, hy + dy)]).buffer(
                            swid / 2.0, quad_segs=16
                        )
                    else:
                        npoly = Point(hx, hy).buffer(swid / 2.0, quad_segs=16)
                    npth_polys.append((idx, str(raw_h.get("ref") or ""), npoly))
                continue
            hr = float(raw_h["r"]) if raw_h.get("r") is not None else float(raw_h["dia"]) / 2.0
        except (KeyError, TypeError, ValueError):
            continue
        if hr > 1e-6:
            npth_polys.append((idx, str(raw_h.get("ref") or ""), Point(hx, hy).buffer(hr, quad_segs=16)))

    outline_poly = _poly_from_spec(board.get("outline", [])) if check_outline else None

    if only_new and route:
        rt = unwrap_route(route)
        empty_board = {k: v for k, v in board.items() if k not in ("tracks", "vias", "arcs", "regions")}
        tracks, vias, arcs, regions = iter_merged_primitives(empty_board, rt)
    else:
        b_eff, r_eff = apply_drop_ad(board, route)
        tracks, vias, arcs, regions = iter_merged_primitives(b_eff, r_eff)

    prims: list[dict[str, Any]] = []
    for t in tracks:
        net = str(t.get("net") or "")
        if net in skip:
            continue
        g = _track_copper_geom(t)
        if g is not None and not g.is_empty:
            prims.append({"id": t["id"], "prim_kind": "track", "net": net, "layer": t["layer"], "geom": g})

    for a in arcs:
        net = str(a.get("net") or "")
        if net in skip:
            continue
        pts = arc_polyline(a["cx"], a["cy"], a["r"], a["sa"], a["ea"])
        if len(pts) >= 2:
            g = LineString(pts).buffer(max(float(a["w"]) / 2.0, 1e-4), quad_segs=8)
            prims.append({"id": a["id"], "prim_kind": "arc", "net": net, "layer": a["layer"], "geom": g})

    for v in vias:
        net = str(v.get("net") or "")
        if net in skip:
            continue
        g = Point(v["x"], v["y"]).buffer(max(float(v["d"]) / 2.0, 1e-4), quad_segs=12)
        span = f"{v.get('l1', 'TOP')}-{v.get('l2', 'BOT')}"
        prims.append({"id": v["id"], "prim_kind": "via", "net": net, "layer": span, "geom": g})

    for reg in regions:
        net = str(reg.get("net") or "")
        if net in skip:
            continue
        g = region_polygon(reg)
        if not g.is_empty and g.area > 1e-6:
            prims.append({"id": reg["id"], "prim_kind": "region", "net": net, "layer": reg["layer"], "geom": g})

    findings: list[dict[str, Any]] = []
    severed_count = 0
    protrusion_count = 0
    clearance_count = 0
    npth_severed_count = 0
    npth_clearance_count = 0

    for pr in prims:
        g = pr["geom"]
        c_pt = g.centroid
        pos = [round(float(c_pt.x), 4), round(float(c_pt.y), 4)]

        for ci, cpoly in cutout_polys:
            if g.intersects(cpoly):
                inter = g.intersection(cpoly)
                area = float(inter.area)
                if area > 1e-6:
                    rem = g.difference(cpoly)
                    ic = inter.centroid
                    severed_count += 1
                    findings.append(
                        {
                            "kind": "CUTOUT_SEVERED",
                            "severity": "error",
                            "cutout_index": ci,
                            "id": pr["id"],
                            "prim_kind": pr["prim_kind"],
                            "net": pr["net"],
                            "layer": pr["layer"],
                            "severed_area_mm2": round(area, 6),
                            "fully_severed": _is_split_or_destroyed(g, rem),
                            "pos": [round(float(ic.x), 4), round(float(ic.y), 4)],
                        }
                    )
                    continue
            if min_cutout_clearance_mm > 0:
                dist = float(g.distance(cpoly))
                if dist < min_cutout_clearance_mm - 1e-6:
                    clearance_count += 1
                    findings.append(
                        {
                            "kind": "CUTOUT_CLEARANCE",
                            "severity": "warning",
                            "cutout_index": ci,
                            "id": pr["id"],
                            "prim_kind": pr["prim_kind"],
                            "net": pr["net"],
                            "layer": pr["layer"],
                            "clearance_mm": round(dist, 4),
                            "min_required_mm": round(float(min_cutout_clearance_mm), 4),
                            "pos": pos,
                        }
                    )

        for ni, nref, npoly in npth_polys:
            if g.intersects(npoly):
                inter = g.intersection(npoly)
                area = float(inter.area)
                if area > 1e-6:
                    rem = g.difference(npoly)
                    ic = inter.centroid
                    npth_severed_count += 1
                    findings.append(
                        {
                            "kind": "NPTH_SEVERED",
                            "severity": "error",
                            "npth_index": ni,
                            "ref": nref,
                            "id": pr["id"],
                            "prim_kind": pr["prim_kind"],
                            "net": pr["net"],
                            "layer": pr["layer"],
                            "severed_area_mm2": round(area, 6),
                            "fully_severed": _is_split_or_destroyed(g, rem),
                            "pos": [round(float(ic.x), 4), round(float(ic.y), 4)],
                        }
                    )
                    continue
            if min_npth_clearance_mm > 0:
                dist = float(g.distance(npoly))
                if dist < min_npth_clearance_mm - 1e-6:
                    npth_clearance_count += 1
                    findings.append(
                        {
                            "kind": "NPTH_CLEARANCE",
                            "severity": "warning",
                            "npth_index": ni,
                            "ref": nref,
                            "id": pr["id"],
                            "prim_kind": pr["prim_kind"],
                            "net": pr["net"],
                            "layer": pr["layer"],
                            "clearance_mm": round(dist, 4),
                            "min_required_mm": round(float(min_npth_clearance_mm), 4),
                            "pos": pos,
                        }
                    )

        if outline_poly is not None:
            outside = g.difference(outline_poly)
            if not outside.is_empty and float(outside.area) > 1e-6:
                oc = outside.centroid
                protrusion_count += 1
                findings.append(
                    {
                        "kind": "OUTLINE_PROTRUSION",
                        "severity": "error",
                        "id": pr["id"],
                        "prim_kind": pr["prim_kind"],
                        "net": pr["net"],
                        "layer": pr["layer"],
                        "protruding_area_mm2": round(float(outside.area), 6),
                        "pos": [round(float(oc.x), 4), round(float(oc.y), 4)],
                    }
                )
            elif min_outline_clearance_mm > 0:
                edist = float(g.distance(outline_poly.exterior))
                if edist < min_outline_clearance_mm - 1e-6:
                    clearance_count += 1
                    findings.append(
                        {
                            "kind": "OUTLINE_CLEARANCE",
                            "severity": "warning",
                            "id": pr["id"],
                            "prim_kind": pr["prim_kind"],
                            "net": pr["net"],
                            "layer": pr["layer"],
                            "clearance_mm": round(edist, 4),
                            "min_required_mm": round(float(min_outline_clearance_mm), 4),
                            "pos": pos,
                        }
                    )

    total = len(findings)
    return {
        "ok": total == 0,
        "cutouts_checked": len(cutout_polys),
        "npth_holes_checked": len(npth_polys),
        "outline_checked": outline_poly is not None,
        "primitives_checked": len(prims),
        "severed_count": severed_count,
        "protrusion_count": protrusion_count,
        "clearance_count": clearance_count,
        "npth_severed_count": npth_severed_count,
        "npth_clearance_count": npth_clearance_count,
        "violation_count": total,
        "findings": findings,
    }
