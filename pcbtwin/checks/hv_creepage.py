"""High-voltage clearance and surface creepage verification (IPC-2221B & IEC 60664-1).

Provides:
- ``ipc2221_clearance_mm``: IPC-2221B Table 6-1 conductor spacing (B1 internal, B2 external uncoated, B4 external coated)
- ``iec60664_limits_mm``: IEC 60664-1 Table F.2 air clearance and Table F.4 surface creepage limits
- ``creepage_distance_mm``: exact shortest surface path routing around milled board slots/cutouts via visibility graph + Dijkstra
- ``check_hv_isolation``: full board + route HV-to-LV and inter-HV isolation audit across outer and inner layers
"""
from __future__ import annotations

import heapq
import math
from typing import Any, Sequence

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import nearest_points, unary_union

from pcbtwin.checks._geom import board_layers, collect_copper, unwrap_route

# ---- IEC 60664-1 Table F.4: Creepage distances (mm) by working voltage (Vrms) ----
# Pollution Degree 2: (Material Group I, Material Group II, Material Group IIIa/IIIb)
_IEC_F4_PD2: tuple[tuple[float, tuple[float, float, float]], ...] = (
    (50.0, (0.60, 0.85, 1.20)),
    (63.0, (0.63, 0.90, 1.25)),
    (100.0, (0.71, 1.00, 1.40)),
    (125.0, (0.75, 1.05, 1.50)),
    (160.0, (0.80, 1.10, 1.60)),
    (200.0, (1.00, 1.40, 2.00)),
    (250.0, (1.25, 1.80, 2.50)),
    (320.0, (1.60, 2.20, 3.20)),
    (400.0, (2.00, 2.80, 4.00)),
    (500.0, (2.50, 3.60, 5.00)),
    (630.0, (3.20, 4.50, 6.30)),
    (800.0, (4.00, 5.60, 8.00)),
    (1000.0, (5.00, 7.10, 10.00)),
    (1250.0, (6.30, 9.00, 12.50)),
    (1600.0, (8.00, 11.00, 16.00)),
)

# Pollution Degree 1: independent of material group
_IEC_F4_PD1: tuple[tuple[float, float], ...] = (
    (50.0, 0.18),
    (63.0, 0.20),
    (100.0, 0.25),
    (125.0, 0.28),
    (160.0, 0.32),
    (200.0, 0.42),
    (250.0, 0.56),
    (320.0, 0.75),
    (400.0, 1.00),
    (500.0, 1.30),
    (630.0, 1.80),
    (800.0, 2.40),
    (1000.0, 3.20),
    (1250.0, 4.20),
    (1600.0, 5.60),
)

# Pollution Degree 3: (Material Group I, Material Group II, Material Group IIIa/IIIb)
_IEC_F4_PD3: tuple[tuple[float, tuple[float, float, float]], ...] = (
    (50.0, (1.50, 1.70, 1.90)),
    (63.0, (1.60, 1.80, 2.00)),
    (100.0, (1.80, 2.00, 2.20)),
    (125.0, (1.90, 2.10, 2.40)),
    (160.0, (2.00, 2.20, 2.50)),
    (200.0, (2.50, 2.80, 3.20)),
    (250.0, (3.20, 3.60, 4.00)),
    (320.0, (4.00, 4.50, 5.00)),
    (400.0, (5.00, 5.60, 6.30)),
    (500.0, (6.30, 7.10, 8.00)),
    (630.0, (8.00, 9.00, 10.00)),
    (800.0, (10.00, 11.00, 12.50)),
    (1000.0, (12.50, 14.00, 16.00)),
    (1250.0, (16.00, 18.00, 20.00)),
    (1600.0, (20.00, 22.00, 25.00)),
)

# ---- IEC 60664-1 Table F.2: Air clearances (mm), Case A inhomogeneous field, OVC II, <= 2000 m ----
_IEC_F2_BASIC: tuple[tuple[float, float], ...] = (
    (50.0, 0.10),
    (100.0, 0.50),
    (150.0, 0.50),
    (300.0, 1.50),
    (600.0, 3.00),
    (1000.0, 5.50),
    (1500.0, 8.00),
)

_IEC_F2_REINFORCED: tuple[tuple[float, float], ...] = (
    (50.0, 0.50),
    (100.0, 1.50),
    (150.0, 1.50),
    (300.0, 3.00),
    (600.0, 5.50),
    (1000.0, 8.00),
    (1500.0, 14.00),
)

_MG_INDEX: dict[str, int] = {
    "I": 0,
    "II": 1,
    "III": 2,
    "IIIA": 2,
    "IIIB": 2,
}

_PD_MIN_SLOT_MM: dict[int, float] = {1: 0.25, 2: 1.0, 3: 1.5}
_PD_MIN_CLR_MM: dict[int, float] = {1: 0.04, 2: 0.20, 3: 0.80}


def _interp_1d(v: float, table: Sequence[tuple[float, float]]) -> float:
    if v <= table[0][0]:
        return table[0][1]
    for (v0, y0), (v1, y1) in zip(table, table[1:]):
        if v <= v1:
            return y0 + (y1 - y0) * (v - v0) / (v1 - v0)
    v0, y0 = table[-2]
    v1, y1 = table[-1]
    return y1 + (y1 - y0) * (v - v1) / (v1 - v0)


def _interp_mg(
    v: float,
    table: Sequence[tuple[float, tuple[float, float, float]]],
    mg_idx: int,
) -> float:
    if v <= table[0][0]:
        return table[0][1][mg_idx]
    for (v0, a), (v1, b) in zip(table, table[1:]):
        if v <= v1:
            return a[mg_idx] + (b[mg_idx] - a[mg_idx]) * (v - v0) / (v1 - v0)
    v0, a = table[-2]
    v1, b = table[-1]
    return b[mg_idx] + (b[mg_idx] - a[mg_idx]) * (v - v1) / (v1 - v0)


def ipc2221_clearance_mm(
    voltage_v: float,
    *,
    internal: bool = False,
    coated: bool = False,
) -> float:
    """Return IPC-2221B Table 6-1 minimum conductor spacing in mm.

    - ``internal=True`` -> Column B1 (Internal Conductors)
    - ``internal=False, coated=False`` -> Column B2 (External, Uncoated, <= 3050 m)
    - ``internal=False, coated=True`` -> Column B4 (External, Permanent Polymer Coating)
    """
    v = abs(float(voltage_v))
    if v <= 0.0:
        return 0.0

    if internal:
        table = (
            (15.0, 0.05),
            (30.0, 0.05),
            (50.0, 0.10),
            (100.0, 0.10),
            (150.0, 0.20),
            (170.0, 0.20),
            (250.0, 0.20),
            (300.0, 0.20),
            (500.0, 0.25),
        )
        base, slope = 0.25, 0.0025
    elif coated:
        table = (
            (15.0, 0.05),
            (30.0, 0.05),
            (50.0, 0.13),
            (100.0, 0.13),
            (150.0, 0.40),
            (170.0, 0.40),
            (250.0, 0.40),
            (300.0, 0.40),
            (500.0, 0.80),
        )
        base, slope = 0.80, 0.00305
    else:
        table = (
            (15.0, 0.10),
            (30.0, 0.10),
            (50.0, 0.60),
            (100.0, 0.60),
            (150.0, 0.60),
            (170.0, 1.25),
            (250.0, 1.25),
            (300.0, 1.25),
            (500.0, 2.50),
        )
        base, slope = 2.50, 0.005

    for lim, dist in table:
        if v <= lim:
            return round(dist, 4)
    return round(base + slope * (v - 500.0), 4)


def iec60664_limits_mm(
    voltage_v: float,
    *,
    grade: str = "basic",
    pollution_degree: int = 2,
    material_group: str = "IIIa",
) -> dict[str, Any]:
    """Compute IEC 60664-1 air clearance and surface creepage limits (mm).

    Parameters
    ----------
    voltage_v:
        Working RMS / DC voltage (V).
    grade:
        Insulation grade: ``"functional"``, ``"basic"``, ``"supplementary"``,
        ``"reinforced"``, or ``"double"``.
    pollution_degree:
        Pollution degree 1, 2, or 3.
    material_group:
        CTI material group: ``"I"``, ``"II"``, ``"III"``, ``"IIIa"``, or ``"IIIb"``.
    """
    v = abs(float(voltage_v))
    g_norm = str(grade).strip().lower()
    if g_norm not in ("functional", "basic", "supplementary", "reinforced", "double"):
        raise ValueError(f"Unsupported insulation grade: {grade!r}")
    pd = int(pollution_degree)
    if pd not in (1, 2, 3):
        raise ValueError(f"pollution_degree must be 1, 2, or 3, got {pollution_degree!r}")
    mg_key = str(material_group).strip().upper()
    if mg_key not in _MG_INDEX:
        raise ValueError(f"Unsupported material_group: {material_group!r}")
    mg_idx = _MG_INDEX[mg_key]

    is_reinforced = g_norm in ("reinforced", "double")
    creep_mult = 2.0 if is_reinforced else 1.0

    if v <= 0.0:
        clr = 0.0
        cpg = 0.0
    else:
        clr_table = _IEC_F2_REINFORCED if is_reinforced else _IEC_F2_BASIC
        clr = max(_interp_1d(v, clr_table), _PD_MIN_CLR_MM[pd])

        if pd == 1:
            base_cpg = _interp_1d(v, _IEC_F4_PD1)
        elif pd == 2:
            base_cpg = _interp_mg(v, _IEC_F4_PD2, mg_idx)
        else:
            base_cpg = _interp_mg(v, _IEC_F4_PD3, mg_idx)

        cpg = max(base_cpg * creep_mult, clr)

    return {
        "voltage_v": v,
        "grade": g_norm,
        "pollution_degree": pd,
        "material_group": material_group,
        "clearance_mm": round(clr, 4),
        "creepage_mm": round(cpg, 4),
        "min_slot_width_mm": _PD_MIN_SLOT_MM[pd],
    }


def _classify_slots(
    raw_slots: Sequence[Any],
    min_slot_width_mm: float = 1.0,
) -> tuple[list[Polygon], list[Polygon]]:
    """Split milled slots into effective (>= min_slot_width_mm) and ignored thin slots."""
    eff: list[Polygon] = []
    thin: list[Polygon] = []
    seen: set[tuple[tuple[float, float], ...]] = set()

    for raw in raw_slots:
        if isinstance(raw, Polygon):
            poly = raw.buffer(0)
        else:
            pts = [(round(float(p[0]), 4), round(float(p[1]), 4)) for p in raw]
            if len(pts) < 3:
                continue
            key = tuple(pts)
            if key in seen:
                continue
            seen.add(key)
            poly = Polygon(pts).buffer(0)
        if poly.is_empty or poly.area <= 1e-8:
            continue
        mrr = poly.minimum_rotated_rectangle
        coords = list(mrr.exterior.coords)
        if len(coords) < 5:
            continue
        edges = sorted(math.dist(coords[i], coords[i + 1]) for i in range(4))
        if edges[0] >= min_slot_width_mm - 1e-6:
            eff.append(poly)
        else:
            thin.append(poly)
    return eff, thin


def _build_visibility_context(
    eff_slots: list[Polygon],
    outline: list[tuple[float, float]] | None,
) -> tuple[Any, Any, list[tuple[float, float]]]:
    """Return ``(obst_union, surface_tol, obstacle_vertices)`` for visibility routing."""
    obst = unary_union(eff_slots) if eff_slots else None
    board_poly = Polygon(outline).buffer(0) if outline and len(outline) >= 3 else None

    surface = None
    surface_tol = None
    if board_poly is not None and not board_poly.is_empty:
        surface = board_poly.difference(obst) if obst is not None else board_poly
        surface_tol = surface.buffer(1e-3)

    verts: list[tuple[float, float]] = []
    eps = 0.002

    def _add_ring_verts(geom: Any, *, check_surface: bool) -> None:
        if geom is None or geom.is_empty:
            return
        for part in getattr(geom, "geoms", [geom]):
            if part.geom_type != "Polygon":
                continue
            rings = [part.exterior] + list(part.interiors)
            for ring in rings:
                for x, y in list(ring.coords)[:-1]:
                    pt = Point(x, y)
                    if check_surface and surface is not None:
                        if not surface.contains(pt):
                            continue
                    elif obst is not None and obst.contains(pt):
                        continue
                    verts.append((float(x), float(y)))

    for s in eff_slots:
        expanded = s.buffer(eps, quad_segs=1, join_style=2)
        _add_ring_verts(expanded, check_surface=(surface is not None))

    if surface is not None:
        inset = surface.buffer(-eps, quad_segs=1, join_style=2)
        _add_ring_verts(inset, check_surface=True)

    # Deduplicate near-identical vertices
    uniq: list[tuple[float, float]] = []
    for v in verts:
        if all(math.hypot(v[0] - u[0], v[1] - u[1]) > 1e-3 for u in uniq):
            uniq.append(v)

    return obst, surface_tol, uniq


def _is_visible(
    p: tuple[float, float],
    q: tuple[float, float],
    obst: Any,
    surface_tol: Any,
) -> bool:
    if math.hypot(p[0] - q[0], p[1] - q[1]) <= 1e-9:
        return True
    ln = LineString([p, q])
    if obst is not None:
        if ln.crosses(obst) or ln.within(obst):
            return False
        if ln.intersection(obst).length > 1e-5:
            return False
    if surface_tol is not None:
        if not surface_tol.covers(ln):
            return False
    return True


def _dijkstra_vis(
    starts: list[tuple[float, float]],
    goals: list[tuple[float, float]],
    verts: list[tuple[float, float]],
    obst: Any,
    surface_tol: Any,
) -> tuple[float, list[tuple[float, float]]]:
    """Multi-source, multi-target shortest visibility-graph path."""
    nodes = starts + verts + goals
    na = len(starts)
    nv = len(verts)
    n_total = len(nodes)

    best: dict[int, tuple[float, int | None]] = {i: (0.0, None) for i in range(na)}
    pq: list[tuple[float, int]] = [(0.0, i) for i in range(na)]
    done: set[int] = set()

    while pq:
        d, i = heapq.heappop(pq)
        if i in done:
            continue
        done.add(i)
        if i >= na + nv:
            path = [nodes[i]]
            cur = i
            while best[cur][1] is not None:
                cur = best[cur][1]
                path.append(nodes[cur])
            return d, path[::-1]
        pi = nodes[i]
        for j in range(na, n_total):
            if j in done:
                continue
            nd = d + math.dist(pi, nodes[j])
            if j in best and nd >= best[j][0]:
                continue
            if _is_visible(pi, nodes[j], obst, surface_tol):
                best[j] = (nd, i)
                heapq.heappush(pq, (nd, j))

    return float("inf"), []


def creepage_distance_mm(
    pt_a: tuple[float, float],
    pt_b: tuple[float, float],
    slots: list[list[tuple[float, float]]],
    *,
    outline: list[tuple[float, float]] | None = None,
    min_slot_width_mm: float = 1.0,
) -> float:
    """Compute shortest surface creepage path length (mm) around milled slots.

    Routes strictly over board surface (staying outside effective slots whose
    narrowest width >= ``min_slot_width_mm`` and inside ``outline`` if provided)
    using a visibility graph and Dijkstra's shortest path algorithm.
    """
    pa = (float(pt_a[0]), float(pt_a[1]))
    pb = (float(pt_b[0]), float(pt_b[1]))
    if math.dist(pa, pb) <= 1e-9:
        return 0.0

    eff_slots, _thin = _classify_slots(slots or [], min_slot_width_mm=min_slot_width_mm)
    obst, surface_tol, verts = _build_visibility_context(eff_slots, outline)

    if _is_visible(pa, pb, obst, surface_tol):
        return math.dist(pa, pb)

    dist, _path = _dijkstra_vis([pa], [pb], verts, obst, surface_tol)
    return dist


def _sample_boundary(geom: Any, n_samples: int = 24) -> list[tuple[float, float]]:
    boundary = geom.boundary
    if boundary.is_empty:
        c = geom.centroid
        return [(float(c.x), float(c.y))]
    if boundary.geom_type == "Point":
        return [(float(boundary.x), float(boundary.y))]
    return [
        (float(pt.x), float(pt.y))
        for pt in (
            boundary.interpolate(i / n_samples, normalized=True)
            for i in range(n_samples)
        )
    ]


def _creepage_between_geoms(
    ga: Any,
    gb: Any,
    obst: Any,
    surface_tol: Any,
    verts: list[tuple[float, float]],
) -> tuple[float, list[tuple[float, float]]]:
    """Shortest surface creepage distance and path between two copper geometries."""
    pa, pb = nearest_points(ga, gb)
    pt_a = (float(pa.x), float(pa.y))
    pt_b = (float(pb.x), float(pb.y))
    straight = math.dist(pt_a, pt_b)
    if straight <= 1e-9:
        return 0.0, [pt_a, pt_b]

    if _is_visible(pt_a, pt_b, obst, surface_tol):
        return straight, [pt_a, pt_b]

    starts = [pt_a] + _sample_boundary(ga, 24)
    goals = [pt_b] + _sample_boundary(gb, 24)
    return _dijkstra_vis(starts, goals, verts, obst, surface_tol)


def check_hv_isolation(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    *,
    hv_nets: dict[str, float],
    lv_nets: set[str] | None = None,
    grade: str = "basic",
    slots: list[Any] | None = None,
    placements: dict[str, Any] | None = None,
    pollution_degree: int = 2,
    material_group: str = "IIIa",
) -> dict[str, Any]:
    """Audit high-voltage isolation across outer layers (creepage + clearance) and inner layers.

    Parameters
    ----------
    board:
        Board dictionary (``board.json`` schema).
    route:
        Optional route dictionary (``scenario.json`` schema).
    hv_nets:
        Mapping ``{net_name: voltage_v}`` of high-voltage nets and their potentials.
    lv_nets:
        Optional explicit set of low-voltage nets. When ``None``, every named net
        not in ``hv_nets`` is treated as low-voltage.
    grade:
        IEC 60664-1 insulation grade (``"basic"``, ``"reinforced"``, etc.).
    slots:
        Optional additional milled slot polygons to combine with ``board["cutouts"]``
        and ``route["cutouts"]``.
    placements:
        Optional component placement overrides.
    pollution_degree:
        IEC 60664-1 pollution degree (1, 2, or 3; default 2).
    material_group:
        IEC 60664-1 CTI material group (default ``"IIIa"`` for standard FR-4).

    Returns
    -------
    dict
        ``{"ok": bool, "min_creepage_mm": float | None, "min_clearance_mm": float | None, "violations": [...]}``
        plus diagnostic metadata.
    """
    rt = unwrap_route(route)
    objs = [o for o in collect_copper(board, rt, placements=placements) if o["net"]]

    layers = board_layers(board)
    outer_layers = {"TOP", "BOT"}
    if layers:
        outer_layers = {layers[0], layers[-1]}
    inner_layers = [lay for lay in layers if lay not in outer_layers]

    hv_set = set(hv_nets.keys())
    hv_objs = [o for o in objs if o["net"] in hv_set]
    if lv_nets is not None:
        lv_set = set(lv_nets) - hv_set
        lv_objs = [o for o in objs if o["net"] in lv_set]
    else:
        lv_objs = [o for o in objs if o["net"] not in hv_set]

    max_hv = max((abs(float(v)) for v in hv_nets.values()), default=0.0)
    ref_lim = iec60664_limits_mm(
        max_hv,
        grade=grade,
        pollution_degree=pollution_degree,
        material_group=material_group,
    )
    min_slot_w = ref_lim["min_slot_width_mm"]

    raw_slots = (
        list(board.get("cutouts", []))
        + list(rt.get("cutouts", []))
        + list(slots or [])
    )
    eff_slots, thin_slots = _classify_slots(raw_slots, min_slot_width_mm=min_slot_w)
    outline = [(float(p[0]), float(p[1])) for p in board.get("outline", [])] or None
    obst, surface_tol, vis_verts = _build_visibility_context(eff_slots, outline)

    violations: list[dict[str, Any]] = []
    min_creepage: float | None = None
    min_clearance: float | None = None

    def _upd_clr(val: float) -> None:
        nonlocal min_clearance
        if min_clearance is None or val < min_clearance:
            min_clearance = val

    def _upd_cpg(val: float) -> None:
        nonlocal min_creepage
        if min_creepage is None or val < min_creepage:
            min_creepage = val

    # ---- 1. Outer layers: HV <-> LV (air clearance + slot-aware surface creepage) ----
    for lay in sorted(outer_layers):
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        l_lay = [o for o in lv_objs if lay in o["layers"]]
        if not h_lay or not l_lay:
            continue

        for h in h_lay:
            v_h = abs(float(hv_nets[h["net"]]))
            # If a 0 V net is explicitly placed in hv_nets (e.g. isolated HV return),
            # isolate it against LV at the HV domain's maximum working voltage.
            v_iso = v_h if v_h > 0.0 else max_hv
            lim = iec60664_limits_mm(
                v_iso,
                grade=grade,
                pollution_degree=pollution_degree,
                material_group=material_group,
            )
            req_clr = lim["clearance_mm"]
            req_cpg = lim["creepage_mm"]

            for l_obj in l_lay:
                clr_d = float(h["g"].distance(l_obj["g"]))
                _upd_clr(clr_d)

                if clr_d < req_clr - 1e-6:
                    violations.append(
                        {
                            "kind": "AIR_CLEARANCE",
                            "layer": lay,
                            "net_a": h["net"],
                            "net_b": l_obj["net"],
                            "id_a": h["id"],
                            "id_b": l_obj["id"],
                            "voltage_v": v_iso,
                            "measured_mm": round(clr_d, 4),
                            "required_mm": req_clr,
                        }
                    )

                if eff_slots and clr_d < req_cpg + 2.0:
                    cpg_d, path = _creepage_between_geoms(
                        h["g"], l_obj["g"], obst, surface_tol, vis_verts
                    )
                elif outline is not None and clr_d < req_cpg + 2.0:
                    cpg_d, path = _creepage_between_geoms(
                        h["g"], l_obj["g"], obst, surface_tol, vis_verts
                    )
                else:
                    cpg_d, path = clr_d, []

                _upd_cpg(cpg_d)
                if cpg_d < req_cpg - 1e-6:
                    violations.append(
                        {
                            "kind": "SURFACE_CREEPAGE",
                            "layer": lay,
                            "net_a": h["net"],
                            "net_b": l_obj["net"],
                            "id_a": h["id"],
                            "id_b": l_obj["id"],
                            "voltage_v": v_iso,
                            "measured_mm": round(cpg_d, 4),
                            "required_mm": req_cpg,
                            "path": [[round(p[0], 3), round(p[1], 3)] for p in path],
                        }
                    )

    # ---- 2. Outer layers: HV <-> different-potential HV (IPC-2221B functional) ----
    for lay in sorted(outer_layers):
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        for i in range(len(h_lay)):
            h1 = h_lay[i]
            for j in range(i + 1, len(h_lay)):
                h2 = h_lay[j]
                if h1["net"] == h2["net"]:
                    continue
                dv = abs(float(hv_nets[h1["net"]]) - float(hv_nets[h2["net"]]))
                if dv <= 0.0:
                    continue
                req = ipc2221_clearance_mm(dv, internal=False, coated=False)
                clr_d = float(h1["g"].distance(h2["g"]))
                _upd_clr(clr_d)
                if (eff_slots or outline is not None) and clr_d < req + 2.0:
                    cpg_d, path = _creepage_between_geoms(
                        h1["g"], h2["g"], obst, surface_tol, vis_verts
                    )
                else:
                    cpg_d, path = clr_d, []
                _upd_cpg(cpg_d)
                if cpg_d < req - 1e-6:
                    violations.append(
                        {
                            "kind": "HV_DOMAIN_CREEPAGE",
                            "layer": lay,
                            "net_a": h1["net"],
                            "net_b": h2["net"],
                            "id_a": h1["id"],
                            "id_b": h2["id"],
                            "voltage_v": dv,
                            "measured_mm": round(cpg_d, 4),
                            "required_mm": req,
                            "path": [[round(p[0], 3), round(p[1], 3)] for p in path],
                        }
                    )

    # ---- 3. Inner layers: IPC-2221B internal clearance (HV <-> LV and HV <-> HV) ----
    for lay in inner_layers:
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        l_lay = [o for o in lv_objs if lay in o["layers"]]

        for h in h_lay:
            v_h = abs(float(hv_nets[h["net"]]))
            v_iso = v_h if v_h > 0.0 else max_hv
            req_int = ipc2221_clearance_mm(v_iso, internal=True)
            for l_obj in l_lay:
                d = float(h["g"].distance(l_obj["g"]))
                _upd_clr(d)
                if d < req_int - 1e-6:
                    violations.append(
                        {
                            "kind": "INNER_CLEARANCE",
                            "layer": lay,
                            "net_a": h["net"],
                            "net_b": l_obj["net"],
                            "id_a": h["id"],
                            "id_b": l_obj["id"],
                            "voltage_v": v_iso,
                            "measured_mm": round(d, 4),
                            "required_mm": req_int,
                        }
                    )

        for i in range(len(h_lay)):
            h1 = h_lay[i]
            for j in range(i + 1, len(h_lay)):
                h2 = h_lay[j]
                if h1["net"] == h2["net"]:
                    continue
                dv = abs(float(hv_nets[h1["net"]]) - float(hv_nets[h2["net"]]))
                if dv <= 0.0:
                    continue
                req_int = ipc2221_clearance_mm(dv, internal=True)
                d = float(h1["g"].distance(h2["g"]))
                _upd_clr(d)
                if d < req_int - 1e-6:
                    violations.append(
                        {
                            "kind": "INNER_HV_CLEARANCE",
                            "layer": lay,
                            "net_a": h1["net"],
                            "net_b": h2["net"],
                            "id_a": h1["id"],
                            "id_b": h2["id"],
                            "voltage_v": dv,
                            "measured_mm": round(d, 4),
                            "required_mm": req_int,
                        }
                    )

    violations.sort(key=lambda v: (v["measured_mm"] - v["required_mm"], v["layer"], v["net_a"]))
    return {
        "ok": len(violations) == 0,
        "grade": ref_lim["grade"],
        "pollution_degree": pollution_degree,
        "material_group": material_group,
        "effective_slots": len(eff_slots),
        "ignored_thin_slots": len(thin_slots),
        "min_creepage_mm": (
            None
            if min_creepage is None
            else (float("inf") if math.isinf(min_creepage) else round(min_creepage, 4))
        ),
        "min_clearance_mm": (
            None if min_clearance is None else round(min_clearance, 4)
        ),
        "violations": violations,
    }
