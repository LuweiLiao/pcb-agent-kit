"""Solid copper Region builders and C1-smooth tangent width-transition tapers.

Provides reusable geometry generators for:
- Chamfered dual-via / multi-layer aligned copper Regions (eliminating via
  nibbling and single-sided thermal stress)
- Arbitrary multi-pin / via cluster chamfered solid Regions
- C1-continuous tangent width-transition Regions between two track widths
  (eliminating round-cap mushroom bulges)
- Shapely opposite-net clearance verification for candidate Regions
"""

from __future__ import annotations

import math
from typing import Any

from shapely.geometry import MultiPoint, Polygon
from shapely.geometry.polygon import orient
from shapely.strtree import STRtree

from ._geom import extract_copper_objects


def _chamfered_rect_local(
    length: float,
    half_w: float,
    chamfer: float,
) -> list[tuple[float, float]]:
    """Build a CCW chamfered rectangle along local X in ``[0, length]`` and Y in ``[-half_w, +half_w]``."""
    xa, xb = 0.0, length
    ya, yb = -half_w, half_w
    c = min(max(0.0, chamfer), (xb - xa) * 0.4, (yb - ya) * 0.4)
    if c > 1e-4:
        return [
            (xa + c, ya),
            (xb - c, ya),
            (xb, ya + c),
            (xb, yb - c),
            (xb - c, yb),
            (xa + c, yb),
            (xa, yb - c),
            (xa, ya + c),
        ]
    return [(xa, ya), (xb, ya), (xb, yb), (xa, yb)]


def _oriented_chamfered_bar(
    pt_a: tuple[float, float],
    pt_b: tuple[float, float],
    pad_half_mm: float,
    chamfer_mm: float,
) -> list[list[float]]:
    """Build a CCW chamfered solid polygon enclosing segment ``pt_a -> pt_b``."""
    ax, ay = float(pt_a[0]), float(pt_a[1])
    bx, by = float(pt_b[0]), float(pt_b[1])
    dx, dy = bx - ax, by - ay
    dist = math.hypot(dx, dy)

    if dist < 1e-6 or abs(dx) < 1e-6 or abs(dy) < 1e-6:
        # Axis-aligned exact chamfered box.
        xa, xb = min(ax, bx) - pad_half_mm, max(ax, bx) + pad_half_mm
        ya, yb = min(ay, by) - pad_half_mm, max(ay, by) + pad_half_mm
        c = min(max(0.0, chamfer_mm), (xb - xa) * 0.4, (yb - ya) * 0.4)
        if c > 1e-4:
            pts = [
                (xa + c, ya),
                (xb - c, ya),
                (xb, ya + c),
                (xb, yb - c),
                (xb - c, yb),
                (xa + c, yb),
                (xa, yb - c),
                (xa, ya + c),
            ]
        else:
            pts = [(xa, ya), (xb, ya), (xb, yb), (xa, yb)]
        return [[round(x, 4), round(y, 4)] for x, y in pts]

    ux, uy = dx / dist, dy / dist
    nx, ny = -uy, ux
    ox = ax - ux * pad_half_mm
    oy = ay - uy * pad_half_mm
    local_pts = _chamfered_rect_local(dist + 2.0 * pad_half_mm, pad_half_mm, chamfer_mm)
    world_pts = [
        [round(ox + lx * ux + ly * nx, 4), round(oy + lx * uy + ly * ny, 4)]
        for lx, ly in local_pts
    ]
    return world_pts


def _chamfer_convex_ring(
    coords: list[tuple[float, float]], chamfer_mm: float
) -> list[list[float]]:
    """Chamfer every corner of a CCW closed/open convex polygon ring."""
    ring = list(coords)
    if len(ring) >= 2 and math.dist(ring[0], ring[-1]) < 1e-7:
        ring = ring[:-1]
    n = len(ring)
    if n < 3:
        return [[round(x, 4), round(y, 4)] for x, y in ring]
    if chamfer_mm <= 1e-4:
        return [[round(x, 4), round(y, 4)] for x, y in ring]

    out: list[tuple[float, float]] = []
    for i in range(n):
        prev_pt = ring[(i - 1) % n]
        cur_pt = ring[i]
        next_pt = ring[(i + 1) % n]
        d1 = math.dist(cur_pt, prev_pt)
        d2 = math.dist(cur_pt, next_pt)
        if d1 < 1e-6 or d2 < 1e-6:
            continue
        c = min(chamfer_mm, 0.35 * d1, 0.35 * d2)
        if c <= 1e-4:
            out.append(cur_pt)
            continue
        u1 = ((prev_pt[0] - cur_pt[0]) / d1, (prev_pt[1] - cur_pt[1]) / d1)
        u2 = ((next_pt[0] - cur_pt[0]) / d2, (next_pt[1] - cur_pt[1]) / d2)
        p_in = (cur_pt[0] + u1[0] * c, cur_pt[1] + u1[1] * c)
        p_out = (cur_pt[0] + u2[0] * c, cur_pt[1] + u2[1] * c)
        out.append(p_in)
        out.append(p_out)

    # Remove near-duplicate consecutive vertices after rounding.
    cleaned: list[list[float]] = []
    for x, y in out:
        pt = [round(float(x), 4), round(float(y), 4)]
        if not cleaned or math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > 1e-5:
            cleaned.append(pt)
    if len(cleaned) >= 2 and math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-5:
        cleaned.pop()
    return cleaned


def make_via_pair_region(
    net: str,
    pt_a: tuple[float, float],
    pt_b: tuple[float, float],
    layers: list[str],
    *,
    pad_half_mm: float = 0.18,
    chamfer_mm: float = 0.06,
) -> list[dict[str, Any]]:
    """Build chamfered aligned solid copper Regions wrapping a via pair across layers.

    Parameters
    ----------
    net:
        Net name for the copper regions.
    pt_a, pt_b:
        Center coordinates ``(x, y)`` in mm of the two vias.
    layers:
        List of copper layer names receiving identically aligned regions.
    pad_half_mm:
        Half-width / margin around each via center in mm.
    chamfer_mm:
        45-degree corner chamfer size in mm.

    Returns
    -------
    list[dict]
        One ``{"id", "net", "layer", "pts"}`` region dictionary per layer.
    """
    if pad_half_mm <= 0.0:
        raise ValueError("pad_half_mm must be positive")
    if chamfer_mm < 0.0:
        raise ValueError("chamfer_mm must be non-negative")
    if not layers:
        raise ValueError("layers must be non-empty")

    pts = _oriented_chamfered_bar(pt_a, pt_b, pad_half_mm, chamfer_mm)
    return [
        {
            "id": f"reg_viapair_{idx}_{layer}",
            "net": str(net),
            "layer": str(layer),
            "pts": [list(p) for p in pts],
        }
        for idx, layer in enumerate(layers)
    ]


def make_multi_pad_region(
    net: str,
    layer: str,
    centers: list[tuple[float, float]],
    *,
    pad_half_mm: float = 0.25,
    chamfer_mm: float = 0.06,
) -> dict[str, Any]:
    """Wrap an arbitrary multi-pin / via cluster into a chamfered solid copper Region.

    Parameters
    ----------
    net:
        Net name for the copper region.
    layer:
        Target copper layer name.
    centers:
        Sequence of ``(x, y)`` pin or via centers in mm.
    pad_half_mm:
        Outward margin around the cluster convex hull in mm.
    chamfer_mm:
        Corner chamfer size in mm.

    Returns
    -------
    dict
        ``{"id", "net", "layer", "pts"}`` solid Region dictionary.
    """
    if not centers:
        raise ValueError("centers must contain at least one point")
    if pad_half_mm <= 0.0:
        raise ValueError("pad_half_mm must be positive")
    if chamfer_mm < 0.0:
        raise ValueError("chamfer_mm must be non-negative")

    uniq: list[tuple[float, float]] = []
    for cx, cy in centers:
        pt = (float(cx), float(cy))
        if all(math.dist(pt, u) > 1e-6 for u in uniq):
            uniq.append(pt)

    if len(uniq) == 1:
        pts = _oriented_chamfered_bar(uniq[0], uniq[0], pad_half_mm, chamfer_mm)
    else:
        hull = MultiPoint(uniq).convex_hull
        if hull.geom_type == "LineString":
            coords = list(hull.coords)
            pts = _oriented_chamfered_bar(
                (coords[0][0], coords[0][1]),
                (coords[-1][0], coords[-1][1]),
                pad_half_mm,
                chamfer_mm,
            )
        else:
            expanded = hull.buffer(
                pad_half_mm, join_style="mitre", mitre_limit=2.5
            ).simplify(1e-5, preserve_topology=True)
            if expanded.geom_type != "Polygon":
                expanded = expanded.convex_hull
            expanded = orient(expanded, sign=1.0)
            pts = _chamfer_convex_ring(list(expanded.exterior.coords), chamfer_mm)

    return {
        "id": f"reg_cluster_{layer}",
        "net": str(net),
        "layer": str(layer),
        "pts": pts,
    }


def make_c1_taper_region(
    net: str,
    layer: str,
    p1: tuple[float, float],
    w1: float,
    p2: tuple[float, float],
    w2: float,
    *,
    n_arc: int = 8,
) -> dict[str, Any]:
    """Build an exact C1-smooth tangent width-transition solid copper Region.

    Computes the external bitangent lines between the circular track endcaps
    of radius ``w1 / 2`` at ``p1`` and ``w2 / 2`` at ``p2``, connected by
    discretized circular endcaps (when ``n_arc >= 2``) so the transition is
    strictly convex and free of round-cap mushroom bulges.

    Parameters
    ----------
    net:
        Net name for the taper region.
    layer:
        Target copper layer name.
    p1, p2:
        Start and end coordinates ``(x, y)`` in mm where widths ``w1`` and ``w2`` meet.
    w1, w2:
        Track widths in mm at ``p1`` and ``p2``.
    n_arc:
        Number of arc segments per circular endcap (>= 2 for smooth caps; < 2
        for compact 6-vertex bitangent polygon).

    Returns
    -------
    dict
        ``{"id", "net", "layer", "pts"}`` solid Region dictionary.
    """
    if w1 <= 0.0 or w2 <= 0.0:
        raise ValueError("w1 and w2 must be positive")
    x1, y1 = float(p1[0]), float(p1[1])
    x2, y2 = float(p2[0]), float(p2[1])
    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 1e-6:
        raise ValueError("p1 and p2 must be distinct points")

    r1, r2 = float(w1) / 2.0, float(w2) / 2.0
    ux, uy = dx / dist, dy / dist
    nx, ny = -uy, ux

    ca = max(-0.95, min(0.95, (r1 - r2) / dist))
    sa = math.sqrt(max(0.0, 1.0 - ca * ca))

    if n_arc < 2:
        q1_top = (x1 + r1 * (ux * ca + nx * sa), y1 + r1 * (uy * ca + ny * sa))
        q1_bot = (x1 + r1 * (ux * ca - nx * sa), y1 + r1 * (uy * ca - ny * sa))
        q2_top = (x2 + r2 * (ux * ca + nx * sa), y2 + r2 * (uy * ca + ny * sa))
        q2_bot = (x2 + r2 * (ux * ca - nx * sa), y2 + r2 * (uy * ca - ny * sa))
        raw_pts = [q1_top, (x1, y1), q1_bot, q2_bot, (x2, y2), q2_top]
    else:
        ang_base = math.atan2(uy, ux)
        alpha = math.acos(ca)
        raw_pts = []
        # Circle 1 CCW outer arc: from (ang_base + alpha) to (ang_base + 2*pi - alpha).
        a1_start = ang_base + alpha
        a1_end = ang_base + 2.0 * math.pi - alpha
        for k in range(n_arc + 1):
            ang = a1_start + (a1_end - a1_start) * k / n_arc
            raw_pts.append((x1 + r1 * math.cos(ang), y1 + r1 * math.sin(ang)))
        # Circle 2 CCW outer arc: from (ang_base - alpha) to (ang_base + alpha).
        a2_start = ang_base - alpha
        a2_end = ang_base + alpha
        for k in range(n_arc + 1):
            ang = a2_start + (a2_end - a2_start) * k / n_arc
            raw_pts.append((x2 + r2 * math.cos(ang), y2 + r2 * math.sin(ang)))

    cleaned: list[list[float]] = []
    for px, py in raw_pts:
        pt = [round(px, 4), round(py, 4)]
        if not cleaned or math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > 1e-5:
            cleaned.append(pt)
    if len(cleaned) >= 2 and math.hypot(cleaned[0][0] - cleaned[-1][0], cleaned[0][1] - cleaned[-1][1]) <= 1e-5:
        cleaned.pop()

    return {
        "id": f"reg_taper_{layer}",
        "net": str(net),
        "layer": str(layer),
        "pts": cleaned,
    }


def check_region_clearance(
    board: dict[str, Any],
    route: dict[str, Any],
    region: dict[str, Any],
    *,
    min_clearance_mm: float = 0.125,
    placements: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Verify a candidate solid Region against opposite-net copper via Shapely.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary containing existing tracks, arcs, vias, and regions.
    region:
        Candidate Region dictionary ``{"id"?, "net", "layer", "pts"}``.
    min_clearance_mm:
        Minimum required edge-to-edge clearance to opposite-net copper in mm.
    placements:
        Optional component placement overrides.

    Returns
    -------
    list[dict]
        List of clearance violation records sorted by ``distance_mm`` ascending.
        An empty list indicates zero clearance conflicts.
    """
    pts = region.get("pts", [])
    if len(pts) < 3:
        return [
            {
                "region_id": str(region.get("id", "")),
                "region_net": str(region.get("net") or ""),
                "layer": str(region.get("layer", "")),
                "other_kind": "invalid_region",
                "other_id": "",
                "other_net": "",
                "distance_mm": 0.0,
                "required_mm": round(float(min_clearance_mm), 5),
                "shortfall_mm": round(float(min_clearance_mm), 5),
            }
        ]

    rg = Polygon([(float(p[0]), float(p[1])) for p in pts]).buffer(0)
    if rg.is_empty:
        return [
            {
                "region_id": str(region.get("id", "")),
                "region_net": str(region.get("net") or ""),
                "layer": str(region.get("layer", "")),
                "other_kind": "empty_region",
                "other_id": "",
                "other_net": "",
                "distance_mm": 0.0,
                "required_mm": round(float(min_clearance_mm), 5),
                "shortfall_mm": round(float(min_clearance_mm), 5),
            }
        ]

    reg_id = str(region.get("id", ""))
    reg_net = str(region.get("net") or "")
    reg_layer = str(region["layer"])

    objs = extract_copper_objects(
        board,
        route,
        placements=placements,
        skip_region_ids={reg_id} if reg_id else None,
    )
    if not objs:
        return []

    tree = STRtree([o[2] for o in objs])
    violations: list[dict[str, Any]] = []
    for k in tree.query(rg.buffer(min_clearance_mm + 0.05)):
        ls, onet, og, kind, ident, _ = objs[int(k)]
        if reg_layer not in ls:
            continue
        if reg_net and onet == reg_net:
            continue
        dist = float(rg.distance(og))
        if dist < min_clearance_mm - 1e-4:
            violations.append(
                {
                    "region_id": reg_id,
                    "region_net": reg_net,
                    "layer": reg_layer,
                    "other_kind": kind,
                    "other_id": ident,
                    "other_net": onet,
                    "distance_mm": round(dist, 5),
                    "required_mm": round(float(min_clearance_mm), 5),
                    "shortfall_mm": round(float(min_clearance_mm - dist), 5),
                }
            )

    violations.sort(key=lambda item: item["distance_mm"])
    return violations
