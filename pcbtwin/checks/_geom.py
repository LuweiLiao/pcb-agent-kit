"""Shared board/route geometry utilities for pcbtwin verification modules.

All coordinates are in millimeters (mm), board-centered with +Y upward,
matching the ``board.json`` and ``scenario.json`` schemas produced by
``pcbtwin.core.build_board`` and ``pcbtwin.core.route_store``.
"""
from __future__ import annotations

import math
import re
from typing import Any

from shapely.affinity import rotate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

DEFAULT_LAYERS: tuple[str, ...] = ("TOP", "BOT")

POWER_OR_GND_NET_RE = re.compile(
    r"^(?!.*[_-](?:EN|DIS|DET|MON|SEL|RST|CTRL|CTL|SENSE|SNS|FAULT|FLAG|"
    r"PG|OK|STAT|SW|FB|GATE|DRV|SHDN|ON|OFF|INT|NINT|IRQ|RDY|ALERT)(?:$|[_-]))"
    r"(?:"
    r"(?:[A-Z0-9]+[_-])*(?:GND|PGND|AGND|DGND|HGND|HVGND|SGND|CGND|EARTH|CHASSIS|"
    r"VSS|AVSS|DVSS|PVSS)"
    r"(?:\d+V\d*|\d+(?:\.\d+)?V|\d+P\d+|\d+|[_-][A-Z0-9]+)*"
    r"|(?:PE|FG)"
    r"|(?:[A-Z0-9]+[_-])*SHIELD(?:[_-][A-Z0-9]+)*"
    r"|(?!.*[_-]ADC(?:$|[_-]))(?:"
    r"(?:[A-Z0-9]+[_-])*(?:VCC|VDD|VDDA|VBAT|VIN|VOUT|VBUS|VM|VMOT|VPWR|VSYS|VCORE|VCAP|"
    r"AVCC|AVDD|DVDD|PVDD|PVCC|DVCC|VREF|VDDIO|VCCA|VCCD|"
    r"VANA|VDIG|VIO|VAUX|VDRV|VREG|VSUP|DCBUS|PWR|POWER)"
    r"(?:\d+V\d*|\d+(?:\.\d+)?V|\d+P\d+|\d+|[_-][A-Z0-9]+)*"
    r"|(?:[A-Z0-9]+[_-])*(?:[ADPM]?\d+V\d*|[+-]?\d+(?:\.\d+)?V\d*|V\d+P\d+)(?:[_-][A-Z0-9]+)*"
    r"))$",
    re.IGNORECASE,
)


def is_power_or_gnd_net(net: str) -> bool:
    """Return True for power/ground rail names while excluding control/sense suffixes."""
    s = str(net or "").strip()
    if not s:
        return False
    return bool(POWER_OR_GND_NET_RE.match(s))


def unwrap_route(route: dict[str, Any] | None) -> dict[str, Any]:
    """Accept either a ``route`` dict directly or a ``scenario`` wrapper dict."""
    if not route:
        return {}
    if (
        isinstance(route.get("route"), dict)
        and not any(k in route for k in ("tracks", "vias", "arcs", "regions"))
    ):
        return route["route"]
    return route


def apply_drop_ad(
    board: dict[str, Any],
    route: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply selective ``drop_ad`` baseline index removals idempotently.

    Returns ``(filtered_board, route_without_drop_ad)`` so downstream geometry
    auditors (``audit``, ``detour-audit``, ``cutout-check``, ``hv-check``) see
    the exact retained baseline copper without mutating caller dicts or
    double-dropping when a caller already pre-filtered ``board``.
    """
    if not route:
        return board, route
    rt = unwrap_route(route)
    drop = rt.get("drop_ad")
    if not isinstance(drop, dict) or not any(drop.get(k) for k in ("tracks", "arcs", "vias", "regions")):
        return board, route

    new_board = dict(board)
    for key in ("tracks", "arcs", "vias", "regions"):
        raw_idxs = drop.get(key)
        if not raw_idxs or key not in new_board:
            continue
        idx_set = {int(i) for i in raw_idxs}
        if key == "tracks":
            raw_spokes = board.get("thermal_spoke_indices")
            spoke_set = (
                {int(i) for i in raw_spokes}
                if isinstance(raw_spokes, (list, tuple, set))
                else set()
            )
            new_tracks = []
            new_spokes: list[int] = []
            for i, row in enumerate(new_board["tracks"]):
                if i in idx_set:
                    continue
                if i in spoke_set:
                    new_spokes.append(len(new_tracks))
                new_tracks.append(row)
            new_board["tracks"] = new_tracks
            if spoke_set:
                new_board["thermal_spoke_indices"] = new_spokes
        else:
            new_board[key] = [row for i, row in enumerate(new_board[key]) if i not in idx_set]

    new_rt = {k: v for k, v in rt.items() if k != "drop_ad"}
    if route is not rt and isinstance(route.get("route"), dict):
        wrapped = dict(route)
        wrapped["route"] = new_rt
        return new_board, wrapped
    return new_board, new_rt


def board_layers(board: dict[str, Any]) -> list[str]:
    """Return ordered copper layer names from a board dictionary."""
    layers = board.get("layers")
    if layers:
        return [str(layer) for layer in layers]
    return list(DEFAULT_LAYERS)


def resolve_comp_pose(
    comp: dict[str, Any],
    placement: dict[str, Any] | None = None,
) -> tuple[float, float, float, bool, float]:
    """Resolve effective ``(cx, cy, rot, mirror, vrot)`` for a component.

    Follows Altium Designer placement semantics used by ``build_board.py``:
    - ``mirror = True`` for bottom-side components (X-axis mirrored locally).
    - ``vrot = rot`` on top side, ``vrot = (-rot) % 360`` on bottom side.
    - Placement overrides may specify ``mirror``, ``side`` (``"TOP"``/``"BOT"``),
      or ``flip`` (boolean toggling the component's baseline side).
    """
    ov = placement or {}
    cx = float(ov.get("x", comp.get("x", 0.0)))
    cy = float(ov.get("y", comp.get("y", 0.0)))

    orig_mir = bool(
        comp.get("mirror", str(comp.get("side", "TOP")).upper() == "BOT")
    )
    if "mirror" in ov:
        mir = bool(ov["mirror"])
    elif "side" in ov:
        mir = str(ov["side"]).upper() == "BOT"
    elif "flip" in ov:
        mir = orig_mir != bool(ov["flip"])
    else:
        mir = orig_mir

    rot = float(ov.get("rot", comp.get("rot", 0.0))) % 360.0
    if "vrot" in ov:
        vrot = float(ov["vrot"]) % 360.0
    elif any(k in ov for k in ("rot", "mirror", "flip", "side")):
        vrot = (-rot if mir else rot) % 360.0
    else:
        vrot = float(comp.get("vrot", (-rot if mir else rot) % 360.0)) % 360.0

    return cx, cy, rot, mir, vrot


def transform_local_points(
    comp: dict[str, Any],
    local_pts: list[tuple[float, float]],
    *,
    placement: dict[str, Any] | None = None,
) -> list[tuple[float, float]]:
    """Transform component-local ``(lx, ly)`` points to board ``(x, y)`` mm.

    Uses the exact inverse of ``build_board.add_pads``:
    ``abs = pos + R(vrot) @ (sx * lx, ly)`` with ``sx = -1`` when mirrored.
    """
    cx, cy, _rot, mir, vrot = resolve_comp_pose(comp, placement)
    vr = math.radians(vrot)
    cv, sv = math.cos(vr), math.sin(vr)
    sx = -1.0 if mir else 1.0
    out: list[tuple[float, float]] = []
    for pt in local_pts:
        lx = float(pt[0]) * sx
        ly = float(pt[1])
        ax = cx + lx * cv - ly * sv
        ay = cy + lx * sv + ly * cv
        out.append((round(ax, 4), round(ay, 4)))
    return out


def _transform_pad_poly(
    poly_pts: list[Any],
    comp: dict[str, Any],
    placement: dict[str, Any],
) -> list[tuple[float, float]]:
    """Transform a board-mm pad polygon ring from baseline component pose to override pose."""
    cx_b, cy_b, _rot_b, mir_b, vrot_b = resolve_comp_pose(comp, None)
    cx, cy, _rot, mir, vrot = resolve_comp_pose(comp, placement)
    vr_b = math.radians(vrot_b)
    cv_b, sv_b = math.cos(vr_b), math.sin(vr_b)
    sx_b = -1.0 if mir_b else 1.0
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
        out.append((round(ax, 4), round(ay, 4)))
    return out


def pad_polygon(
    ax: float,
    ay: float,
    w: float,
    h: float,
    shape: str = "rect",
    arot: float = 0.0,
    *,
    poly: list[Any] | None = None,
) -> Polygon:
    """Build a Shapely polygon for an SMD, through-hole, or custom polygon pad."""
    if poly and len(poly) >= 3:
        ring = [(float(pt[0]), float(pt[1])) for pt in poly]
        g = Polygon(ring).buffer(0)
        if not g.is_empty and g.area > 1e-9:
            return g
    w = max(float(w), 1e-4)
    h = max(float(h), 1e-4)
    shp = str(shape or "rect").lower()
    if shp == "circle" or (shp == "oval" and abs(w - h) < 1e-5):
        return Point(ax, ay).buffer(max(w, h) / 2.0, quad_segs=16)
    if shp == "oval":
        r = min(w, h) / 2.0
        inner = box(ax - w / 2.0 + r, ay - h / 2.0 + r, ax + w / 2.0 - r, ay + h / 2.0 - r)
        poly_g = inner.buffer(r, quad_segs=12)
    else:
        poly_g = box(ax - w / 2.0, ay - h / 2.0, ax + w / 2.0, ay + h / 2.0)
    if abs(arot % 360.0) > 1e-6:
        poly_g = rotate(poly_g, arot, origin=(ax, ay))
    return poly_g


def _usage_flags(obj: dict[str, Any]) -> dict[str, bool]:
    """Carry explicit purpose metadata through board and scenario normalization."""
    role = str(obj.get("purpose") or obj.get("role") or obj.get("kind") or "").lower()
    flags = {}
    if role in {"testpoint", "test_point", "test", "tp"} or any(
        obj.get(key) is True for key in ("testpoint", "test_point", "is_testpoint", "is_test_point")
    ):
        flags["testpoint"] = True
    if role in {"ep", "thermal", "thermal_via", "exposed_pad"} or any(
        obj.get(key) is True for key in ("thermal", "thermal_via", "is_thermal", "exposed_pad", "is_ep")
    ):
        flags["thermal"] = True
    return flags


def via_span(via: dict[str, Any], layers: list[str]) -> list[str]:
    first, last = via.get("l1", "TOP"), via.get("l2", "BOT")
    if first not in layers or last not in layers:
        return layers
    lo, hi = sorted((layers.index(first), layers.index(last)))
    return layers[lo:hi + 1]


def effective_pad_geoms(
    board: dict[str, Any],
    placements: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return pad records with Shapely polygons, applying placement overrides."""
    pl = placements or {}
    layers_all = set(board_layers(board))
    out: list[dict[str, Any]] = []

    for ref, comp in board.get("comps", {}).items():
        ov = pl.get(ref)
        cx, cy, rot, mir, vrot = resolve_comp_pose(comp, ov)
        side = "BOT" if mir else "TOP"
        vr = math.radians(vrot)
        cv, sv = math.cos(vr), math.sin(vr)
        sx = -1.0 if mir else 1.0

        for idx, pad in enumerate(comp.get("pads", [])):
            is_plated = pad.get("plated") is not False
            th = is_plated and bool(pad.get("th", float(pad.get("hole", 0.0)) > 1e-6))
            hole = float(pad.get("hole", 0.0)) if th else 0.0
            if ov is None and "ax" in pad and "ay" in pad:
                ax = float(pad["ax"])
                ay = float(pad["ay"])
                arot = float(pad.get("arot", 0.0)) % 360.0
                if th:
                    pad_layers = set(layers_all)
                elif pad.get("layers"):
                    pad_layers = {str(layer) for layer in pad["layers"]}
                else:
                    pad_layers = {side}
            else:
                lx = float(pad.get("lx", 0.0))
                ly = float(pad.get("ly", 0.0))
                ax = round(cx + sx * lx * cv - ly * sv, 4)
                ay = round(cy + sx * lx * sv + ly * cv, 4)
                lrot = float(pad.get("lrot", 0.0))
                arot = ((rot - lrot) if mir else (rot + lrot)) % 360.0
                pad_layers = set(layers_all) if th else {side}

            raw_poly = pad.get("poly")
            eff_poly: list[tuple[float, float]] | None = None
            if isinstance(raw_poly, (list, tuple)) and len(raw_poly) >= 3:
                if ov is None:
                    eff_poly = [(float(pt[0]), float(pt[1])) for pt in raw_poly]
                else:
                    eff_poly = _transform_pad_poly(list(raw_poly), comp, ov)

            w = float(pad.get("w", 0.3))
            h = float(pad.get("h", w))
            shape = str(pad.get("shape", "rect"))
            pin = str(pad.get("pin", idx + 1))
            rec: dict[str, Any] = {
                "ref": ref,
                **_usage_flags(pad),
                "pin": pin,
                "id": f"{ref}.{pin}",
                "net": str(pad.get("net") or ""),
                "layers": pad_layers,
                "c": (ax, ay),
                "g": pad_polygon(ax, ay, w, h, shape=shape, arot=arot, poly=eff_poly),
                "w": w,
                "h": h,
                "arot": arot,
                "shape": shape,
                "th": th,
                "plated": is_plated,
                "hole": hole,
                "side": side,
            }
            if th and str(pad.get("hole_shape") or "").lower() == "slot":
                sl = float(pad.get("slot_length", 0.0) or 0.0)
                sw = float(pad.get("slot_width", 0.0) or 0.0)
                if sl > sw > 1e-6:
                    srot = float(pad.get("slot_rot", arot) or 0.0)
                    if ov is not None:
                        base_rot = float(comp.get("rot", 0.0))
                        base_mir = bool(comp.get("mirror", False))
                        if mir == base_mir:
                            srot = (srot + (rot - base_rot)) % 180.0
                        else:
                            rel_s = srot - float(pad.get("arot", 0.0))
                            srot = (arot - rel_s) % 180.0
                    rec["hole_shape"] = "slot"
                    rec["slot_length"] = sl
                    rec["slot_width"] = sw
                    rec["slot_rot"] = srot % 180.0
            if eff_poly is not None:
                rec["poly"] = eff_poly
            out.append(rec)
    return out


def arc_polyline(
    cx: float,
    cy: float,
    r: float,
    sa_deg: float,
    ea_deg: float,
    *,
    steps_per_90: int = 8,
) -> list[tuple[float, float]]:
    """Discretize a CCW arc (degrees) into polyline points."""
    span = (float(ea_deg) - float(sa_deg)) % 360.0
    if span <= 1e-6:
        span = 360.0
    n = max(4, int(math.ceil(span / (90.0 / max(steps_per_90, 2)))))
    return [
        (
            cx + r * math.cos(math.radians(sa_deg + span * k / n)),
            cy + r * math.sin(math.radians(sa_deg + span * k / n)),
        )
        for k in range(n + 1)
    ]


def _normalize_holes(raw_holes: Any) -> list[list[tuple[float, float]]]:
    """Normalize a list of polygon hole rings, dropping degenerate (<3 vertex) rings."""
    if not raw_holes or not isinstance(raw_holes, (list, tuple)):
        return []
    holes: list[list[tuple[float, float]]] = []
    for raw_ring in raw_holes:
        if not isinstance(raw_ring, (list, tuple)) or len(raw_ring) < 3:
            continue
        ring: list[tuple[float, float]] = []
        valid = True
        for p in raw_ring:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                valid = False
                break
            ring.append((float(p[0]), float(p[1])))
        if valid and len(ring) >= 3:
            holes.append(ring)
    return holes


def _ring_abs_area(ring: list[tuple[float, float]]) -> float:
    acc = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def _raw_region_polygon(reg: dict[str, Any]) -> Polygon | None:
    """Build an unrepaired Shapely Polygon from ``reg`` prior to ``.buffer(0)``."""
    outer = reg.get("pts") or []
    if len(outer) < 3:
        return None
    raw_holes = _normalize_holes(reg.get("holes"))
    valid_holes = [h for h in raw_holes if _ring_abs_area(h) > 1e-9]
    if not valid_holes:
        return Polygon(outer)
    return Polygon(outer, valid_holes)


def check_region_validity(reg: dict[str, Any]) -> tuple[bool, str]:
    """Return ``(is_valid, reason)`` for a raw copper region BEFORE ``.buffer(0)`` repair."""
    try:
        poly = _raw_region_polygon(reg)
    except Exception as exc:
        return False, f"PolygonError: {exc}"
    if poly is None or poly.is_valid:
        return True, "Valid Geometry"
    from shapely.validation import explain_validity

    return False, str(explain_validity(poly))


def region_is_raw_valid(reg: dict[str, Any]) -> bool:
    """Return True if ``reg`` is topologically valid before ``.buffer(0)`` repair."""
    ok, _reason = check_region_validity(reg)
    return ok


def region_polygon(reg: dict[str, Any]) -> Polygon:
    """Build a topologically valid Shapely Polygon honoring optional ``holes`` rings."""
    outer = reg.get("pts") or []
    if len(outer) < 3:
        return Polygon()
    raw_holes = _normalize_holes(reg.get("holes"))
    valid_holes = [h for h in raw_holes if _ring_abs_area(h) > 1e-9]
    if not valid_holes:
        return Polygon(outer).buffer(0)
    try:
        poly = Polygon(outer, valid_holes).buffer(0)
        if not poly.is_empty:
            return poly
    except Exception:
        pass
    # Fallback: subtract valid hole polygons individually if ring nesting is irregular
    poly = Polygon(outer).buffer(0)
    for h in valid_holes:
        try:
            hp = Polygon(h).buffer(0)
            if not hp.is_empty:
                poly = poly.difference(hp)
        except Exception:
            continue
    return poly.buffer(0)


def straight_chains(edges, stops):
    """Yield deterministic, oriented, unbranched runs on one net and layer.

    Each edge keeps its source ID and width. Never snap distinct short steps to
    each other. A T in the middle of a span interrupts consecutive turns but
    must not manufacture a short segment in the input.
    """
    incident = {}
    tree = STRtree([e["ls"] for e in edges])
    for i, edge in enumerate(edges):
        for p in (edge["a"], edge["b"]):
            incident.setdefault(p, []).append(i)
    cuts = {p for p, ids in incident.items() if len(ids) != 2 or stops(p)}
    interior = set()
    for p, ids in incident.items():
        point = Point(p)
        for j in tree.query(point, predicate="dwithin", distance=1e-8):
            if j not in ids:
                cuts.add(p)
                interior.add(int(j))

    def walk(start, i):
        p = start
        chain = []
        while i not in used:
            used.add(i)
            edge = edges[i]
            q = edge["b"] if p == edge["a"] else edge["a"]
            chain.append((p, q, edge["tid"], i in interior))
            if q in cuts:
                break
            left, right = incident[q]
            p, i = q, right if left == i else left
        return chain

    used = set()
    for p in sorted(cuts):
        for i in incident[p]:
            if i not in used:
                yield walk(p, i), False
    for i, edge in enumerate(edges):
        if i not in used:
            yield walk(edge["a"], i), True


def _append_native_segments(t, tid, net, tracks, arcs):
    """Import segment-only records without inventing links across disconnected runs."""
    base = dict(id=tid, net=net, layer=str(t["layer"]), w=float(t["w"]))
    for sg in t.get("segs") or []:
        if not sg:
            continue
        if sg[0] == "L" and len(sg) >= 5:
            pts = [(float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4]))]
            tracks.append(dict(base, pts=pts, segs=None, grp=str(t.get("grp", ""))))
        elif sg[0] == "A" and len(sg) >= 6:
            cx, cy, r, sa, ea = map(float, sg[1:6])
            arcs.append(dict(base, cx=cx, cy=cy, r=r, sa=sa, ea=ea))


def iter_merged_primitives(
    board: dict[str, Any],
    route: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge baseline ``board`` copper with ``route`` copper (honoring ``replace_nets``).

    Returns normalized ``(tracks, vias, arcs, regions)`` lists of dicts.
    """
    rt = unwrap_route(route)
    replace_nets = set(rt.get("replace_nets", []))

    tracks: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    regions: list[dict[str, Any]] = []

    raw_spoke_idxs = board.get("thermal_spoke_indices")
    spoke_idx_set = (
        {int(i) for i in raw_spoke_idxs}
        if isinstance(raw_spoke_idxs, (list, tuple, set))
        else set()
    )

    # Baseline board.json copper (compact list format or dict format)
    for idx, t in enumerate(board.get("tracks", [])):
        if isinstance(t, dict):
            net = str(t.get("net") or "")
            if net in replace_nets:
                continue
            is_spoke = (str(t.get("kind") or "") == "thermal_spoke") or (idx in spoke_idx_set)
            pts = [(float(p[0]), float(p[1])) for p in t.get("pts") or []]
            if len(pts) < 2 and t.get("segs"):
                _append_native_segments(t, str(t.get("id", f"bt{idx}")),
                                        str(t.get("net") or ""), tracks, arcs)
            if len(pts) >= 2:
                rec = {
                    "id": str(t.get("id", f"bt{idx}")),
                    "net": net,
                    "layer": str(t["layer"]),
                    "w": float(t["w"]),
                    "pts": pts,
                    "segs": t.get("segs"),
                    "grp": str(t.get("grp", "")),
                }
                if is_spoke:
                    rec["kind"] = "thermal_spoke"
                tracks.append(rec)
        elif len(t) >= 7:
            net = str(t[1] or "")
            if net in replace_nets:
                continue
            is_spoke = (idx in spoke_idx_set) or (len(t) >= 8 and str(t[7]) == "thermal_spoke")
            rec = {
                "id": f"bt{idx}",
                "net": net,
                "layer": str(t[0]),
                "w": float(t[6]),
                "pts": [(float(t[2]), float(t[3])), (float(t[4]), float(t[5]))],
                "segs": None,
                "grp": "",
            }
            if is_spoke:
                rec["kind"] = "thermal_spoke"
            tracks.append(rec)

    for idx, a in enumerate(board.get("arcs", [])):
        if isinstance(a, dict):
            net = str(a.get("net") or "")
            if net in replace_nets:
                continue
            arcs.append(
                {
                    "id": str(a.get("id", f"ba{idx}")),
                    "net": net,
                    "layer": str(a["layer"]),
                    "cx": float(a["cx"]),
                    "cy": float(a["cy"]),
                    "r": float(a["r"]),
                    "sa": float(a["sa"]),
                    "ea": float(a["ea"]),
                    "w": float(a["w"]),
                }
            )
        elif len(a) >= 8:
            net = str(a[1] or "")
            if net in replace_nets:
                continue
            arcs.append(
                {
                    "id": f"ba{idx}",
                    "net": net,
                    "layer": str(a[0]),
                    "cx": float(a[2]),
                    "cy": float(a[3]),
                    "r": float(a[4]),
                    "sa": float(a[5]),
                    "ea": float(a[6]),
                    "w": float(a[7]),
                }
            )

    for idx, v in enumerate(board.get("vias", [])):
        if isinstance(v, dict):
            net = str(v.get("net") or "")
            if net in replace_nets:
                continue
            vias.append(
                {
                    "id": str(v.get("id", f"bv{idx}")),
                    "net": net,
                    "x": float(v["x"]),
                    "y": float(v["y"]),
                    "d": float(v.get("d", v.get("dia", 0.30))),
                    "h": float(v.get("h", v.get("hole", v.get("drill", 0.15)))),
                    **_usage_flags(v),
                    "l1": str(v.get("l1", "TOP")),
                    "l2": str(v.get("l2", "BOT")),
                }
            )
        elif len(v) >= 5:
            net = str(v[4] or "")
            if net in replace_nets:
                continue
            vias.append(
                {
                    "id": f"bv{idx}",
                    "net": net,
                    "x": float(v[0]),
                    "y": float(v[1]),
                    "d": float(v[2]),
                    "h": float(v[3]),
                    "l1": str(v[5]) if len(v) > 5 else "TOP",
                    "l2": str(v[6]) if len(v) > 6 else "BOT",
                }
            )

    for idx, reg in enumerate(board.get("regions", [])):
        if isinstance(reg, dict):
            net = str(reg.get("net") or "")
            if net in replace_nets:
                continue
            pts = [(float(p[0]), float(p[1])) for p in reg.get("pts", [])]
            if len(pts) >= 3:
                regions.append(
                    {
                        "id": str(reg.get("id", f"br{idx}")),
                        "net": net,
                        "layer": str(reg["layer"]),
                        "pts": pts,
                        "holes": _normalize_holes(reg.get("holes")),
                    }
                )
        elif len(reg) >= 3:
            net = str(reg[1] or "")
            if net in replace_nets:
                continue
            pts = [(float(p[0]), float(p[1])) for p in reg[2]]
            if len(pts) >= 3:
                raw_holes = reg[3] if len(reg) >= 4 else None
                regions.append(
                    {
                        "id": f"br{idx}",
                        "net": net,
                        "layer": str(reg[0]),
                        "pts": pts,
                        "holes": _normalize_holes(raw_holes),
                    }
                )

    # Scenario route copper
    for idx, t in enumerate(rt.get("tracks", [])):
        if isinstance(t, dict):
            is_spoke = str(t.get("kind") or "") == "thermal_spoke"
            pts = [(float(p[0]), float(p[1])) for p in t.get("pts") or []]
            if len(pts) < 2 and t.get("segs"):
                _append_native_segments(t, str(t.get("id", f"t{idx}")),
                                        str(t.get("net") or ""), tracks, arcs)
            if len(pts) >= 2:
                rec = {
                    "id": str(t.get("id", f"t{idx}")),
                    "net": str(t.get("net") or ""),
                    "layer": str(t["layer"]),
                    "w": float(t["w"]),
                    "pts": pts,
                    "segs": t.get("segs"),
                    "grp": str(t.get("grp", "")),
                }
                if is_spoke:
                    rec["kind"] = "thermal_spoke"
                tracks.append(rec)
        elif len(t) >= 7:
            is_spoke = len(t) >= 8 and str(t[7]) == "thermal_spoke"
            rec = {
                "id": f"t{idx}",
                "net": str(t[1] or ""),
                "layer": str(t[0]),
                "w": float(t[6]),
                "pts": [(float(t[2]), float(t[3])), (float(t[4]), float(t[5]))],
                "segs": None,
                "grp": "",
            }
            if is_spoke:
                rec["kind"] = "thermal_spoke"
            tracks.append(rec)

    for idx, a in enumerate(rt.get("arcs", [])):
        if isinstance(a, dict):
            arcs.append(
                {
                    "id": str(a.get("id", f"a{idx}")),
                    "net": str(a.get("net") or ""),
                    "layer": str(a["layer"]),
                    "cx": float(a["cx"]),
                    "cy": float(a["cy"]),
                    "r": float(a["r"]),
                    "sa": float(a["sa"]),
                    "ea": float(a["ea"]),
                    "w": float(a["w"]),
                }
            )
        elif len(a) >= 8:
            arcs.append(
                {
                    "id": f"a{idx}",
                    "net": str(a[1] or ""),
                    "layer": str(a[0]),
                    "cx": float(a[2]),
                    "cy": float(a[3]),
                    "r": float(a[4]),
                    "sa": float(a[5]),
                    "ea": float(a[6]),
                    "w": float(a[7]),
                }
            )

    for idx, v in enumerate(rt.get("vias", [])):
        if isinstance(v, dict):
            vias.append(
                {
                    "id": str(v.get("id", f"v{idx}")),
                    "net": str(v.get("net") or ""),
                    "x": float(v["x"]),
                    "y": float(v["y"]),
                    "d": float(v.get("d", v.get("dia", 0.30))),
                    "h": float(v.get("h", v.get("hole", v.get("drill", 0.15)))),
                    **_usage_flags(v),
                    "l1": str(v.get("l1", "TOP")),
                    "l2": str(v.get("l2", "BOT")),
                }
            )
        elif len(v) >= 5:
            vias.append(
                {
                    "id": f"v{idx}",
                    "net": str(v[4] or ""),
                    "x": float(v[0]),
                    "y": float(v[1]),
                    "d": float(v[2]),
                    "h": float(v[3]),
                    "l1": str(v[5]) if len(v) > 5 else "TOP",
                    "l2": str(v[6]) if len(v) > 6 else "BOT",
                }
            )

    for idx, reg in enumerate(rt.get("regions", [])):
        if isinstance(reg, dict):
            pts = [(float(p[0]), float(p[1])) for p in reg.get("pts", [])]
            if len(pts) >= 3:
                regions.append(
                    {
                        "id": str(reg.get("id", f"r{idx}")),
                        "net": str(reg.get("net") or ""),
                        "layer": str(reg["layer"]),
                        "pts": pts,
                        "holes": _normalize_holes(reg.get("holes")),
                    }
                )
        elif len(reg) >= 3:
            pts = [(float(p[0]), float(p[1])) for p in reg[2]]
            if len(pts) >= 3:
                raw_holes = reg[3] if len(reg) >= 4 else None
                regions.append(
                    {
                        "id": f"r{idx}",
                        "net": str(reg[1] or ""),
                        "layer": str(reg[0]),
                        "pts": pts,
                        "holes": _normalize_holes(raw_holes),
                    }
                )

    return tracks, vias, arcs, regions


def collect_copper(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    *,
    placements: dict[str, Any] | None = None,
    arc_steps_per_90: int = 8,
) -> list[dict[str, Any]]:
    """Collect all copper polygons (pads, tracks, arcs, vias, regions) with layers."""
    layers_all = set(board_layers(board))
    objs: list[dict[str, Any]] = []

    for p in effective_pad_geoms(board, placements):
        pad_g = p["g"]
        if p["th"] and p["hole"] > max(p["w"], p["h"]) + 1e-6:
            pad_g = pad_g.union(Point(p["c"]).buffer(p["hole"] / 2.0, quad_segs=16))
        objs.append(
            {
                "kind": "pad",
                "id": p["id"],
                "net": p["net"],
                "layers": p["layers"],
                "g": pad_g,
                "c": p["c"],
                "ref": p["ref"],
                "pin": p["pin"],
                "th": p["th"],
                "hole": p["hole"],
            }
        )

    for idx, cr in enumerate(board.get("compregions", [])):
        pts = [(float(p[0]), float(p[1])) for p in cr.get("pts", [])]
        if len(pts) >= 3:
            poly = Polygon(pts).buffer(0)
            if not poly.is_empty:
                objs.append(
                    {
                        "kind": "region",
                        "id": f"{cr.get('ref', 'comp')}~cr{idx}",
                        "net": str(cr.get("net") or ""),
                        "layers": {str(cr["layer"])},
                        "g": poly,
                        "ref": str(cr.get("ref", "")),
                    }
                )

    tracks, vias, arcs, regions = iter_merged_primitives(board, route)
    for t in tracks:
        if len(t["pts"]) >= 2:
            g = LineString(t["pts"]).buffer(max(t["w"], 1e-4) / 2.0, quad_segs=8)
            objs.append(
                {
                    "kind": "track",
                    "id": t["id"],
                    "net": t["net"],
                    "layers": {t["layer"]},
                    "g": g,
                }
            )

    for a in arcs:
        pts = arc_polyline(
            a["cx"],
            a["cy"],
            a["r"],
            a["sa"],
            a["ea"],
            steps_per_90=arc_steps_per_90,
        )
        if len(pts) >= 2:
            g = LineString(pts).buffer(max(a["w"], 1e-4) / 2.0, quad_segs=8)
            objs.append(
                {
                    "kind": "arc",
                    "id": a["id"],
                    "net": a["net"],
                    "layers": {a["layer"]},
                    "g": g,
                }
            )

    ordered_layers = board_layers(board)
    for v in vias:
        l1, l2 = v.get("l1", "TOP"), v.get("l2", "BOT")
        if l1 in ordered_layers and l2 in ordered_layers:
            i1, i2 = ordered_layers.index(l1), ordered_layers.index(l2)
            v_layers = set(ordered_layers[min(i1, i2) : max(i1, i2) + 1])
        else:
            v_layers = set(layers_all)
        objs.append(
            {
                "kind": "via",
                "id": v["id"],
                "net": v["net"],
                "layers": v_layers,
                "c": (v["x"], v["y"]),
                "g": Point(v["x"], v["y"]).buffer(max(v["d"], 1e-4) / 2.0, quad_segs=16),
            }
        )

    for reg in regions:
        poly = region_polygon(reg)
        if not poly.is_empty:
            objs.append(
                {
                    "kind": "region",
                    "id": reg["id"],
                    "net": reg["net"],
                    "layers": {reg["layer"]},
                    "g": poly,
                }
            )

    return objs


def outline_overlap_metrics(
    outer_poly: Polygon,
    cand_poly: Polygon,
    *,
    iou_thresh: float = 0.98,
    sym_diff_frac: float = 0.01,
) -> tuple[bool, float, float]:
    """Return ``(is_duplicate, iou, sym_diff_area)`` comparing a candidate cutout against ``outer_poly``."""
    if outer_poly.is_empty or cand_poly.is_empty or outer_poly.area <= 1e-6:
        return False, 0.0, 0.0
    b1, b2 = outer_poly.bounds, cand_poly.bounds
    if b1[2] < b2[0] or b2[2] < b1[0] or b1[3] < b2[1] or b2[3] < b1[1]:
        return False, 0.0, outer_poly.area + cand_poly.area
    # Quick area ratio reject when candidate is clearly a small interior cutout.
    area_ratio = cand_poly.area / outer_poly.area
    if area_ratio < min(iou_thresh, 1.0 - sym_diff_frac) * 0.9:
        return False, 0.0, abs(outer_poly.area - cand_poly.area)
    inter = float(outer_poly.intersection(cand_poly).area)
    union = float(outer_poly.union(cand_poly).area)
    if union <= 1e-6:
        return False, 0.0, 0.0
    iou = inter / union
    sym_diff = float(outer_poly.symmetric_difference(cand_poly).area)
    is_dup = (iou > iou_thresh) or ((sym_diff / outer_poly.area) < sym_diff_frac)
    return is_dup, iou, sym_diff


def is_duplicate_outline_polygon(
    outer_poly: Polygon,
    cand_poly: Polygon,
    *,
    iou_thresh: float = 0.98,
    sym_diff_frac: float = 0.01,
) -> bool:
    """Return True when ``cand_poly`` geometrically duplicates ``outer_poly``."""
    matched, _, _ = outline_overlap_metrics(
        outer_poly, cand_poly, iou_thresh=iou_thresh, sym_diff_frac=sym_diff_frac
    )
    return matched
