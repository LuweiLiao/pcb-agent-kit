"""Multi-layer conservative GND pour simulator and fine-grid island stitching solver.

IRON RULE: GND routing is reserved for the board owner by default.
``solve_gnd_islands`` refuses to run and raises ``PermissionError`` unless the
caller explicitly passes ``authorize_gnd=True``.
"""

from __future__ import annotations

import collections
import copy
import heapq
import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep
from shapely.strtree import STRtree

from ._geom import (
    alloc_id,
    board_layers,
    board_outline,
    extract_copper_objects,
    extract_pads,
    extract_polygons,
)

_OWNER_RESERVED_MSG = (
    "GND routing is reserved for the board owner by default; "
    "pass authorize_gnd=True / --authorize-gnd to opt in."
)


def _compute_base_pourable(
    outline: Any,
    non_gnd_objs: list[tuple[set[str], str, Any, str, str, float]],
    target_layers: list[str],
    clearance_mm: float,
    min_neck_mm: float,
    edge_pullback_mm: float,
) -> dict[str, list[Polygon]]:
    """Compute pourable copper regions per layer after non-GND cutouts and neck removal."""
    if outline.is_empty:
        return {lay: [] for lay in target_layers}

    pour_bound = outline.buffer(-edge_pullback_mm).buffer(0)
    if pour_bound.is_empty:
        return {lay: [] for lay in target_layers}

    other_by_lay: dict[str, list[Any]] = collections.defaultdict(list)
    for ls, _, og, _, _, _ in non_gnd_objs:
        buffered = og.buffer(clearance_mm, quad_segs=6)
        for lay in ls:
            if lay in target_layers:
                other_by_lay[lay].append(buffered)

    pourable: dict[str, list[Polygon]] = {}
    for lay in target_layers:
        cut = unary_union(other_by_lay[lay]) if other_by_lay[lay] else Polygon()
        raw_pour = pour_bound.difference(cut).buffer(0)
        if min_neck_mm > 1e-6 and not raw_pour.is_empty:
            half_neck = min_neck_mm / 2.0
            clean_pour = (
                raw_pour.buffer(-half_neck, quad_segs=6)
                .buffer(half_neck, quad_segs=6)
                .intersection(raw_pour)
                .buffer(0)
            )
        else:
            clean_pour = raw_pour
        pourable[lay] = extract_polygons(clean_pour, min_area=0.01)
    return pourable


def _simulate_from_base(
    gnd_net: str,
    target_layers: list[str],
    pourable: dict[str, list[Polygon]],
    gnd_pads: list[dict[str, Any]],
    gnd_copper: list[tuple[set[str], Any, str, str]],
) -> dict[str, Any]:
    """Run seeded pour filtering and multi-layer Union-Find connectivity."""
    seed_by_lay: dict[str, list[Any]] = collections.defaultdict(list)
    for p in gnd_pads:
        for lay in p["layers"]:
            if lay in target_layers:
                seed_by_lay[lay].append(p["g"])
    for ls, g, _, _ in gnd_copper:
        for lay in ls:
            if lay in target_layers:
                seed_by_lay[lay].append(g)

    pours: dict[str, list[Polygon]] = {}
    for lay in target_layers:
        if seed_by_lay[lay]:
            seed_prep = prep(unary_union(seed_by_lay[lay]))
            pours[lay] = [pg for pg in pourable[lay] if seed_prep.intersects(pg)]
        else:
            pours[lay] = []

    # Build Union-Find items: (layers_set, geom, kind, label, meta)
    items: list[tuple[set[str], Any, str, str, Any]] = []
    for p in gnd_pads:
        ls = set(p["layers"]) & set(target_layers)
        if ls:
            items.append((ls, p["g"], "pad", f"{p['ref']}.{p['pin']}", p))
    for ls, g, kind, ident in gnd_copper:
        ls_t = set(ls) & set(target_layers)
        if ls_t and not g.is_empty:
            items.append((ls_t, g, kind, ident, None))
    for lay in target_layers:
        for idx, pg in enumerate(pours[lay]):
            items.append(({lay}, pg, "pour", f"pour:{lay}#{idx}", lay))

    n_items = len(items)
    parent = list(range(n_items))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    if n_items > 1:
        tree = STRtree([it[1] for it in items])
        for i, (ls_i, g_i, _, _, _) in enumerate(items):
            for j in tree.query(g_i.buffer(1e-4)):
                j = int(j)
                if j > i and (ls_i & items[j][0]) and g_i.distance(items[j][1]) < 1e-4:
                    ri, rj = find(i), find(j)
                    if ri != rj:
                        parent[ri] = rj

    comp_pads: dict[int, list[dict[str, Any]]] = collections.defaultdict(list)
    comp_pad_names: dict[int, list[str]] = collections.defaultdict(list)
    comp_pours: dict[int, list[tuple[str, Polygon]]] = collections.defaultdict(list)
    comp_layers: dict[int, set[str]] = collections.defaultdict(set)

    for i, (ls_i, g_i, kind, label, meta) in enumerate(items):
        r = find(i)
        if kind == "pad":
            comp_pads[r].append(meta)
            comp_pad_names[r].append(label)
            comp_layers[r].update(ls_i)
        elif kind == "pour":
            comp_pours[r].append((str(meta), g_i))
            comp_layers[r].update(ls_i)

    active_roots = set(comp_pads.keys()) | set(comp_pours.keys())
    ranked_roots = sorted(
        active_roots,
        key=lambda r: (
            len(comp_pad_names[r]),
            sum(pg.area for _, pg in comp_pours[r]),
        ),
        reverse=True,
    )

    components: list[dict[str, Any]] = []
    isolated_islands: list[dict[str, Any]] = []
    unconnected_pads: list[str] = []

    for comp_idx, r in enumerate(ranked_roots):
        p_names = sorted(comp_pad_names[r])
        c_pours = comp_pours[r]
        c_area = sum(pg.area for _, pg in c_pours)
        components.append(
            {
                "id": comp_idx,
                "is_main": comp_idx == 0,
                "pads": p_names,
                "layers": sorted(comp_layers[r], key=lambda lay: target_layers.index(lay)),
                "pour_count": len(c_pours),
                "area_mm2": round(float(c_area), 4),
            }
        )
        if comp_idx > 0:
            unconnected_pads.extend(p_names)
            for lay, pg in c_pours:
                rp = pg.representative_point()
                pads_on_lay = sorted(
                    f"{p['ref']}.{p['pin']}"
                    for p in comp_pads[r]
                    if lay in p["layers"]
                )
                isolated_islands.append(
                    {
                        "layer": lay,
                        "component_id": comp_idx,
                        "area_mm2": round(float(pg.area), 4),
                        "centroid": [round(float(rp.x), 4), round(float(rp.y), 4)],
                        "pads": pads_on_lay,
                        "geometry": pg,
                    }
                )

    unconnected_pads.sort()
    main_pads = components[0]["pads"] if components else []
    total_pads = sum(len(c["pads"]) for c in components)

    return {
        "gnd_net": gnd_net,
        "layers": list(target_layers),
        "pours": pours,
        "pourable": pourable,
        "pour_area_mm2": {
            lay: round(float(sum(pg.area for pg in pours[lay])), 4)
            for lay in target_layers
        },
        "components": components,
        "main_component_pads": list(main_pads),
        "isolated_islands": isolated_islands,
        "unconnected_pads": unconnected_pads,
        "total_gnd_pads": total_pads,
        "connected_gnd_pads": len(main_pads),
        "_internal": {
            "ranked_roots": ranked_roots,
            "comp_pads": comp_pads,
            "comp_pours": comp_pours,
        },
    }


def simulate_gnd_pours(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    gnd_net: str = "GND",
    layers: list[str] | None = None,
    clearance_mm: float = 0.128,
    min_neck_mm: float = 0.14,
    edge_pullback_mm: float = 0.25,
    placements: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Simulate conservative multi-layer boolean copper pours for ``gnd_net``.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary (``tracks``, ``vias``, ``arcs``, ``regions``).
    gnd_net:
        Target ground net name (default ``"GND"``).
    layers:
        Optional list of layers to pour; defaults to ``board["layers"]``.
    clearance_mm:
        Conservative pour-to-opposite-net clearance in mm.
    min_neck_mm:
        Minimum copper neck width preserved (narrower slivers are removed via
        morphological opening).
    edge_pullback_mm:
        Copper pullback distance from board outline / cutouts in mm.
    placements:
        Optional component placement overrides.

    Returns
    -------
    dict
        Simulation result containing ``pours``, ``pour_area_mm2``,
        ``components``, ``isolated_islands``, ``unconnected_pads``,
        ``connected_gnd_pads``, and ``total_gnd_pads``.
    """
    all_layers = board_layers(board)
    target_layers = [str(layer) for layer in layers] if layers is not None else list(all_layers)
    pads = extract_pads(board, placements)
    objs = extract_copper_objects(board, route, placements=placements, pads=pads)
    outline = board_outline(
        board, fallback_geoms=[o[2] for o in objs], margin=edge_pullback_mm + 1.0
    )

    non_gnd = [o for o in objs if o[1] != gnd_net]
    gnd_pads = [p for p in pads if p["net"] == gnd_net]
    gnd_copper = [
        (o[0], o[2], o[3], o[4])
        for o in objs
        if o[1] == gnd_net and o[3] != "pad"
    ]

    pourable = _compute_base_pourable(
        outline, non_gnd, target_layers, clearance_mm, min_neck_mm, edge_pullback_mm
    )
    sim = _simulate_from_base(gnd_net, target_layers, pourable, gnd_pads, gnd_copper)
    sim.pop("_internal", None)
    return sim


def _scan_polygon_grid(
    poly: Polygon,
    grid_step_mm: float,
    max_coarse_pts: int = 3500,
) -> list[tuple[float, float]]:
    """Generate interior candidate coordinates inside ``poly``."""
    x0, y0, x1, y1 = poly.bounds
    dx = max(0.0, x1 - x0)
    dy = max(0.0, y1 - y0)
    step = max(float(grid_step_mm), 0.01)
    nx_est = int(dx / step) + 1
    ny_est = int(dy / step) + 1
    if nx_est * ny_est > max_coarse_pts:
        area_box = max(dx * dy, 1e-6)
        step = max(step, math.sqrt(area_box / max_coarse_pts))

    prepared = prep(poly)
    pts: list[tuple[float, float]] = []
    nx = int(dx / step) + 1
    ny = int(dy / step) + 1
    for ix in range(nx):
        xx = round(x0 + ix * step, 4)
        for iy in range(ny):
            yy = round(y0 + iy * step, 4)
            if prepared.contains(Point(xx, yy)):
                pts.append((xx, yy))

    # Always include representative point so small polygons never yield empty.
    rp = poly.representative_point()
    pts.append((round(float(rp.x), 4), round(float(rp.y), 4)))
    return pts


def solve_gnd_islands(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    authorize_gnd: bool = False,
    gnd_net: str = "GND",
    via_d: float = 0.35,
    via_h: float = 0.20,
    min_clearance_mm: float = 0.126,
    min_via_cc_mm: float = 0.365,
    grid_step_mm: float = 0.05,
    layers: list[str] | None = None,
    placements: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Detect and stitch isolated GND islands and unconnected GND pads.

    Raises
    ------
    PermissionError
        Always raised when ``authorize_gnd`` is ``False`` (default), without
        mutating ``route``.
    """
    if not authorize_gnd:
        raise PermissionError(_OWNER_RESERVED_MSG)

    new_route = copy.deepcopy(route)
    new_route.setdefault("tracks", [])
    new_route.setdefault("vias", [])

    used_ids: set[str] = set()
    for key in ("tracks", "arcs", "vias", "regions"):
        for item in new_route.get(key, []) or []:
            if "id" in item:
                used_ids.add(str(item["id"]))

    all_layers = board_layers(board)
    target_layers = [str(layer) for layer in layers] if layers is not None else list(all_layers)
    target_set = set(target_layers)

    pads = extract_pads(board, placements)
    objs = extract_copper_objects(board, new_route, placements=placements, pads=pads)
    edge_pullback_mm = 0.25
    pour_clearance_mm = max(min_clearance_mm, 0.128)
    min_neck_mm = 0.14

    outline = board_outline(
        board, fallback_geoms=[o[2] for o in objs], margin=edge_pullback_mm + 1.0
    )
    via_r = float(via_d) / 2.0
    safe_via_zone = outline.buffer(-(edge_pullback_mm + via_r)) if not outline.is_empty else Polygon()
    if not outline.is_empty and safe_via_zone.is_empty:
        safe_via_zone = outline.buffer(-via_r)

    non_gnd = [o for o in objs if o[1] != gnd_net]
    non_gnd_tree = STRtree([o[2] for o in non_gnd]) if non_gnd else None

    gnd_pads = [p for p in pads if p["net"] == gnd_net]
    gnd_smd_pads = [p for p in gnd_pads if not p["th"] and p["hole"] <= 1e-6]
    pad_holes = [(p["c"][0], p["c"][1], float(p["hole"])) for p in pads if p["hole"] > 1e-6]

    existing_vias: list[tuple[float, float, float]] = []
    skip_nets = set(new_route.get("replace_nets", []) or [])
    for v in board.get("vias", []) or []:
        if not (v[4] and v[4] in skip_nets):
            existing_vias.append((float(v[0]), float(v[1]), float(v[3])))
    for v in new_route.get("vias", []) or []:
        existing_vias.append((float(v["x"]), float(v["y"]), float(v.get("h", v.get("hole", v.get("drill", via_h))))))

    gnd_copper: list[tuple[set[str], Any, str, str]] = [
        (o[0], o[2], o[3], o[4])
        for o in objs
        if o[1] == gnd_net and o[3] != "pad"
    ]

    pourable = _compute_base_pourable(
        outline, non_gnd, target_layers, pour_clearance_mm, min_neck_mm, edge_pullback_mm
    )
    pourable_union = {
        lay: (unary_union(pourable[lay]) if pourable[lay] else Polygon())
        for lay in target_layers
    }

    sim_before = _simulate_from_base(gnd_net, target_layers, pourable, gnd_pads, gnd_copper)
    sim_cur = sim_before

    added_vias: list[dict[str, Any]] = []
    added_tracks: list[dict[str, Any]] = []
    placed_via_xy: list[tuple[float, float]] = []

    def can_place_via(
        x: float,
        y: float,
        *,
        allow_inside_pad: bool = True,
        forbid_pad_touch: bool = False,
        target_pad: dict[str, Any] | None = None,
    ) -> bool:
        pt = Point(x, y)
        if not safe_via_zone.is_empty and not safe_via_zone.contains(pt):
            return False

        for vx, vy, vh in existing_vias:
            min_d = max(min_via_cc_mm, (via_h + vh) / 2.0 + 0.15)
            if math.hypot(vx - x, vy - y) < min_d - 1e-4:
                return False
        for vx, vy in placed_via_xy:
            if math.hypot(vx - x, vy - y) < min_via_cc_mm - 1e-4:
                return False
        for hx, hy, hh in pad_holes:
            if math.hypot(hx - x, hy - y) < (via_h + hh) / 2.0 + 0.20:
                return False

        vg = pt.buffer(via_r, quad_segs=16)
        if non_gnd_tree is not None:
            for k in non_gnd_tree.query(vg.buffer(min_clearance_mm + 0.05)):
                ls, _, og, _, _, _ = non_gnd[int(k)]
                if not (ls & target_set):
                    continue
                if vg.distance(og) < min_clearance_mm - 1e-4:
                    return False

        for p in gnd_smd_pads:
            if target_pad is not None and p is target_pad:
                if not p["g"].buffer(0.015).contains(vg):
                    return False
                continue
            if forbid_pad_touch:
                if vg.distance(p["g"]) < 0.08:
                    return False
            elif vg.intersects(p["g"]):
                if not allow_inside_pad or not p["g"].buffer(0.015).contains(vg):
                    return False
        return True

    def can_place_track(layer: str, pts: list[tuple[float, float]], w: float) -> bool:
        if len(pts) < 2:
            return False
        tg = LineString(pts).buffer(w / 2.0, quad_segs=10)
        if not outline.is_empty:
            lim = outline.buffer(-max(0.05, edge_pullback_mm - 0.05))
            if not lim.is_empty and not lim.contains(tg):
                return False
        if non_gnd_tree is not None:
            for k in non_gnd_tree.query(tg.buffer(min_clearance_mm + 0.05)):
                ls, _, og, _, _, _ = non_gnd[int(k)]
                if layer not in ls:
                    continue
                if tg.distance(og) < min_clearance_mm - 1e-4:
                    return False
        return True

    def add_gnd_via(x: float, y: float) -> dict[str, Any]:
        rx, ry = round(float(x), 4), round(float(y), 4)
        v_dict = {
            "id": alloc_id(new_route, "v", used_ids),
            "net": gnd_net,
            "x": rx,
            "y": ry,
            "d": round(float(via_d), 4),
            "h": round(float(via_h), 4),
        }
        new_route["vias"].append(v_dict)
        added_vias.append(v_dict)
        placed_via_xy.append((rx, ry))
        gnd_copper.append((set(target_layers), Point(rx, ry).buffer(via_r, quad_segs=16), "via", v_dict["id"]))
        return v_dict

    def add_gnd_track(layer: str, pts: list[tuple[float, float]], w: float) -> dict[str, Any]:
        rpts = [[round(float(x), 4), round(float(y), 4)] for x, y in pts]
        t_dict = {
            "id": alloc_id(new_route, "t", used_ids),
            "net": gnd_net,
            "layer": layer,
            "w": round(float(w), 5),
            "pts": rpts,
        }
        new_route["tracks"].append(t_dict)
        added_tracks.append(t_dict)
        gnd_copper.append(({layer}, LineString(rpts).buffer(w / 2.0, quad_segs=10), "track", t_dict["id"]))
        return t_dict

    def find_best_via_in_component(
        comp_pads_list: list[dict[str, Any]],
        comp_pours_list: list[tuple[str, Polygon]],
        preferred_target: Any,
        fallback_target: Any,
    ) -> tuple[float, float] | None:
        # 1. Try VIPPO on SMD GND pads in this component.
        vippo_cands: list[tuple[int, int, float, float]] = []
        for p in comp_pads_list:
            if p["th"] or p["hole"] > 1e-6:
                continue
            cx, cy = round(p["c"][0], 4), round(p["c"][1], 4)
            pt = Point(cx, cy)
            if p["g"].buffer(0.015).contains(pt.buffer(via_r, quad_segs=16)):
                if can_place_via(cx, cy, allow_inside_pad=True, target_pad=p):
                    hit_pref = 1 if (not preferred_target.is_empty and preferred_target.contains(pt)) else 0
                    hit_fb = 1 if (not fallback_target.is_empty and fallback_target.contains(pt)) else 0
                    vippo_cands.append((hit_pref, hit_fb, cx, cy))
            elif p["g"].area > max(0.65, via_d * via_d * 3.0):
                inner = p["g"].buffer(-via_r)
                if not inner.is_empty:
                    for xx, yy in _scan_polygon_grid(inner, grid_step_mm, max_coarse_pts=600):
                        if can_place_via(xx, yy, allow_inside_pad=True, target_pad=p):
                            p2 = Point(xx, yy)
                            hit_pref = 1 if (not preferred_target.is_empty and preferred_target.contains(p2)) else 0
                            hit_fb = 1 if (not fallback_target.is_empty and fallback_target.contains(p2)) else 0
                            vippo_cands.append((hit_pref, hit_fb, xx, yy))
                            if hit_pref:
                                break
        if vippo_cands:
            vippo_cands.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best = vippo_cands[0]
            if best[0] == 1 or best[1] == 1 or not comp_pours_list:
                return best[2], best[3]

        # 2. Fine-grid scan inside poured copper polygon(s) of this component.
        if comp_pads_list:
            ref_cx = sum(p["c"][0] for p in comp_pads_list) / len(comp_pads_list)
            ref_cy = sum(p["c"][1] for p in comp_pads_list) / len(comp_pads_list)
        elif comp_pours_list:
            rp0 = comp_pours_list[0][1].representative_point()
            ref_cx, ref_cy = float(rp0.x), float(rp0.y)
        else:
            ref_cx, ref_cy = 0.0, 0.0

        grid_cands: list[tuple[int, int, float, float, float, float]] = []
        for _, pg in sorted(comp_pours_list, key=lambda item: item[1].area, reverse=True):
            zone = pg.buffer(-0.02)
            if zone.is_empty:
                zone = pg
            pts_scan = _scan_polygon_grid(zone, grid_step_mm)
            for xx, yy in pts_scan:
                if not can_place_via(xx, yy, allow_inside_pad=True):
                    continue
                pt = Point(xx, yy)
                hit_pref = 1 if (not preferred_target.is_empty and preferred_target.contains(pt)) else 0
                hit_fb = 1 if (not fallback_target.is_empty and fallback_target.contains(pt)) else 0
                bdist = float(pg.exterior.distance(pt))
                cdist = math.hypot(xx - ref_cx, yy - ref_cy)
                grid_cands.append((hit_pref, hit_fb, bdist, -cdist, xx, yy))
            if any(c[0] == 1 for c in grid_cands):
                break

        if grid_cands:
            grid_cands.sort(reverse=True)
            return grid_cands[0][4], grid_cands[0][5]

        # If VIPPO had a fallback candidate even without hitting preferred target, use it.
        if vippo_cands:
            return vippo_cands[0][2], vippo_cands[0][3]
        return None

    def find_bfs_bridge(
        layer: str,
        comp_pads_list: list[dict[str, Any]],
        comp_pours_list: list[tuple[str, Polygon]],
        main_same_layer: Any,
        main_other_layers: Any,
    ) -> tuple[str, list[tuple[float, float]]] | None:
        if not comp_pads_list:
            return None
        w_br = 0.10
        bufs = []
        for ls, _, og, _, _, _ in non_gnd:
            if layer in ls:
                bufs.append(og.buffer(min_clearance_mm + w_br / 2.0, quad_segs=5))
        blocked = unary_union(bufs) if bufs else Polygon()
        blocked_prep = prep(blocked) if not blocked.is_empty else None
        main_same_prep = prep(main_same_layer.buffer(-0.01)) if not main_same_layer.is_empty else None
        main_other_prep = prep(main_other_layers) if not main_other_layers.is_empty else None

        step = max(float(grid_step_mm), 0.05)
        xs = [p["c"][0] for p in comp_pads_list]
        ys = [p["c"][1] for p in comp_pads_list]
        ix_min = int(math.floor((min(xs) - 2.5) / step))
        ix_max = int(math.ceil((max(xs) + 2.5) / step))
        iy_min = int(math.floor((min(ys) - 2.5) / step))
        iy_max = int(math.ceil((max(ys) + 2.5) / step))

        pq: list[tuple[float, int, int, int]] = []
        seen: dict[tuple[int, int], float] = {}
        parent_map: dict[tuple[int, int], tuple[int, int]] = {}
        start_exact: dict[tuple[int, int], tuple[float, float]] = {}

        for p in comp_pads_list:
            if layer not in p["layers"]:
                continue
            sx = int(round(p["c"][0] / step))
            sy = int(round(p["c"][1] / step))
            if blocked_prep is None or not blocked_prep.contains(Point(sx * step, sy * step)):
                heapq.heappush(pq, (0.0, sx, sy, -1))
                seen[(sx, sy)] = 0.0
                start_exact[(sx, sy)] = (p["c"][0], p["c"][1])

        dirs = (
            (1, 0, 1.0),
            (-1, 0, 1.0),
            (0, 1, 1.0),
            (0, -1, 1.0),
            (1, 1, 1.4142),
            (1, -1, 1.4142),
            (-1, 1, 1.4142),
            (-1, -1, 1.4142),
        )
        visited = 0
        max_visits = 12000

        while pq and visited < max_visits:
            cost, gx, gy, prev_d = heapq.heappop(pq)
            if cost > seen.get((gx, gy), 1e9) + 1e-6 or cost > 55.0:
                continue
            visited += 1
            px, py = round(gx * step, 4), round(gy * step, 4)
            pt = Point(px, py)

            hit_kind: str | None = None
            if main_same_prep is not None and main_same_prep.contains(pt):
                hit_kind = "MAIN_POUR"
            elif (
                cost > 0.1
                and main_other_prep is not None
                and main_other_prep.contains(pt)
                and can_place_via(px, py, allow_inside_pad=True)
            ):
                hit_kind = "NEW_VIA"

            if hit_kind is not None:
                path: list[tuple[float, float]] = [(px, py)]
                cur = (gx, gy)
                while cur in parent_map:
                    cur = parent_map[cur]
                    path.append(
                        start_exact.get(cur, (round(cur[0] * step, 4), round(cur[1] * step, 4)))
                    )
                path.reverse()
                # Simplify collinear vertices.
                simp = [path[0]]
                for q in path[1:]:
                    if len(simp) >= 2:
                        a, b = simp[-2], simp[-1]
                        if abs((b[0] - a[0]) * (q[1] - b[1]) - (b[1] - a[1]) * (q[0] - b[0])) < 1e-6:
                            simp[-1] = q
                            continue
                    simp.append(q)
                if len(simp) >= 2 and can_place_track(layer, simp, w_br):
                    return hit_kind, simp

            for di, (dx, dy, dc) in enumerate(dirs):
                nx, ny = gx + dx, gy + dy
                if not (ix_min <= nx <= ix_max and iy_min <= ny <= iy_max):
                    continue
                npx, npy = nx * step, ny * step
                if blocked_prep is not None:
                    if blocked_prep.contains(Point(npx, npy)):
                        continue
                    if dx and dy and blocked_prep.contains(
                        Point((gx + 0.5 * dx) * step, (gy + 0.5 * dy) * step)
                    ):
                        continue
                turn_pen = 0.0 if (prev_d == -1 or prev_d == di) else 0.35
                nc = cost + dc + turn_pen
                if nc < seen.get((nx, ny), 1e9):
                    seen[(nx, ny)] = nc
                    parent_map[(nx, ny)] = (gx, gy)
                    heapq.heappush(pq, (nc, nx, ny, di))
        return None

    # Iterative multi-layer island solver.
    for _ in range(4):
        if len(sim_cur["components"]) <= 1 and not sim_cur["unconnected_pads"]:
            break

        internal = sim_cur["_internal"]
        ranked_roots = internal["ranked_roots"]
        comp_pads = internal["comp_pads"]
        comp_pours = internal["comp_pours"]
        main_root = ranked_roots[0]

        main_by_lay: dict[str, list[Polygon]] = collections.defaultdict(list)
        for lay, pg in comp_pours[main_root]:
            main_by_lay[lay].append(pg)
        main_union_lay = {
            lay: (unary_union(gs) if gs else Polygon())
            for lay, gs in main_by_lay.items()
        }

        progress = False

        # Step A: If Main only occupies a single layer while another layer has a
        # continuous pourable plane bridging Main and isolated components, drop
        # one stitching via in Main first to energize that bridge plane.
        if len(target_layers) >= 2 and len(main_by_lay) <= 1:
            iso_geoms = [
                pg
                for r in ranked_roots[1:]
                for _, pg in comp_pours[r]
            ] + [
                p["g"]
                for r in ranked_roots[1:]
                for p in comp_pads[r]
            ]
            main_geoms = [pg for _, pg in comp_pours[main_root]] + [
                p["g"] for p in comp_pads[main_root]
            ]
            iso_u = unary_union(iso_geoms) if iso_geoms else Polygon()
            main_u = unary_union(main_geoms) if main_geoms else Polygon()
            bridge_polys: list[Polygon] = []
            for lay in target_layers:
                if lay in main_by_lay:
                    continue
                for pg in pourable[lay]:
                    if pg.intersects(main_u) and pg.intersects(iso_u):
                        bridge_polys.append(pg)
            if bridge_polys:
                bridge_u = unary_union(bridge_polys)
                spot = find_best_via_in_component(
                    comp_pads[main_root],
                    comp_pours[main_root],
                    preferred_target=bridge_u,
                    fallback_target=bridge_u,
                )
                if spot is not None:
                    add_gnd_via(spot[0], spot[1])
                    progress = True
                    sim_cur = _simulate_from_base(
                        gnd_net, target_layers, pourable, gnd_pads, gnd_copper
                    )
                    if len(sim_cur["components"]) <= 1 and not sim_cur["unconnected_pads"]:
                        break
                    internal = sim_cur["_internal"]
                    ranked_roots = internal["ranked_roots"]
                    comp_pads = internal["comp_pads"]
                    comp_pours = internal["comp_pours"]
                    main_root = ranked_roots[0]
                    main_by_lay.clear()
                    for lay, pg in comp_pours[main_root]:
                        main_by_lay[lay].append(pg)
                    main_union_lay = {
                        lay: (unary_union(gs) if gs else Polygon())
                        for lay, gs in main_by_lay.items()
                    }

        # Step B: Stitch every isolated component to Main.
        for r in ranked_roots[1:]:
            c_pads = comp_pads[r]
            c_pours = comp_pours[r]
            c_layers = {lay for lay, _ in c_pours} | {
                lay for p in c_pads for lay in p["layers"] if lay in target_set
            }

            other_main = [
                main_union_lay[lay]
                for lay in target_layers
                if lay not in c_layers and lay in main_union_lay and not main_union_lay[lay].is_empty
            ]
            if not other_main:
                other_main = [
                    main_union_lay[lay]
                    for lay in target_layers
                    if lay in main_union_lay and not main_union_lay[lay].is_empty
                ]
            pref_target = unary_union(other_main) if other_main else Polygon()

            other_pourable = [
                pourable_union[lay]
                for lay in target_layers
                if lay not in c_layers and not pourable_union[lay].is_empty
            ]
            fb_target = unary_union(other_pourable) if other_pourable else Polygon()

            spot = find_best_via_in_component(
                c_pads, c_pours, preferred_target=pref_target, fallback_target=fb_target
            )
            if spot is not None:
                add_gnd_via(spot[0], spot[1])
                progress = True
                continue

            # Fallback: Short same-layer bridge track to Main pour or clean open-field via.
            for lay in sorted(c_layers, key=lambda l_name: target_layers.index(l_name)):
                res = find_bfs_bridge(
                    lay,
                    c_pads,
                    c_pours,
                    main_same_layer=main_union_lay.get(lay, Polygon()),
                    main_other_layers=pref_target if not pref_target.is_empty else fb_target,
                )
                if res is not None:
                    hit_kind, path = res
                    add_gnd_track(lay, path, w=0.10)
                    if hit_kind == "NEW_VIA":
                        add_gnd_via(path[-1][0], path[-1][1])
                    progress = True
                    break

        if not progress:
            break

        sim_cur = _simulate_from_base(
            gnd_net, target_layers, pourable, gnd_pads, gnd_copper
        )

    def _summarize(sim: dict[str, Any]) -> dict[str, Any]:
        return {
            "components": len(sim["components"]),
            "isolated_islands": len(sim["isolated_islands"]),
            "unconnected_pads": list(sim["unconnected_pads"]),
            "connected_gnd_pads": sim["connected_gnd_pads"],
            "total_gnd_pads": sim["total_gnd_pads"],
            "pour_area_mm2": dict(sim["pour_area_mm2"]),
        }

    report = {
        "gnd_net": gnd_net,
        "layers": target_layers,
        "before": _summarize(sim_before),
        "after": _summarize(sim_cur),
        "vias_added": added_vias,
        "tracks_added": added_tracks,
        "solved": len(sim_cur["components"]) <= 1 and len(sim_cur["unconnected_pads"]) == 0,
    }
    return new_route, report
