"""Shared Shapely geometry and board/route extraction helpers for pcbtwin.craft."""

from __future__ import annotations

import math
from typing import Any

from shapely.affinity import rotate
from shapely.geometry import LineString, MultiPoint, Point, Polygon, box
from shapely.geometry.base import BaseGeometry


def board_layers(board: dict[str, Any]) -> list[str]:
    """Return ordered copper layer names from board metadata."""
    layers = board.get("layers")
    if layers:
        return [str(layer) for layer in layers]
    return ["TOP", "BOT"]


def via_layers_span(
    all_layers: list[str],
    l1: str | None = None,
    l2: str | None = None,
) -> set[str]:
    """Resolve the set of copper layers spanned by a via."""
    if l1 and l2 and l1 in all_layers and l2 in all_layers:
        i1 = all_layers.index(l1)
        i2 = all_layers.index(l2)
        lo, hi = min(i1, i2), max(i1, i2)
        return set(all_layers[lo : hi + 1])
    return set(all_layers)


def _transform_pad_poly(
    poly_pts: list[Any],
    comp: dict[str, Any],
    ov: dict[str, Any],
) -> list[tuple[float, float]]:
    """Transform a board-mm pad polygon ring from baseline component pose to override pose."""
    mir_b = bool(comp.get("mirror", False))
    rot_b = float(comp.get("rot", 0.0)) % 360.0
    vrot_b = float(comp.get("vrot", (-rot_b if mir_b else rot_b) % 360.0))
    cx_b, cy_b = float(comp.get("x", 0.0)), float(comp.get("y", 0.0))
    vr_b = math.radians(vrot_b)
    cv_b, sv_b = math.cos(vr_b), math.sin(vr_b)
    sx_b = -1.0 if mir_b else 1.0

    cx = float(ov.get("x", cx_b))
    cy = float(ov.get("y", cy_b))
    mir = bool(ov.get("mirror", mir_b))
    rot = float(ov.get("rot", rot_b)) % 360.0
    vrot = float(ov.get("vrot", (-rot if mir else rot) % 360.0))
    vr = math.radians(vrot)
    cv, sv = math.cos(vr), math.sin(vr)
    sx = -1.0 if mir else 1.0

    out: list[tuple[float, float]] = []
    for pt in poly_pts:
        dx = float(pt[0]) - cx_b
        dy = float(pt[1]) - cy_b
        lx = sx_b * (dx * cv_b + dy * sv_b)
        ly = -dx * sv_b + dy * cv_b
        ax = cx + sx * lx * cv - ly * sv
        ay = cy + sx * lx * sv + ly * cv
        out.append((round(ax, 5), round(ay, 5)))
    return out


def pad_polygon(
    x: float,
    y: float,
    shape: str,
    w: float,
    h: float,
    arot: float = 0.0,
    *,
    poly: list[Any] | None = None,
) -> Polygon:
    """Build a Shapely polygon for a circular, oval, rectangular, or custom polygon pad."""
    if poly and len(poly) >= 3:
        g = Polygon([(float(pt[0]), float(pt[1])) for pt in poly]).buffer(0)
        if not g.is_empty and g.area > 1e-9:
            return g
    w = max(float(w), 1e-4)
    h = max(float(h), 1e-4)
    shp = (shape or "rect").lower()
    if shp == "circle":
        return Point(x, y).buffer(w / 2.0, quad_segs=24)
    if shp == "oval":
        r = min(w, h) / 2.0
        if abs(w - h) < 1e-6:
            return Point(x, y).buffer(r, quad_segs=24)
        core = box(
            x - w / 2.0 + r,
            y - h / 2.0 + r,
            x + w / 2.0 - r,
            y + h / 2.0 - r,
        )
        g = core.buffer(r, quad_segs=12)
        return rotate(g, arot, origin=(x, y)) if abs(arot % 360.0) > 1e-6 else g
    g = box(x - w / 2.0, y - h / 2.0, x + w / 2.0, y + h / 2.0)
    return rotate(g, arot, origin=(x, y)) if abs(arot % 360.0) > 1e-6 else g


def extract_pads(
    board: dict[str, Any],
    placements: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract all board pads (including unconnected pads) with Shapely polygons.

    Applies optional component placement overrides using the same transform
    convention as ``pcbtwin.core.route_check.effective_pads``.
    """
    all_layers = board_layers(board)
    pl = placements or {}
    out: list[dict[str, Any]] = []

    for ref, comp in board.get("comps", {}).items():
        ov = pl.get(ref)
        comp_side = str(comp.get("side", "TOP"))
        if ov is None:
            for p in comp.get("pads", []):
                ax = float(p["ax"])
                ay = float(p["ay"])
                arot = float(p.get("arot", 0.0)) % 360.0
                hole = float(p.get("hole", 0.0) or 0.0)
                th = bool(p.get("th", hole > 1e-6))
                raw_layers = p.get("layers")
                if raw_layers:
                    ls = {str(layer) for layer in raw_layers}
                else:
                    ls = set(all_layers) if th else {comp_side}
                w = float(p["w"])
                h = float(p["h"])
                shp = str(p.get("shape", "rect"))
                raw_poly = p.get("poly")
                eff_poly = (
                    [(float(pt[0]), float(pt[1])) for pt in raw_poly]
                    if isinstance(raw_poly, (list, tuple)) and len(raw_poly) >= 3
                    else None
                )
                rec: dict[str, Any] = {
                    "ref": str(ref),
                    "pin": str(p["pin"]),
                    "net": str(p.get("net") or ""),
                    "layers": ls,
                    "c": (ax, ay),
                    "g": pad_polygon(ax, ay, shp, w, h, arot, poly=eff_poly),
                    "hole": hole if th else 0.0,
                    "th": th,
                    "shape": shp,
                    "w": w,
                    "h": h,
                    "arot": arot,
                }
                if eff_poly is not None:
                    rec["poly"] = eff_poly
                out.append(rec)
            continue

        cx = float(ov.get("x", comp.get("x", 0.0)))
        cy = float(ov.get("y", comp.get("y", 0.0)))
        mir = bool(ov.get("mirror", comp.get("mirror", False)))
        rot = float(ov.get("rot", comp.get("rot", 0.0))) % 360.0
        vrot = float(ov.get("vrot", (-rot if mir else rot) % 360.0))
        vr = math.radians(vrot)
        cv, sv = math.cos(vr), math.sin(vr)
        sx = -1.0 if mir else 1.0

        for p in comp.get("pads", []):
            lx = float(p.get("lx", 0.0))
            ly = float(p.get("ly", 0.0))
            ax = round(cx + sx * lx * cv - ly * sv, 5)
            ay = round(cy + sx * lx * sv + ly * cv, 5)
            lrot = float(p.get("lrot", 0.0))
            arot = ((rot - lrot) if mir else (rot + lrot)) % 360.0
            hole = float(p.get("hole", 0.0) or 0.0)
            th = bool(p.get("th", hole > 1e-6))
            ls = set(all_layers) if th else {"BOT" if mir else "TOP"}
            w = float(p["w"])
            h = float(p["h"])
            shp = str(p.get("shape", "rect"))
            raw_poly = p.get("poly")
            eff_poly = (
                _transform_pad_poly(list(raw_poly), comp, ov)
                if isinstance(raw_poly, (list, tuple)) and len(raw_poly) >= 3
                else None
            )
            rec = {
                "ref": str(ref),
                "pin": str(p["pin"]),
                "net": str(p.get("net") or ""),
                "layers": ls,
                "c": (ax, ay),
                "g": pad_polygon(ax, ay, shp, w, h, arot, poly=eff_poly),
                "hole": hole if th else 0.0,
                "th": th,
                "shape": shp,
                "w": w,
                "h": h,
                "arot": arot,
            }
            if eff_poly is not None:
                rec["poly"] = eff_poly
            out.append(rec)
    return out


def arc_to_points(
    cx: float,
    cy: float,
    r: float,
    sa_deg: float,
    ea_deg: float,
    step_deg: float = 6.0,
) -> list[tuple[float, float]]:
    """Discretize a CCW circular arc (degrees) into polyline points."""
    span = (ea_deg - sa_deg) % 360.0
    if span <= 1e-6:
        span = 360.0
    n = max(2, int(math.ceil(span / max(step_deg, 1.0))))
    return [
        (
            cx + r * math.cos(math.radians(sa_deg + span * k / n)),
            cy + r * math.sin(math.radians(sa_deg + span * k / n)),
        )
        for k in range(n + 1)
    ]


def track_geom(track: dict[str, Any], quad_segs: int = 12) -> BaseGeometry:
    """Build buffered Shapely copper geometry for a route track dict."""
    pts = track.get("pts", [])
    w = float(track.get("w", 0.10))
    if not pts:
        return Polygon()
    if len(pts) == 1:
        return Point(pts[0][0], pts[0][1]).buffer(w / 2.0, quad_segs=quad_segs)
    return LineString([(float(p[0]), float(p[1])) for p in pts]).buffer(
        w / 2.0, quad_segs=quad_segs
    )


def arc_geom(arc: dict[str, Any], quad_segs: int = 12) -> BaseGeometry:
    """Build buffered Shapely copper geometry for a route arc dict."""
    pts = arc_to_points(
        float(arc["cx"]),
        float(arc["cy"]),
        float(arc["r"]),
        float(arc["sa"]),
        float(arc["ea"]),
    )
    w = float(arc.get("w", 0.10))
    return LineString(pts).buffer(w / 2.0, quad_segs=quad_segs)


def via_geom(via: dict[str, Any], quad_segs: int = 16) -> BaseGeometry:
    """Build Shapely copper disk geometry for a route via dict."""
    d = float(via.get("d", 0.30))
    return Point(float(via["x"]), float(via["y"])).buffer(d / 2.0, quad_segs=quad_segs)


def region_geom(region: dict[str, Any]) -> BaseGeometry:
    """Build Shapely polygon geometry for a route region dict, preserving holes."""
    from pcbtwin.checks._geom import region_polygon

    return region_polygon(region)


def board_outline(
    board: dict[str, Any],
    fallback_geoms: list[BaseGeometry] | None = None,
    margin: float = 1.0,
) -> BaseGeometry:
    """Build the board outline polygon (minus cutouts) in mm."""
    raw = board.get("outline")
    if raw and len(raw) >= 3:
        poly: BaseGeometry = Polygon([(float(p[0]), float(p[1])) for p in raw]).buffer(0)
    elif fallback_geoms:
        xs: list[float] = []
        ys: list[float] = []
        for g in fallback_geoms:
            if not g.is_empty:
                x0, y0, x1, y1 = g.bounds
                xs.extend([x0, x1])
                ys.extend([y0, y1])
        if xs and ys:
            poly = box(min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin)
        else:
            poly = Polygon()
    else:
        poly = Polygon()

    for cut in board.get("cutouts", []) or []:
        if len(cut) >= 3:
            cpoly = Polygon([(float(p[0]), float(p[1])) for p in cut]).buffer(0)
            if not cpoly.is_empty:
                poly = poly.difference(cpoly).buffer(0)
    return poly


def _normalize_route_holes(raw_holes: Any) -> list[list[list[float]]]:
    """Normalize polygon hole rings to lists of ``[x, y]`` float pairs."""
    if not raw_holes or not isinstance(raw_holes, (list, tuple)):
        return []
    out: list[list[list[float]]] = []
    for raw_ring in raw_holes:
        if not isinstance(raw_ring, (list, tuple)) or len(raw_ring) < 3:
            continue
        ring: list[list[float]] = []
        valid = True
        for p in raw_ring:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                valid = False
                break
            ring.append([float(p[0]), float(p[1])])
        if valid and len(ring) >= 3:
            out.append(ring)
    return out


def normalize_via_drill(via: dict[str, Any], default: float = 0.15) -> float:
    """Resolve via finished drill diameter across ``h`` / ``hole`` / ``drill`` aliases."""
    return float(via.get("h", via.get("hole", via.get("drill", default))))


def _norm_track_item(item: Any, idx: int) -> dict[str, Any] | None:
    if isinstance(item, dict):
        out = dict(item)
        out.setdefault("id", f"t_{idx}")
        out["layer"] = str(out["layer"])
        out["net"] = str(out.get("net") or "")
        out["w"] = float(out.get("w", 0.10))
        if "pts" in out and out["pts"] is not None:
            out["pts"] = [[float(p[0]), float(p[1])] for p in out["pts"]]
        return out
    if isinstance(item, (list, tuple)) and len(item) >= 7:
        return {
            "id": f"t_{idx}",
            "layer": str(item[0]),
            "net": str(item[1] or ""),
            "pts": [[float(item[2]), float(item[3])], [float(item[4]), float(item[5])]],
            "w": float(item[6]),
        }
    return None


def _norm_arc_item(item: Any, idx: int) -> dict[str, Any] | None:
    if isinstance(item, dict):
        out = dict(item)
        out.setdefault("id", f"a_{idx}")
        out["layer"] = str(out["layer"])
        out["net"] = str(out.get("net") or "")
        out["cx"] = float(out["cx"])
        out["cy"] = float(out["cy"])
        out["r"] = float(out["r"])
        out["sa"] = float(out["sa"])
        out["ea"] = float(out["ea"])
        out["w"] = float(out.get("w", 0.10))
        return out
    if isinstance(item, (list, tuple)) and len(item) >= 8:
        return {
            "id": f"a_{idx}",
            "layer": str(item[0]),
            "net": str(item[1] or ""),
            "cx": float(item[2]),
            "cy": float(item[3]),
            "r": float(item[4]),
            "sa": float(item[5]),
            "ea": float(item[6]),
            "w": float(item[7]),
        }
    return None


def _norm_via_item(item: Any, idx: int) -> dict[str, Any] | None:
    if isinstance(item, dict):
        out = dict(item)
        out.setdefault("id", f"v_{idx}")
        out["net"] = str(out.get("net") or "")
        out["x"] = float(out["x"])
        out["y"] = float(out["y"])
        if "d" not in out:
            out["d"] = float(out.get("dia", out.get("size", 0.30)))
        else:
            out["d"] = float(out["d"])
        out["h"] = normalize_via_drill(out, 0.15)
        return out
    if isinstance(item, (list, tuple)) and len(item) >= 5:
        out = {
            "id": f"v_{idx}",
            "x": float(item[0]),
            "y": float(item[1]),
            "d": float(item[2]),
            "h": float(item[3]),
            "net": str(item[4] or ""),
        }
        if len(item) > 5 and item[5]:
            out["l1"] = str(item[5])
        if len(item) > 6 and item[6]:
            out["l2"] = str(item[6])
        return out
    return None


def _norm_region_item(item: Any, idx: int) -> dict[str, Any] | None:
    if isinstance(item, dict):
        out = dict(item)
        out.setdefault("id", f"r_{idx}")
        out["layer"] = str(out["layer"])
        out["net"] = str(out.get("net") or "")
        out["pts"] = [[float(p[0]), float(p[1])] for p in (out.get("pts") or [])]
        if out.get("holes"):
            out["holes"] = _normalize_route_holes(out.get("holes"))
        else:
            out.setdefault("holes", [])
        return out
    if isinstance(item, (list, tuple)) and len(item) >= 3:
        raw_holes = item[3] if len(item) > 3 else []
        return {
            "id": f"r_{idx}",
            "layer": str(item[0]),
            "net": str(item[1] or ""),
            "pts": [[float(p[0]), float(p[1])] for p in (item[2] or [])],
            "holes": _normalize_route_holes(raw_holes),
        }
    return None


def normalize_route_primitives(route: dict[str, Any] | None) -> dict[str, Any]:
    """Deep-copy ``route`` and normalize canonical list- or dict-schema primitives.

    Ensures ``tracks``, ``arcs``, ``vias``, and ``regions`` are lists of dicts with
    deterministic string ``id`` values and normalized via drill diameter ``h``
    (honoring ``h`` / ``hole`` / ``drill`` aliases). Existing dict IDs are preserved
    and never collide with synthesized IDs.
    """
    import copy

    out: dict[str, Any] = copy.deepcopy(route) if isinstance(route, dict) else {}
    used_ids: set[str] = set()
    for key in ("tracks", "arcs", "vias", "regions"):
        for item in out.get(key, []) or []:
            if isinstance(item, dict) and item.get("id") is not None:
                used_ids.add(str(item["id"]))

    def _dedup_id(rec: dict[str, Any], prefix: str, idx: int) -> None:
        ident = str(rec.get("id") or "")
        if not ident:
            cand = f"{prefix}_{idx}"
            while cand in used_ids:
                idx += 1
                cand = f"{prefix}_{idx}"
            rec["id"] = cand
            used_ids.add(cand)
        else:
            used_ids.add(ident)

    norm_specs = (
        ("tracks", _norm_track_item, "t"),
        ("arcs", _norm_arc_item, "a"),
        ("vias", _norm_via_item, "v"),
        ("regions", _norm_region_item, "r"),
    )
    for key, fn, prefix in norm_specs:
        if key not in out or out[key] is None:
            continue
        raw_items = out.get(key, []) or []
        norm_list: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items):
            was_missing_id = not (isinstance(item, dict) and item.get("id"))
            rec = fn(item, idx)
            if rec is None:
                continue
            if was_missing_id:
                cand = f"{prefix}_{idx}"
                n = idx
                while cand in used_ids:
                    n += 1
                    cand = f"{prefix}_{n}"
                rec["id"] = cand
                used_ids.add(cand)
            else:
                _dedup_id(rec, prefix, idx)
            norm_list.append(rec)
        out[key] = norm_list
    return out


def extract_copper_objects(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    *,
    placements: dict[str, dict[str, Any]] | None = None,
    pads: list[dict[str, Any]] | None = None,
    include_route_tracks: bool = True,
    include_route_arcs: bool = True,
    include_route_vias: bool = True,
    include_route_regions: bool = True,
    skip_track_ids: set[str] | None = None,
    skip_arc_ids: set[str] | None = None,
    skip_region_ids: set[str] | None = None,
) -> list[tuple[set[str], str, BaseGeometry, str, str, float]]:
    """Collect all copper primitives as ``(layers, net, geom, kind, ident, hole)``."""
    all_layers = board_layers(board)
    route = route or {}
    skip_nets = set(route.get("replace_nets", []) or [])
    skip_t = skip_track_ids or set()
    skip_a = skip_arc_ids or set()
    skip_r = skip_region_ids or set()

    pad_list = pads if pads is not None else extract_pads(board, placements)
    objs: list[tuple[set[str], str, BaseGeometry, str, str, float]] = []

    for p in pad_list:
        objs.append(
            (
                set(p["layers"]),
                p["net"],
                p["g"],
                "pad",
                f"{p['ref']}.{p['pin']}",
                float(p["hole"]),
            )
        )

    for idx, cr in enumerate(board.get("compregions", []) or []):
        pts = cr.get("pts", [])
        if len(pts) >= 3:
            g = Polygon([(float(x), float(y)) for x, y in pts]).buffer(0)
            if not g.is_empty:
                objs.append(
                    (
                        {str(cr["layer"])},
                        str(cr.get("net") or ""),
                        g,
                        "creg",
                        f"{cr.get('ref', 'comp')}_{idx}",
                        0.0,
                    )
                )

    for idx, reg in enumerate(board.get("regions", []) or []):
        if isinstance(reg, dict):
            lay = str(reg["layer"])
            net = str(reg.get("net") or "")
            pts = reg.get("pts", [])
            holes = reg.get("holes", [])
        else:
            lay, net, pts = str(reg[0]), str(reg[1] or ""), reg[2]
            holes = reg[3] if len(reg) > 3 else []
        if net and net in skip_nets:
            continue
        if len(pts) >= 3:
            g = region_geom({"pts": pts, "holes": holes})
            if not g.is_empty:
                objs.append(({lay}, net, g, "poly", f"board_region_{idx}", 0.0))

    for idx, tr in enumerate(board.get("tracks", []) or []):
        if isinstance(tr, dict):
            net = str(tr.get("net") or "")
            if net and net in skip_nets:
                continue
            g = track_geom(tr)
            if not g.is_empty:
                objs.append(
                    ({str(tr["layer"])}, net, g, "track", str(tr.get("id", f"board_track_{idx}")), 0.0)
                )
        else:
            lay, net, x1, y1, x2, y2, w = tr[:7]
            net = str(net or "")
            if net and net in skip_nets:
                continue
            g = LineString([(float(x1), float(y1)), (float(x2), float(y2))]).buffer(
                float(w) / 2.0, quad_segs=10
            )
            objs.append(({str(lay)}, net, g, "track", f"board_track_{idx}", 0.0))

    for idx, arc in enumerate(board.get("arcs", []) or []):
        if isinstance(arc, dict):
            net = str(arc.get("net") or "")
            if net and net in skip_nets:
                continue
            g = arc_geom(arc)
            if not g.is_empty:
                objs.append(
                    ({str(arc["layer"])}, net, g, "arc", str(arc.get("id", f"board_arc_{idx}")), 0.0)
                )
        else:
            lay, net, cx, cy, r, sa, ea, w = arc[:8]
            net = str(net or "")
            if net and net in skip_nets:
                continue
            pts = arc_to_points(float(cx), float(cy), float(r), float(sa), float(ea))
            g = LineString(pts).buffer(float(w) / 2.0, quad_segs=10)
            objs.append(({str(lay)}, net, g, "arc", f"board_arc_{idx}", 0.0))

    for idx, v in enumerate(board.get("vias", []) or []):
        if isinstance(v, dict):
            net = str(v.get("net") or "")
            if net and net in skip_nets:
                continue
            raw_layers = v.get("layers")
            if raw_layers:
                ls = {str(layer) for layer in raw_layers}
            else:
                ls = via_layers_span(all_layers, v.get("l1"), v.get("l2"))
            g = via_geom(v)
            objs.append(
                (
                    ls,
                    net,
                    g,
                    "via",
                    str(v.get("id", f"board_via_{idx}")),
                    normalize_via_drill(v, 0.15),
                )
            )
        else:
            vx, vy, vd, vh, net = float(v[0]), float(v[1]), float(v[2]), float(v[3]), str(v[4] or "")
            if net and net in skip_nets:
                continue
            l1 = str(v[5]) if len(v) > 5 else None
            l2 = str(v[6]) if len(v) > 6 else None
            ls = via_layers_span(all_layers, l1, l2)
            g = Point(vx, vy).buffer(vd / 2.0, quad_segs=16)
            objs.append((ls, net, g, "via", f"board_via_{idx}", vh))

    if include_route_tracks:
        for idx, raw_t in enumerate(route.get("tracks", []) or []):
            t = _norm_track_item(raw_t, idx)
            if t is None:
                continue
            tid = str(t["id"])
            if tid in skip_t:
                continue
            g = track_geom(t)
            if not g.is_empty:
                objs.append(
                    ({str(t["layer"])}, str(t.get("net") or ""), g, "track", tid, 0.0)
                )

    if include_route_arcs:
        for idx, raw_a in enumerate(route.get("arcs", []) or []):
            a = _norm_arc_item(raw_a, idx)
            if a is None:
                continue
            aid = str(a["id"])
            if aid in skip_a:
                continue
            g = arc_geom(a)
            if not g.is_empty:
                objs.append(
                    ({str(a["layer"])}, str(a.get("net") or ""), g, "arc", aid, 0.0)
                )

    if include_route_vias:
        for idx, raw_v in enumerate(route.get("vias", []) or []):
            v = _norm_via_item(raw_v, idx)
            if v is None:
                continue
            vid = str(v["id"])
            raw_layers = v.get("layers")
            if raw_layers:
                ls = {str(layer) for layer in raw_layers}
            else:
                ls = via_layers_span(all_layers, v.get("l1"), v.get("l2"))
            g = via_geom(v)
            objs.append(
                (
                    ls,
                    str(v.get("net") or ""),
                    g,
                    "via",
                    vid,
                    normalize_via_drill(v, 0.15),
                )
            )

    if include_route_regions:
        for idx, raw_r in enumerate(route.get("regions", []) or []):
            r = _norm_region_item(raw_r, idx)
            if r is None:
                continue
            rid = str(r["id"])
            if rid in skip_r:
                continue
            g = region_geom(r)
            if not g.is_empty:
                objs.append(
                    ({str(r["layer"])}, str(r.get("net") or ""), g, "region", rid, 0.0)
                )

    return objs


def alloc_id(route: dict[str, Any], prefix: str, used_ids: set[str] | None = None) -> str:
    """Allocate a fresh primitive ID using ``route['next_id']``."""
    nxt = int(route.get("next_id", 1) or 1)
    used = used_ids if used_ids is not None else set()
    if used_ids is None:
        for key in ("tracks", "arcs", "vias", "regions"):
            for item in route.get(key, []) or []:
                if isinstance(item, dict) and "id" in item:
                    used.add(str(item["id"]))
    while f"{prefix}{nxt}" in used:
        nxt += 1
    ident = f"{prefix}{nxt}"
    used.add(ident)
    route["next_id"] = nxt + 1
    return ident


def extract_polygons(geom: BaseGeometry, min_area: float = 0.0) -> list[Polygon]:
    """Flatten a Shapely geometry into a list of non-empty Polygon parts."""
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom] if geom.area > min_area else []
    out: list[Polygon] = []
    for sub in getattr(geom, "geoms", []):
        out.extend(extract_polygons(sub, min_area=min_area))
    return out


def convex_hull_points(centers: list[tuple[float, float]]) -> BaseGeometry:
    """Return the Shapely convex hull of a sequence of 2D centers."""
    return MultiPoint([(float(x), float(y)) for x, y in centers]).convex_hull
