"""Rectangular SMD pad perpendicular-exit fixer (padfix).

Ensures tracks exiting elongated rectangular SMD pads leave perpendicular to the
pad edge rather than slicing across pad corners, verifying every candidate fix
against opposite-net copper clearance via Shapely before applying it.
"""

from __future__ import annotations

import copy
from collections import Counter
import math
from typing import Any

from shapely.geometry import LineString, Point
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ._geom import (
    board_layers,
    board_outline,
    extract_copper_objects,
    extract_pads,
    normalize_route_primitives,
    track_geom,
    via_layers_span,
)
from ..checks._geom import apply_drop_ad, iter_merged_primitives

_GUARDED_CRAFT_KINDS: frozenset[str] = frozenset(
    {
        "BAD_CORNER",
        "END_HOOK",
        "FALSE_90_CAP",
        "Z_KINK",
        "V_SPIKE",
        "ACUTE_JUNCTION",
        "PAD_ACUTE_NOTCH",
    }
)


def _roundish(poly: Any) -> bool:
    """Return True when a pad polygon is circular or near-circular."""
    x0, y0, x1, y1 = poly.bounds
    w, h = x1 - x0, y1 - y0
    if w <= 1e-9 or h <= 1e-9:
        return True
    return (
        abs(w - h) < 0.02
        and poly.area > 0.7 * math.pi * (w / 2.0) ** 2
        and poly.area < 0.9 * w * h
    )


def _pad_axes(pad: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    """Return unit vectors (u_w, u_h) aligned with pad local width and height."""
    rad = math.radians(float(pad.get("arot", 0.0)))
    ca, sa = math.cos(rad), math.sin(rad)
    return (ca, sa), (-sa, ca)


def _is_aligned(
    vec: tuple[float, float],
    ax_u: tuple[float, float],
    ax_v: tuple[float, float],
    tol_deg: float = 3.0,
) -> bool:
    """Return True when ``vec`` is within ``tol_deg`` of either pad local axis."""
    pu = abs(vec[0] * ax_u[0] + vec[1] * ax_u[1])
    pv = abs(vec[0] * ax_v[0] + vec[1] * ax_v[1])
    hi = max(pu, pv)
    if hi < 1e-9:
        return True
    return min(pu, pv) < math.tan(math.radians(tol_deg)) * hi


def _short_steps(pts):
    """Compare undirected segments as a multiset, preserving input precision."""
    return Counter(
        tuple(sorted((tuple(a), tuple(b))))
        for a, b in zip(pts, pts[1:])
        if math.dist(a, b) < 0.08 - 1e-10
    )


def _clean_polyline(pts: list[tuple[float, float]]) -> list[list[float]]:
    """Round polyline coordinates and drop zero-length / redundant collinear steps."""
    out: list[list[float]] = []
    for x, y in pts:
        p = [round(float(x), 4), round(float(y), 4)]
        if out and math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) < 1e-5:
            continue
        out.append(p)
    return out


def _ray_pad_exit_dist(
    origin: tuple[float, float],
    direction: tuple[float, float],
    pad_poly: Any,
) -> float | None:
    """Measure distance from ``origin`` along unit ``direction`` to pad boundary."""
    x0, y0, x1, y1 = pad_poly.bounds
    span = math.hypot(x1 - x0, y1 - y0) + 1.0
    far = (origin[0] + direction[0] * span, origin[1] + direction[1] * span)
    inter = LineString([origin, far]).intersection(pad_poly.boundary)
    if inter.is_empty:
        return None
    pts = [inter] if inter.geom_type == "Point" else list(getattr(inter, "geoms", []))
    pt_only = [p for p in pts if p.geom_type == "Point"]
    if not pt_only:
        return None
    o = Point(origin)
    return min(o.distance(p) for p in pt_only)


def _has_acute_turn(pts: list[list[float]]) -> bool:
    """Return True if any interior turn exceeds 95 degrees (acute fold-back)."""
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        ux, uy = b[0] - a[0], b[1] - a[1]
        vx, vy = c[0] - b[0], c[1] - b[1]
        lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
        if lu < 1e-6 or lv < 1e-6:
            continue
        cos_a = max(-1.0, min(1.0, (ux * vx + uy * vy) / (lu * lv)))
        if math.degrees(math.acos(cos_a)) > 95.0:
            return True
    return False


def _pad_acute_notches(
    pts: list[Any],
    width_mm: float,
    pad: dict[str, Any],
    *,
    min_notch_deg: float = 85.0,
) -> list[tuple[float, float, float]]:
    """Return ``(x, y, air_angle_deg)`` for every concave ``< min_notch_deg`` air notch
    formed by oblique segments of ``pts`` against ``pad``'s merged copper outline."""
    if pad.get("th"):
        return []
    pshape = str(pad.get("shape") or "").lower()
    if pshape in {"circle", "round", "oval", "ellipse"} or _roundish(pad["g"]):
        return []
    pad_g = pad["g"]
    pad_rot = float(pad.get("arot", 0.0))
    touch_buf = pad_g.buffer(0.015 + max(width_mm * 0.5, 0.0))
    contain_buf = pad_g.buffer(0.02)
    oblique_segs: list[LineString] = []
    near_segs: list[LineString] = []
    clip_env = pad_g.buffer(0.65, quad_segs=12)
    for a, b in zip(pts, pts[1:]):
        dx, dy = float(b[0]) - float(a[0]), float(b[1]) - float(a[1])
        seg_len = math.hypot(dx, dy)
        if seg_len <= 1e-6:
            continue
        ls = LineString([(float(a[0]), float(a[1])), (float(b[0]), float(b[1]))])
        if clip_env.intersects(ls):
            near_segs.append(ls)
        if not touch_buf.intersects(ls) or contain_buf.contains(ls):
            continue
        seg_ang = math.degrees(math.atan2(dy, dx))
        rel_mod = abs((seg_ang - pad_rot) % 90.0)
        if 12.0 <= rel_mod <= 78.0:
            oblique_segs.append(ls)
    if not oblique_segs:
        return []

    hw = max(float(width_mm) * 0.5, 0.02)
    oblique_bufs = [
        ls.buffer(hw, cap_style=1, join_style=1, quad_segs=12) for ls in oblique_segs
    ]
    cu_parts: list[Any] = [pad_g]
    for ls in near_segs:
        cu_parts.append(ls.buffer(hw, cap_style=1, join_style=1, quad_segs=12))
    merged = unary_union(cu_parts).intersection(clip_env)
    if merged.is_empty:
        return []
    merged = merged.simplify(0.0025, preserve_topology=True)
    polys = (
        [merged]
        if merged.geom_type == "Polygon"
        else [g for g in getattr(merged, "geoms", ()) if g.geom_type == "Polygon"]
    )
    pad_bnd = pad_g.boundary
    clip_bnd = clip_env.boundary
    notches: list[tuple[float, float, float]] = []
    for poly_raw in polys:
        if poly_raw.is_empty:
            continue
        poly_ccw = orient(poly_raw, sign=1.0)
        for ring in (poly_ccw.exterior, *poly_ccw.interiors):
            rcoords = list(ring.coords)[:-1]
            rn = len(rcoords)
            if rn < 3:
                continue
            for vi in range(rn):
                p_curr = (float(rcoords[vi][0]), float(rcoords[vi][1]))
                pt_c = Point(p_curr)
                if pad_bnd.distance(pt_c) > 0.025:
                    continue
                if clip_bnd.distance(pt_c) < 0.03:
                    continue
                if not any(ob.boundary.distance(pt_c) <= 0.025 for ob in oblique_bufs):
                    continue
                p_prev = (float(rcoords[(vi - 1) % rn][0]), float(rcoords[(vi - 1) % rn][1]))
                p_next = (float(rcoords[(vi + 1) % rn][0]), float(rcoords[(vi + 1) % rn][1]))
                dx1, dy1 = p_prev[0] - p_curr[0], p_prev[1] - p_curr[1]
                dx2, dy2 = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
                l1, l2 = math.hypot(dx1, dy1), math.hypot(dx2, dy2)
                if l1 < 0.04 or l2 < 0.04:
                    continue
                vin_x, vin_y = -dx1, -dy1
                if (vin_x * dy2 - vin_y * dx2) >= -1e-9:
                    continue
                cos_a = max(-1.0, min(1.0, (dx1 * dx2 + dy1 * dy2) / (l1 * l2)))
                air_ang = math.degrees(math.acos(cos_a))
                if 10.0 <= air_ang < min_notch_deg:
                    notches.append((p_curr[0], p_curr[1], air_ang))
    return notches


def padfix_route(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    placements: dict[str, dict[str, Any]] | None = None,
    min_clearance_mm: float = 0.10,
    min_aspect: float = 1.15,
    stub_margin_mm: float = 0.05,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Straighten diagonal track exits from rectangular SMD pads.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary (``tracks``, ``vias``, ``arcs``, ``regions``). Not mutated.
    placements:
        Optional component placement overrides.
    min_clearance_mm:
        Minimum Shapely copper clearance to opposite-net objects required to
        accept a candidate fix.
    min_aspect:
        Minimum ``max(w, h) / min(w, h)`` pad aspect ratio to treat as an
        elongated rectangular SMD pad.
    stub_margin_mm:
        Minimum straight exit distance past the pad boundary before turning.

    Returns
    -------
    tuple[dict, dict]
        ``(new_route, stats)`` where ``new_route`` is a deep copy with verified
        pad-exit fixes applied.
    """
    new_route = normalize_route_primitives(route)
    tracks = new_route.setdefault("tracks", [])
    pads = extract_pads(board, placements)

    static_objs = extract_copper_objects(
        board,
        new_route,
        placements=placements,
        pads=pads,
        include_route_tracks=False,
    )
    static_tree = STRtree([o[2] for o in static_objs]) if static_objs else None
    outline = board_outline(board)

    track_geoms: dict[str, Any] = {}
    for idx, t in enumerate(tracks):
        tid = str(t.get("id", f"t_{idx}"))
        track_geoms[tid] = track_geom(t)

    def _rebuild_ends() -> dict[tuple[str, str], list[tuple[float, float]]]:
        m: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for tr in tracks:
            pts = tr.get("pts", [])
            if len(pts) >= 2:
                key = (str(tr["net"]), str(tr["layer"]))
                m.setdefault(key, []).extend(
                    [(float(pts[0][0]), float(pts[0][1])), (float(pts[-1][0]), float(pts[-1][1]))]
                )
        return m

    ends = _rebuild_ends()

    # Collect immutable same-net via center anchors across spanned copper layers so
    # corner straightening (Strategy 1a/1b/2) never detaches a track from a via.
    all_layers = board_layers(board)
    replace_nets = set(new_route.get("replace_nets", []) or [])
    drop_vias = {int(i) for i in ((new_route.get("drop_ad") or {}).get("vias") or [])}
    via_anchors: dict[tuple[str, str], list[tuple[float, float]]] = {}
    for vi, v in enumerate(board.get("vias", []) or []):
        if vi in drop_vias:
            continue
        if isinstance(v, dict):
            vnet = str(v.get("net") or "")
            if not vnet or vnet in replace_nets:
                continue
            vx, vy = float(v["x"]), float(v["y"])
            vspan = via_layers_span(all_layers, v.get("l1"), v.get("l2"))
        else:
            vnet = str(v[4] or "")
            if not vnet or vnet in replace_nets:
                continue
            vx, vy = float(v[0]), float(v[1])
            l1 = str(v[5]) if len(v) > 5 else None
            l2 = str(v[6]) if len(v) > 6 else None
            vspan = via_layers_span(all_layers, l1, l2)
        for lay in vspan:
            via_anchors.setdefault((vnet, lay), []).append((vx, vy))
    for v in new_route.get("vias", []) or []:
        vnet = str(v.get("net") or "")
        if not vnet:
            continue
        vx, vy = float(v["x"]), float(v["y"])
        vspan = via_layers_span(all_layers, v.get("l1"), v.get("l2"))
        for lay in vspan:
            via_anchors.setdefault((vnet, lay), []).append((vx, vy))

    via_anchor_tol = 0.02

    # Pre-index per-net static primitives & pads for incremental craft-defect guards.
    board_eff, rt_eff = apply_drop_ad(board, new_route)
    replace_nets_eff = set((rt_eff or {}).get("replace_nets", []) or [])
    static_tr_all, merged_vias_all, merged_arcs_all, merged_regs_all = iter_merged_primitives(
        board_eff,
        {
            "arcs": (rt_eff or {}).get("arcs", []),
            "vias": (rt_eff or {}).get("vias", []),
            "regions": (rt_eff or {}).get("regions", []),
            "replace_nets": list(replace_nets_eff),
        },
    )
    static_net_tracks: dict[str, list[dict[str, Any]]] = {}
    for st in static_tr_all:
        sn = str(st.get("net") or "")
        if sn:
            static_net_tracks.setdefault(sn, []).append(st)
    net_vias_map: dict[str, list[dict[str, Any]]] = {}
    for mv in merged_vias_all:
        mn = str(mv.get("net") or "")
        if mn:
            net_vias_map.setdefault(mn, []).append(mv)
    net_arcs_map: dict[str, list[dict[str, Any]]] = {}
    for ma in merged_arcs_all:
        mn = str(ma.get("net") or "")
        if mn:
            net_arcs_map.setdefault(mn, []).append(ma)
    net_regs_map: dict[str, list[dict[str, Any]]] = {}
    for mr in merged_regs_all:
        mn = str(mr.get("net") or "")
        if mn:
            net_regs_map.setdefault(mn, []).append(mr)
    net_comps_map: dict[str, dict[str, Any]] = {}
    for ref, comp in (board_eff.get("comps") or {}).items():
        pads_by_n: dict[str, list[dict[str, Any]]] = {}
        for rp in comp.get("pads") or []:
            pn = str(rp.get("net") or "")
            if pn:
                pads_by_n.setdefault(pn, []).append(rp)
        for pn, plist in pads_by_n.items():
            comp_copy = dict(comp)
            comp_copy["pads"] = plist
            net_comps_map.setdefault(pn, {})[ref] = comp_copy
    net_state_ver: dict[str, int] = {}
    net_craft_cache: dict[tuple[str, int], tuple[Counter[str], list[dict[str, Any]]]] = {}

    def _net_craft_audit(
        t_net: str,
        target_track: dict[str, Any] | None,
        cand_pts: list[list[float]] | None,
    ) -> tuple[Counter[str], list[dict[str, Any]]]:
        from ..checks.net_audit import scan_craft_defects

        cur_tracks_net: list[dict[str, Any]] = []
        for tr in tracks:
            if str(tr.get("net") or "") != t_net:
                continue
            if target_track is not None and tr is target_track and cand_pts is not None:
                tr_cand = {k: v for k, v in tr.items() if k != "segs"}
                tr_cand["pts"] = cand_pts
                cur_tracks_net.append(tr_cand)
            else:
                cur_tracks_net.append(tr)
        mini_board = {
            "layers": all_layers,
            "outline": board_eff.get("outline", []),
            "comps": net_comps_map.get(t_net, {}),
            "tracks": static_net_tracks.get(t_net, []),
            "arcs": net_arcs_map.get(t_net, []),
            "vias": net_vias_map.get(t_net, []),
            "regions": net_regs_map.get(t_net, []),
        }
        mini_route = {"tracks": cur_tracks_net}
        audit_res = scan_craft_defects(
            mini_board,
            mini_route,
            placements=placements,
            skip_nets=set(),
        )
        guarded = [f for f in audit_res["findings"] if f["kind"] in _GUARDED_CRAFT_KINDS]
        return Counter(f["kind"] for f in guarded), guarded

    def _check_craft_regression(
        t_net: str,
        track: dict[str, Any],
        cand_pts: list[list[float]],
    ) -> tuple[bool, str]:
        if not t_net:
            return True, "ok"
        ver = net_state_ver.get(t_net, 0)
        ck = (t_net, ver)
        if ck not in net_craft_cache:
            net_craft_cache[ck] = _net_craft_audit(t_net, None, None)
        orig_counts, orig_guarded = net_craft_cache[ck]
        cand_counts, cand_guarded = _net_craft_audit(t_net, track, cand_pts)
        for kind in sorted(_GUARDED_CRAFT_KINDS):
            if cand_counts[kind] > orig_counts[kind]:
                return False, f"new_{kind.lower()}"
        # Also block introducing a brand-new defect at a different location while
        # merely eliminating an unrelated pre-existing defect of the same kind.
        for cf in cand_guarded:
            cx, cy = float(cf.get("x", 0.0)), float(cf.get("y", 0.0))
            if not any(
                of["kind"] == cf["kind"]
                and of["layer"] == cf["layer"]
                and math.hypot(cx - float(of.get("x", 0.0)), cy - float(of.get("y", 0.0))) <= 0.25
                for of in orig_guarded
            ):
                return False, f"new_{cf['kind'].lower()}"
        return True, "ok"

    def _preserves_vias(
        cand_clean: list[list[float]],
        attached_vias: list[tuple[float, float]],
    ) -> bool:
        if not attached_vias:
            return True
        if len(cand_clean) < 2:
            return False
        cand_ls = LineString([(p[0], p[1]) for p in cand_clean])
        return all(cand_ls.distance(Point(vx, vy)) <= via_anchor_tol for vx, vy in attached_vias)

    def _is_clear(
        track: dict[str, Any],
        tid: str,
        cand_pts: list[list[float]],
        orig_in_outline: bool,
    ) -> tuple[bool, str]:
        if len(cand_pts) < 2:
            return False, "degenerate"
        # Check the rounded result of every strategy, in either exit direction.
        # Preserve pre-existing small steps, but never introduce another copy.
        for a, b in _short_steps(cand_pts) - _short_steps(track["pts"]):
            # The complete stroked step (not just its center) must fit in a
            # same-layer pad to be invisible outside the pad copper.
            step = LineString([a, b]).buffer(float(track["w"]) / 2, quad_segs=24)
            if not any(p["net"] == track["net"] and track["layer"] in p["layers"]
                       and not p["th"] and p["g"].covers(step) for p in pads):
                return False, "new_short_segment"
        cand_g = LineString([(p[0], p[1]) for p in cand_pts]).buffer(
            float(track["w"]) / 2.0, quad_segs=12
        )
        if orig_in_outline and not outline.is_empty and not outline.contains(cand_g):
            return False, "outside_outline"

        t_net = str(track.get("net") or "")
        t_lay = str(track["layer"])
        t_w = float(track["w"])
        orig_pts = track["pts"]
        cand_ls = LineString([(p[0], p[1]) for p in cand_pts])
        orig_segs_set = {
            tuple(sorted(((round(float(a[0]), 4), round(float(a[1]), 4)),
                          (round(float(b[0]), 4), round(float(b[1]), 4)))))
            for a, b in zip(orig_pts, orig_pts[1:])
        }
        new_seg_geoms = [
            LineString([(float(a[0]), float(a[1])), (float(b[0]), float(b[1]))])
            for a, b in zip(cand_pts, cand_pts[1:])
            if tuple(sorted(((round(float(a[0]), 4), round(float(a[1]), 4)),
                             (round(float(b[0]), 4), round(float(b[1]), 4))))) not in orig_segs_set
        ]
        if new_seg_geoms:
            for p in pads:
                if p["net"] != t_net or t_lay not in p["layers"] or p.get("th"):
                    continue
                check_buf = p["g"].buffer(0.05 + t_w * 0.5)
                if not any(check_buf.intersects(sg) for sg in new_seg_geoms):
                    continue
                if not cand_ls.intersects(check_buf):
                    continue
                cand_notches = _pad_acute_notches(cand_pts, t_w, p)
                if cand_notches:
                    orig_notches = _pad_acute_notches(orig_pts, t_w, p)
                    for nx, ny, nang in cand_notches:
                        if not any(
                            math.hypot(nx - ox, ny - oy) <= 0.15 and nang >= oang - 2.0
                            for ox, oy, oang in orig_notches
                        ):
                            return False, "new_pad_acute_notch"

        if static_tree is not None:
            for j in static_tree.query(cand_g.buffer(min_clearance_mm + 0.05)):
                ls, onet, og, kind, ident, _ = static_objs[int(j)]
                if t_lay not in ls:
                    continue
                if onet and onet == t_net:
                    continue
                if cand_g.distance(og) < min_clearance_mm - 1e-4:
                    return False, f"clearance:{kind}:{ident}"

        for idx_o, other in enumerate(tracks):
            oid = str(other.get("id", f"t_{idx_o}"))
            if oid == tid or str(other["layer"]) != t_lay:
                continue
            onet = str(other.get("net") or "")
            if onet and onet == t_net:
                continue
            og = track_geoms[oid]
            if cand_g.distance(og) < min_clearance_mm - 1e-4:
                return False, f"clearance:track:{oid}"

        ok_craft, why_craft = _check_craft_regression(t_net, track, cand_pts)
        if not ok_craft:
            return False, why_craft

        return True, "ok"

    margins = sorted(
        {
            round(m, 5)
            for m in (0.20, 0.10, stub_margin_mm)
            if m >= stub_margin_mm - 1e-9
        },
        reverse=True,
    )
    if not margins:
        margins = [max(0.01, float(stub_margin_mm))]

    fixed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for idx, t in enumerate(tracks):
        tid = str(t.get("id", f"t_{idx}"))
        t_net = str(t.get("net") or "")
        t_lay = str(t["layer"])
        if not t_net:
            continue

        for side in (0, 1):
            raw_pts = t.get("pts", [])
            if len(raw_pts) < 2:
                continue
            P = [(float(p[0]), float(p[1])) for p in raw_pts]
            if side:
                P = P[::-1]

            E, F = P[0], P[1]
            d = (F[0] - E[0], F[1] - E[1])
            if math.hypot(*d) < 1e-6:
                continue

            pad = None
            pt_e = Point(E)
            for p in pads:
                if (
                    p["net"] == t_net
                    and t_lay in p["layers"]
                    and not p["th"]
                    and p["hole"] <= 1e-6
                    and p["g"].buffer(1e-3).contains(pt_e)
                ):
                    pad = p
                    break
            if pad is None:
                continue
            if pad["shape"].lower() == "circle" or _roundish(pad["g"]):
                continue
            aspect = max(pad["w"], pad["h"]) / max(min(pad["w"], pad["h"]), 1e-9)
            if aspect < min_aspect - 1e-9:
                continue

            ax_u, ax_v = _pad_axes(pad)
            if _is_aligned(d, ax_u, ax_v):
                continue

            seg_ef = LineString([E, F])
            has_t = any(
                seg_ef.distance(Point(q)) < 1e-3
                and math.dist(q, E) > 1e-3
                and math.dist(q, F) > 1e-3
                for q in ends.get((t_net, t_lay), [])
            )
            layer_vias = via_anchors.get((t_net, t_lay), [])
            orig_ls = LineString(P)
            attached_vias = [q for q in layer_vias if orig_ls.distance(Point(q)) <= via_anchor_tol]
            via_on_exit = any(
                seg_ef.distance(Point(q)) <= via_anchor_tol
                and math.dist(q, E) > 1e-3
                and math.dist(q, F) > 1e-3
                for q in layer_vias
            )
            via_at_f = any(math.dist(q, F) <= via_anchor_tol for q in layer_vias)
            pad_tag = f"{pad['ref']}.{pad['pin']}"
            if has_t or via_on_exit or via_at_f:
                skipped.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "reason": (
                            "via_on_exit"
                            if via_on_exit
                            else ("via_anchor_protected" if via_at_f else "t_junction_on_exit")
                        ),
                    }
                )
                continue

            orig_in_outline = not outline.is_empty and outline.contains(track_geoms[tid])
            accepted_q: list[list[float]] | None = None
            accepted_mode = ""
            skip_reason = "no_valid_candidate"

            # Strategy 1: Preserve downstream orthogonal segment (exact battle-tested shift).
            if len(P) >= 3:
                G = P[2]
                e = (G[0] - F[0], G[1] - F[1])
                le = math.hypot(*e)
                if le > 1e-6 and _is_aligned(e, ax_u, ax_v):
                    a = (e[0] / le, e[1] / le)

                    # Case 1a: F lies strictly inside the pad -> project E orthogonally.
                    if pad["g"].buffer(-0.02).contains(Point(F)):
                        proj = (E[0] - F[0]) * a[0] + (E[1] - F[1]) * a[1]
                        Fp = (F[0] + a[0] * proj, F[1] + a[1] * proj)
                        cand = [E, Fp] + P[2:]
                        if side:
                            cand = cand[::-1]
                        cand_clean = _clean_polyline(cand)
                        if not _preserves_vias(cand_clean, attached_vias):
                            skip_reason = "via_anchor_protected"
                        else:
                            ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                            if ok:
                                accepted_q = cand_clean
                                accepted_mode = "orthogonal_inside_pad"
                            else:
                                skip_reason = why

                    # Case 1b: F is outside the pad with a forward turn -> shift diagonal outward.
                    if accepted_q is None and (a[0] * d[0] + a[1] * d[1]) > 0:
                        ex = _ray_pad_exit_dist(E, a, pad["g"])
                        if ex is not None:
                            for mg in margins:
                                k = ex + mg
                                if math.dist(F, G) < k + 0.02:
                                    skip_reason = "next_segment_too_short"
                                    continue
                                E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                                F2 = (F[0] + a[0] * k, F[1] + a[1] * k)
                                cand = [E, E2, F2] + P[2:]
                                if side:
                                    cand = cand[::-1]
                                cand_clean = _clean_polyline(cand)
                                if not _preserves_vias(cand_clean, attached_vias):
                                    skip_reason = "via_anchor_protected"
                                    continue
                                ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                                if ok:
                                    accepted_q = cand_clean
                                    accepted_mode = f"shifted_exit_k={k:.3f}"
                                    break
                                skip_reason = why
                    elif accepted_q is None:
                        skip_reason = "obtuse_turn_at_f"

            # Strategy 2: Direct diagonal exit (2-point track or non-orthogonal next seg).
            if accepted_q is None and not pad["g"].buffer(-0.02).contains(Point(F)):
                # Prefer exiting along pad's long axis first (avoids adjacent pins), then short axis.
                ordered_axes = (ax_u, ax_v) if pad["w"] >= pad["h"] else (ax_v, ax_u)
                for raw_a, raw_b in (
                    (ordered_axes[0], ordered_axes[1]),
                    (ordered_axes[1], ordered_axes[0]),
                ):
                    dot_a = d[0] * raw_a[0] + d[1] * raw_a[1]
                    dot_b = d[0] * raw_b[0] + d[1] * raw_b[1]
                    if abs(dot_a) < 1e-6 or abs(dot_b) < 1e-6:
                        continue
                    a = raw_a if dot_a > 0 else (-raw_a[0], -raw_a[1])
                    b = raw_b if dot_b > 0 else (-raw_b[0], -raw_b[1])
                    proj_a = abs(dot_a)
                    proj_b = abs(dot_b)
                    ex = _ray_pad_exit_dist(E, a, pad["g"])
                    if ex is None:
                        continue
                    for mg in margins:
                        k = ex + mg
                        if k >= proj_a - 0.02:
                            skip_reason = "segment_too_short_for_stub"
                            continue
                        ra = proj_a - k
                        rb = proj_b
                        if abs(ra - rb) < 1e-4:
                            E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                            prefix = [E, E2, F]
                        elif ra > rb:
                            k_ext = proj_a - rb
                            E2 = (E[0] + a[0] * k_ext, E[1] + a[1] * k_ext)
                            prefix = [E, E2, F]
                        else:
                            E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                            M = (
                                E2[0] + a[0] * ra + b[0] * ra,
                                E2[1] + a[1] * ra + b[1] * ra,
                            )
                            prefix = [E, E2, M, F]
                        cand = prefix + P[2:]
                        if side:
                            cand = cand[::-1]
                        cand_clean = _clean_polyline(cand)
                        if _has_acute_turn(cand_clean):
                            skip_reason = "acute_turn"
                            continue
                        if not _preserves_vias(cand_clean, attached_vias):
                            skip_reason = "via_anchor_protected"
                            continue
                        ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                        if ok:
                            accepted_q = cand_clean
                            accepted_mode = f"dogleg_exit_k={k:.3f}"
                            break
                        skip_reason = why
                    if accepted_q is not None:
                        break

            if accepted_q is not None:
                t["pts"] = accepted_q
                t.pop("segs", None)
                track_geoms[tid] = track_geom(t)
                ends = _rebuild_ends()
                net_state_ver[t_net] = net_state_ver.get(t_net, 0) + 1
                fixed.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "mode": accepted_mode,
                    }
                )
            else:
                skipped.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "reason": skip_reason,
                    }
                )

    stats = {
        "fixed": len(fixed),
        "skipped": len(skipped),
        "total_tracks": len(tracks),
        "details": fixed,
        "skipped_details": skipped,
    }
    return new_route, stats
