"""Zone-boundary segment splitting and minimum track-width finalization.

Splits tracks crossing fine-pitch / BGA zone boundaries and widens external
segments up to ``default_min_width_mm`` while enforcing Shapely opposite-net
clearance and fine-pitch pad-escape neck preservation.
"""

from __future__ import annotations

import copy
import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ._geom import (
    alloc_id,
    arc_geom,
    arc_to_points,
    board_layers,
    extract_copper_objects,
    extract_pads,
    track_geom,
)


def _extract_cut_points(geom: Any) -> list[tuple[float, float]]:
    """Extract 2D cut coordinates from a Shapely boundary intersection."""
    if geom.is_empty:
        return []
    gtype = geom.geom_type
    if gtype == "Point":
        return [(float(geom.x), float(geom.y))]
    if gtype == "LineString":
        coords = list(geom.coords)
        return [(float(coords[0][0]), float(coords[0][1])), (float(coords[-1][0]), float(coords[-1][1]))]
    pts: list[tuple[float, float]] = []
    for sub in getattr(geom, "geoms", []):
        pts.extend(_extract_cut_points(sub))
    return pts


def _interp_point(
    a: tuple[float, float], b: tuple[float, float], dist_from_a: float
) -> tuple[float, float]:
    length = math.dist(a, b)
    if length < 1e-9:
        return a
    t = max(0.0, min(1.0, dist_from_a / length))
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def finalize_route(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    zones: list[dict[str, Any]] | None = None,
    default_min_width_mm: float = 0.1016,
    inner_width_mm: float = 0.090,
    pad_escape_mm: float = 0.35,
    min_clearance_mm: float = 0.10,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Split segments across fine-pitch zones and widen external copper safely.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary (``tracks``, ``vias``, ``arcs``, ``regions``). Not mutated.
    zones:
        Optional list of fine-pitch / BGA zone boxes, each with keys
        ``x0``, ``y0``, ``x1``, ``y1``, optional ``layers`` (all layers if omitted),
        optional ``exclude_nets``, and optional ``min_width_mm``.
    default_min_width_mm:
        Minimum trace width outside fine-pitch zones (default 0.1016 mm / 4 mil).
    inner_width_mm:
        Minimum trace width inside fine-pitch zones (default 0.090 mm).
    pad_escape_mm:
        Length of fine-pitch pad-escape neck preserved when widening right at a
        narrow or tightly spaced pad would violate clearance.
    min_clearance_mm:
        Minimum copper clearance to opposite-net objects required to widen.

    Returns
    -------
    tuple[dict, dict]
        ``(new_route, stats)``.
    """
    new_route = copy.deepcopy(route)
    all_layers = board_layers(board)
    pads = extract_pads(board)

    used_ids: set[str] = set()
    for key in ("tracks", "arcs", "vias", "regions"):
        for item in new_route.get(key, []) or []:
            if "id" in item:
                used_ids.add(str(item["id"]))

    # Normalize zone definitions.
    norm_zones: list[dict[str, Any]] = []
    for z in zones or []:
        x0, x1 = sorted((float(z["x0"]), float(z["x1"])))
        y0, y1 = sorted((float(z["y0"]), float(z["y1"])))
        z_layers = {str(layer) for layer in z["layers"]} if z.get("layers") else set(all_layers)
        z_excl = {str(n) for n in (z.get("exclude_nets") or [])}
        z_min_w = float(z.get("min_width_mm", inner_width_mm))
        norm_zones.append(
            {
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "box": box(x0, y0, x1, y1),
                "layers": z_layers,
                "exclude_nets": z_excl,
                "min_width_mm": z_min_w,
            }
        )

    def active_zone_geom(net: str, layer: str, w_in: float) -> tuple[Any, float]:
        polys: list[Any] = []
        min_ws: list[float] = []
        for z in norm_zones:
            if layer not in z["layers"] or net in z["exclude_nets"]:
                continue
            dx = z["x1"] - z["x0"]
            dy = z["y1"] - z["y0"]
            inset = min(w_in / 2.0 + 0.01, dx * 0.25, dy * 0.25)
            inner = z["box"].buffer(-inset) if inset > 1e-6 else z["box"]
            if inner.is_empty:
                inner = z["box"]
            polys.append(inner)
            min_ws.append(z["min_width_mm"])
        if not polys:
            return Polygon(), inner_width_mm
        return unary_union(polys), min(min_ws)

    # Static copper obstacles (pads, board copper, route vias, route regions).
    static_objs = extract_copper_objects(
        board,
        new_route,
        pads=pads,
        include_route_tracks=False,
        include_route_arcs=False,
    )
    static_tree = STRtree([o[2] for o in static_objs]) if static_objs else None

    # Mutable live geometries for tracks and arcs so peer widenings stay mutually clear.
    raw_tracks = list(new_route.get("tracks", []) or [])
    raw_arcs = list(new_route.get("arcs", []) or [])
    live_tracks: dict[int, tuple[str, str, Any]] = {}
    for idx, t in enumerate(raw_tracks):
        live_tracks[idx] = (str(t.get("net") or ""), str(t["layer"]), track_geom(t))
    live_arcs: dict[int, tuple[str, str, Any]] = {}
    for idx, a in enumerate(raw_arcs):
        live_arcs[idx] = (str(a.get("net") or ""), str(a["layer"]), arc_geom(a))

    def is_clear(
        net: str,
        layer: str,
        cand_g: Any,
        *,
        skip_track_idx: int | None = None,
        skip_arc_idx: int | None = None,
    ) -> bool:
        if static_tree is not None:
            for j in static_tree.query(cand_g.buffer(min_clearance_mm + 0.05)):
                ls, onet, og, _, _, _ = static_objs[int(j)]
                if layer not in ls:
                    continue
                if onet and onet == net:
                    continue
                if cand_g.distance(og) < min_clearance_mm - 1e-4:
                    return False

        for idx, (onet, olay, og) in live_tracks.items():
            if idx == skip_track_idx or olay != layer:
                continue
            if onet and onet == net:
                continue
            if cand_g.distance(og) < min_clearance_mm - 1e-4:
                return False

        for idx, (onet, olay, og) in live_arcs.items():
            if idx == skip_arc_idx or olay != layer:
                continue
            if onet and onet == net:
                continue
            if cand_g.distance(og) < min_clearance_mm - 1e-4:
                return False

        return True

    def pad_at_endpoint(net: str, layer: str, pt: tuple[float, float]) -> dict[str, Any] | None:
        if not net:
            return None
        p_geom = Point(pt)
        for p in pads:
            if p["net"] == net and layer in p["layers"] and p["g"].buffer(1e-3).contains(p_geom):
                return p
        return None

    out_tracks: list[dict[str, Any]] = []
    n_split = 0
    n_widened = 0
    n_pad_escape = 0
    clearance_blocked: list[dict[str, Any]] = []

    for idx, t in enumerate(raw_tracks):
        tid = str(t.get("id") or alloc_id(new_route, "t", used_ids))
        t_net = str(t.get("net") or "")
        t_lay = str(t["layer"])
        w_in = float(t["w"])
        raw_pts = t.get("pts", [])
        if len(raw_pts) < 2 or w_in >= default_min_width_mm - 1e-9:
            out_tracks.append(dict(t))
            continue

        pts = [(float(p[0]), float(p[1])) for p in raw_pts]
        z_union, z_min_w = active_zone_geom(t_net, t_lay, w_in)

        # Step 1: Split elementary polyline segments at zone boundaries.
        sub_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for a, b in zip(pts, pts[1:]):
            if math.dist(a, b) < 1e-6:
                continue
            if not z_union.is_empty:
                ln = LineString([a, b])
                cut = ln.intersection(z_union.boundary)
                cpts = _extract_cut_points(cut)
                if cpts:
                    ordered = sorted(
                        [(ln.project(Point(xy)), xy) for xy in cpts],
                        key=lambda item: item[0],
                    )
                    chain = [a]
                    for _, xy in ordered:
                        if math.dist(chain[-1], xy) > 1e-5 and math.dist(xy, b) > 1e-5:
                            chain.append(xy)
                    chain.append(b)
                    for p0, p1 in zip(chain, chain[1:]):
                        if math.dist(p0, p1) > 1e-6:
                            sub_segs.append((p0, p1))
                    continue
            sub_segs.append((a, b))

        # Step 2: Resolve width for each sub-segment (including pad-escape splitting).
        weighted_segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
        for a, b in sub_segs:
            ln = LineString([a, b])
            in_zone = (not z_union.is_empty) and z_union.buffer(1e-5).contains(ln)
            if in_zone:
                target_w = max(w_in, z_min_w)
                if target_w > w_in + 1e-9:
                    if is_clear(t_net, t_lay, ln.buffer(target_w / 2.0, quad_segs=10), skip_track_idx=idx):
                        weighted_segs.append((a, b, round(target_w, 5)))
                        n_widened += 1
                    else:
                        weighted_segs.append((a, b, w_in))
                        clearance_blocked.append(
                            {"id": tid, "net": t_net, "layer": t_lay, "target_w": target_w}
                        )
                else:
                    weighted_segs.append((a, b, w_in))
                continue

            # Outside fine-pitch zones: attempt widening to default_min_width_mm.
            pad_a = pad_at_endpoint(t_net, t_lay, a)
            pad_b = pad_at_endpoint(t_net, t_lay, b)
            narrow_a = pad_a is not None and min(pad_a["w"], pad_a["h"]) < default_min_width_mm - 1e-4
            narrow_b = pad_b is not None and min(pad_b["w"], pad_b["h"]) < default_min_width_mm - 1e-4

            cand_full = ln.buffer(default_min_width_mm / 2.0, quad_segs=10)
            full_clear = is_clear(t_net, t_lay, cand_full, skip_track_idx=idx)

            if full_clear and not narrow_a and not narrow_b:
                weighted_segs.append((a, b, round(default_min_width_mm, 5)))
                n_widened += 1
                continue

            # Try pad-escape split when widening is blocked near a pad or pad is narrow.
            length = math.dist(a, b)
            p_esc_a = _interp_point(a, b, min(pad_escape_mm, length)) if pad_escape_mm > 1e-6 else a
            p_esc_b = _interp_point(a, b, max(0.0, length - pad_escape_mm)) if pad_escape_mm > 1e-6 else b
            clear_near_a = (
                True
                if pad_a is None or math.dist(a, p_esc_a) < 1e-6
                else is_clear(
                    t_net,
                    t_lay,
                    LineString([a, p_esc_a]).buffer(default_min_width_mm / 2.0, quad_segs=10),
                    skip_track_idx=idx,
                )
            )
            clear_near_b = (
                True
                if pad_b is None or math.dist(p_esc_b, b) < 1e-6
                else is_clear(
                    t_net,
                    t_lay,
                    LineString([p_esc_b, b]).buffer(default_min_width_mm / 2.0, quad_segs=10),
                    skip_track_idx=idx,
                )
            )
            need_escape_a = (pad_a is not None) and (narrow_a or not clear_near_a)
            need_escape_b = (pad_b is not None) and (narrow_b or not clear_near_b)
            if pad_escape_mm > 1e-6 and (need_escape_a or need_escape_b):
                s0 = pad_escape_mm if need_escape_a else 0.0
                s1 = (length - pad_escape_mm) if need_escape_b else length
                if s1 - s0 > 0.02:
                    p_mid0 = _interp_point(a, b, s0) if s0 > 1e-6 else a
                    p_mid1 = _interp_point(a, b, s1) if s1 < length - 1e-6 else b
                    mid_ln = LineString([p_mid0, p_mid1])
                    if is_clear(
                        t_net,
                        t_lay,
                        mid_ln.buffer(default_min_width_mm / 2.0, quad_segs=10),
                        skip_track_idx=idx,
                    ):
                        if s0 > 1e-6:
                            weighted_segs.append((a, p_mid0, w_in))
                            n_pad_escape += 1
                        weighted_segs.append((p_mid0, p_mid1, round(default_min_width_mm, 5)))
                        n_widened += 1
                        if s1 < length - 1e-6:
                            weighted_segs.append((p_mid1, b, w_in))
                            n_pad_escape += 1
                        continue

            if full_clear:
                weighted_segs.append((a, b, round(default_min_width_mm, 5)))
                n_widened += 1
            else:
                weighted_segs.append((a, b, w_in))
                clearance_blocked.append(
                    {"id": tid, "net": t_net, "layer": t_lay, "target_w": default_min_width_mm}
                )

        # Step 3: Merge consecutive segments sharing the same width.
        runs: list[tuple[float, list[tuple[float, float]]]] = []
        for a, b, w_seg in weighted_segs:
            if runs and abs(runs[-1][0] - w_seg) < 1e-6:
                runs[-1][1].append(b)
            else:
                runs.append((w_seg, [a, b]))

        if len(runs) == 1:
            t_out = dict(t)
            t_out["id"] = tid
            t_out["w"] = runs[0][0]
            t_out["pts"] = [[round(x, 5), round(y, 5)] for x, y in runs[0][1]]
            t_out.pop("segs", None)
            out_tracks.append(t_out)
            live_tracks[idx] = (t_net, t_lay, track_geom(t_out))
        else:
            n_split += 1
            geoms_piece = []
            for k, (w_run, pts_run) in enumerate(runs):
                cand_id = f"{tid}_r{k}"
                if cand_id in used_ids:
                    cand_id = alloc_id(new_route, "t", used_ids)
                else:
                    used_ids.add(cand_id)
                t_piece = dict(t)
                t_piece["id"] = cand_id
                t_piece["w"] = w_run
                t_piece["pts"] = [[round(x, 5), round(y, 5)] for x, y in pts_run]
                t_piece.pop("segs", None)
                out_tracks.append(t_piece)
                geoms_piece.append(track_geom(t_piece))
            live_tracks[idx] = (t_net, t_lay, unary_union(geoms_piece))

    # Step 4: Widen eligible native arcs outside fine-pitch zones.
    out_arcs: list[dict[str, Any]] = []
    n_arcs_widened = 0
    for idx, a in enumerate(raw_arcs):
        a_out = dict(a)
        w_in = float(a_out["w"])
        if w_in < default_min_width_mm - 1e-9:
            a_net = str(a_out.get("net") or "")
            a_lay = str(a_out["layer"])
            z_union, z_min_w = active_zone_geom(a_net, a_lay, w_in)
            pts_arc = arc_to_points(
                float(a_out["cx"]),
                float(a_out["cy"]),
                float(a_out["r"]),
                float(a_out["sa"]),
                float(a_out["ea"]),
            )
            in_zone = (not z_union.is_empty) and all(
                z_union.buffer(1e-5).contains(Point(p)) for p in pts_arc
            )
            target_w = max(w_in, z_min_w) if in_zone else default_min_width_mm
            if target_w > w_in + 1e-9:
                cand_g = LineString(pts_arc).buffer(target_w / 2.0, quad_segs=12)
                if is_clear(a_net, a_lay, cand_g, skip_arc_idx=idx):
                    a_out["w"] = round(target_w, 5)
                    live_arcs[idx] = (a_net, a_lay, cand_g)
                    n_arcs_widened += 1
                else:
                    clearance_blocked.append(
                        {
                            "id": str(a_out.get("id", f"a_{idx}")),
                            "net": a_net,
                            "layer": a_lay,
                            "target_w": target_w,
                        }
                    )
        out_arcs.append(a_out)

    new_route["tracks"] = out_tracks
    if "arcs" in new_route or out_arcs:
        new_route["arcs"] = out_arcs

    stats = {
        "tracks_in": len(raw_tracks),
        "tracks_out": len(out_tracks),
        "tracks_split": n_split,
        "segments_widened": n_widened,
        "arcs_widened": n_arcs_widened,
        "pad_escape_kept": n_pad_escape,
        "clearance_blocked": clearance_blocked,
    }
    return new_route, stats
