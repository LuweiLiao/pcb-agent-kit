"""Per-net geometric craftsmanship scanner and single-net highlight montage renderer.

Detects autorouter and hand-routing craftsmanship defects across all nets in a
``board.json`` + ``scenario.json`` digital twin:
- ``ACUTE_JUNCTION``: acid traps / 45-deg Y- or T-junctions (< 80 deg between branches,
  including segment-interior T-touches and acute hairpins)
- ``V_SPIKE``: diagonal V/U-peaks (chamfered with short bridge or sharp diag-to-diag bend)
- ``Z_KINK``: short opposite-sign Z-kink / S-jog
- ``FALSE_90_CAP``: fake-chamfered 90-deg cap (two same-sign bends with bridge < ``short_seg_mm``)
- ``NIBBLING_VIA``: via partially overlapping an SMD pad edge instead of centered VIPPO or cleanly outside
- ``WIDTH_BULGE``: abrupt wide-to-narrow track end-cap bulge without a C1 taper region
- ``ASYMMETRIC_DUAL_VIA``: dual transition vias hanging off one side or partially unconnected
- ``NON_ORTHO_TEE``: 3-way open-copper signal fork without a collinear straight trunk
- ``PAD_ACUTE_NOTCH``: oblique track entering a rectangular SMD pad edge forming an exposed <75 deg concave copper acid-trap wedge
- ``DUPLICATE_SEGMENT``: excess centerline overlap per net and layer.
- ``DEAD_END_VIA``: annulus connected on fewer than two layers (checked on GND when GND is not skipped;
  overrides thermal-pad exemption when blocked by a ``PROHIBIT COPPER`` keepout).
- Plus secondary checks: ``BAD_CORNER`` (non-diagonal >50 deg bend, intra-polyline or cross-track), ``TINY_SEG``, ``END_HOOK``
"""
from __future__ import annotations

import collections
import math
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    POWER_OR_GND_NET_RE,
    arc_polyline,
    board_layers,
    check_region_validity,
    straight_chains,
    via_span,
    effective_pad_geoms,
    is_power_or_gnd_net,
    iter_merged_primitives,
    region_polygon,
)
from pcbtwin.core.route_check import GND_PLANE_NET_RE, is_gnd_plane_net

# Color palette for arbitrary layer stacks (RGB)
_LAYER_PALETTE: dict[str, tuple[int, int, int]] = {
    "TOP": (255, 72, 72),
    "BOT": (65, 185, 255),
    "L2": (95, 225, 195),
    "L3": (65, 235, 115),
    "L4": (255, 215, 55),
    "L5": (220, 110, 255),
    "L6": (255, 145, 45),
    "L7": (140, 200, 255),
    "L8": (255, 115, 180),
}
_FALLBACK_COLORS: tuple[tuple[int, int, int], ...] = (
    (120, 240, 160),
    (255, 190, 90),
    (180, 140, 255),
    (90, 215, 245),
)


def _layer_color(layer: str, idx: int = 0) -> tuple[int, int, int]:
    if layer in _LAYER_PALETTE:
        return _LAYER_PALETTE[layer]
    return _FALLBACK_COLORS[idx % len(_FALLBACK_COLORS)]


def _vec(a: tuple[float, float], b: tuple[float, float]) -> tuple[tuple[float, float], float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return (0.0, 0.0), 0.0
    return (dx / length, dy / length), length


def _ang_between(u: tuple[float, float], v: tuple[float, float]) -> float:
    dot = max(-1.0, min(1.0, u[0] * v[0] + u[1] * v[1]))
    return math.degrees(math.acos(dot))


def _turn_deg(u: tuple[float, float], w: tuple[float, float]) -> float:
    return math.degrees(
        math.atan2(u[0] * w[1] - u[1] * w[0], u[0] * w[0] + u[1] * w[1])
    )


def _is_diag(u: tuple[float, float]) -> bool:
    ang = abs(math.degrees(math.atan2(u[1], u[0]))) % 90.0
    return 35.0 < ang < 55.0


def _pt_on_seg_interior(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
    tol: float = 0.015,
) -> bool:
    """Return True if ``p`` lies strictly on the interior of segment ``(a, b)``."""
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 < 1e-10:
        return False
    t = ((px - ax) * dx + (py - ay) * dy) / l2
    if t <= 0.005 or t >= 0.995:
        return False
    cx, cy = ax + t * dx, ay + t * dy
    return math.hypot(px - cx, py - cy) <= tol


def _seg_intersection(
    ls1: LineString,
    ls2: LineString,
    tol: float = 0.005,
) -> tuple[float, float] | None:
    """Return point intersection (proper crossing or T-touch) within ``tol`` mm."""
    if ls1.distance(ls2) > tol:
        return None
    inter = ls1.intersection(ls2)
    if inter.geom_type == "Point":
        return (round(float(inter.x), 4), round(float(inter.y), 4))
    return None


def _signed_perp_dist(
    p: tuple[float, float],
    a: tuple[float, float],
    u: tuple[float, float],
) -> float:
    """Signed perpendicular distance from ``p`` to the line through ``a`` with unit vector ``u``."""
    return (p[0] - a[0]) * (-u[1]) + (p[1] - a[1]) * u[0]


def _track_straight_segments(track: dict[str, Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Return straight ``(a, b)`` segments of a track (skipping smooth arc segs if present)."""
    segs_spec = track.get("segs")
    if segs_spec:
        out = []
        for sg in segs_spec:
            if sg and sg[0] == "L" and len(sg) >= 5:
                out.append(((float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4]))))
        return out
    pts = track.get("pts", [])
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def _is_pofv_exempt_pad(
    pad: dict[str, Any],
    pkg: str,
    allow_pofv: bool,
    pofv_set: set[str],
    *,
    gnd_subpad_arrays: set[tuple[str, str]] | None = None,
) -> bool:
    """Return True if a centered/enclosed via-in-pad on ``pad`` is exempt from non-POFV gating.

    Exempts:
    - Explicit ``allow_pofv=True`` or pad/ref listed in ``pofv_pads``
    - Large exposed/thermal/power pads (``area >= 4.0 mm^2`` or ``min(w, h) >= 2.0 mm``)
    - BGA / FBGA / TFBGA / WLCSP / CSP ball pads
    - Compact IC exposed thermal pads (e.g. ``QFN``/``DFN``/``SON``/``LGA``/``QFP``/``USIP``/``SIP``/``SIL``
      ``EP`` / pin ``0`` / ``pin > perimeter_pin_count`` with ``min(w, h) >= 1.2 mm``, or
      ``min(w, h) >= 0.90 mm`` and ``area >= 1.50 mm^2`` for explicit EP/numbered-EP pads)
    - Repeated same-``(ref, pin)`` GND thermal sub-pad arrays on multi-pin modules/ICs
      (``count >= 4`` and combined area ``>= 4.0 mm^2``, excluding ``_FREE_*``, passives, and connectors)
    - Connector mechanical shield/mounting anchor tabs (``pin`` in ``0/SH/SHIELD/MP/MT/MH``)
    - Bare circular ``_FREE_PADS`` testpoints (no soldered component -> no wicking/tombstoning)
    """
    if allow_pofv:
        return True
    pid = str(pad.get("id") or "")
    ref = str(pad.get("ref") or "")
    pin = str(pad.get("pin") or "")
    if pid in pofv_set or ref in pofv_set or f"{ref}.*" in pofv_set:
        return True

    pw = float(pad.get("w", 0.0))
    ph = float(pad.get("h", 0.0))
    pmin = min(pw, ph)
    parea = pw * ph
    if parea >= 4.0 or pmin >= 2.0:
        return True

    pkg_s = str(pkg or "")
    if pkg_s and _BGA_PKG_RE.search(pkg_s):
        return True

    pin_up = pin.upper()
    if pkg_s and (_THERMAL_IC_RE.search(pkg_s) or _EP_PKG_RE.search(pkg_s)):
        is_ep_pin = pin_up in _EP_PIN_NAMES
        if not is_ep_pin and pin.isdigit():
            m_cnt = _IC_PIN_COUNT_RE.search(pkg_s)
            if m_cnt and int(pin) > int(m_cnt.group(1)):
                is_ep_pin = True
        if is_ep_pin and (pmin >= 1.2 or (pmin >= 0.90 and parea >= 1.50)):
            return True

    if (
        gnd_subpad_arrays
        and ref
        and not ref.startswith("_FREE_")
        and pkg_s.upper() != "FREE_PADS"
        and is_gnd_plane_net(str(pad.get("net") or ""))
        and (ref, pin) in gnd_subpad_arrays
    ):
        return True

    if pin_up in _SHIELD_PIN_NAMES and pmin >= 0.6 and parea >= 0.9 and pkg_s and _SHIELD_CONN_RE.search(pkg_s):
        return True

    if ref == "_FREE_PADS" and str(pad.get("shape") or "").lower() == "circle" and pin_up.startswith("TP"):
        return True

    return False


_BGA_PKG_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:T?F?BGA|W?L?CSP|CSP|PBGA|CBGA|UBGA|VFBGA|LFBGA|DSBGA)(?:$|[^A-Z0-9])",
    re.IGNORECASE,
)
_EP_PKG_RE = re.compile(r"(?:^|[^A-Z0-9])EP(?:[0-9._-]|$)", re.IGNORECASE)
_THERMAL_IC_RE = re.compile(
    r"(?:QFN|DFN|SON|WSON|HVSON|PDFN|LGA|LQFP|TQFP|QFP|SSOP|TSSOP|MSOP|HSOP|ESOP|SOIC|LFCSP|MLF|UQFN|VQFN|WQFN|(?:^|[^A-Z])(?:USIP|SIP|SIL)(?:[-_]?\d|\b))",
    re.IGNORECASE,
)
_IC_PIN_COUNT_RE = re.compile(
    r"(?:(?:QFN|DFN|SON|WSON|HVSON|PDFN|LGA|LQFP|TQFP|QFP|SSOP|TSSOP|MSOP|HSOP|ESOP|SOIC|LFCSP|MLF|UQFN|VQFN|WQFN)|(?:^|[^A-Z])(?:USIP|SIP|SIL))"
    r"(?:[-_]?\d{3,4}(?=[-_]\d+(?:[^0-9xX*]|$)))?"
    r"[-_]?(\d+)",
    re.IGNORECASE,
)
_GND_PLANE_NET_RE = GND_PLANE_NET_RE
_CONNECTOR_PKG_RE = re.compile(
    r"(?:TYPE[-_]?C|USB[-_]?C|USB|CONN|RECEPT|HEADER|JACK|FPC|FFC|B2B|BOARD[-_]?TO[-_]?BOARD|RJ45|HDMI|SD[-_]?CARD|TF[-_]?CARD)",
    re.IGNORECASE,
)
_SHIELD_CONN_RE = re.compile(r"(?:USB|TYPE[-_]?C|CONN|SHIELD|JACK|SD[-_]?CARD|TF[-_]?CARD)", re.IGNORECASE)
_DISCRETE_PASSIVE_PKG_RE = re.compile(
    r"(?:^|[^A-Z0-9])(?:R|C|L|FB|D)?(?:01005|0201|0402|0603|0805|1206|1210)(?:$|[^A-Z0-9])"
    r"|SOD[-_]?(?:123|323|523|80|882|923)",
    re.IGNORECASE,
)
_DISCRETE_PASSIVE_REF_RE = re.compile(r"^(?:R|C|L|D|FB)\d", re.IGNORECASE)
_EP_PIN_NAMES = {"0", "EP", "PAD", "TAB", "THERMAL", "GND_EP", "SLUG", "SHIELD"}
_SHIELD_PIN_NAMES = {"0", "SH", "SHIELD", "MP", "MT", "MH"}


def _overlapping_lines(edges, min_overlap_mm: float = 1e-3):
    """Return each excess length once per copy, including partial retraces."""
    lines = [e["ls"] for e in edges]
    tree = STRtree(lines)
    for i, line in enumerate(lines):
        overlaps = []
        ids = {edges[i]["tid"]}
        for j in tree.query(line):
            if j >= i:
                continue
            shared = line.intersection(lines[j])
            if shared.length > min_overlap_mm:
                ids.add(edges[j]["tid"])
                overlaps.append(shared)
        if overlaps:
            merged = unary_union(overlaps)
            for piece in getattr(merged, "geoms", [merged]):
                if piece.length > min_overlap_mm:
                    yield sorted(ids), piece


def _via_contacts(vias, pads, edges_by_layer, arcs, regions, layers, comps):
    """Measure copper on the plated annulus. A drill or an antipad is empty."""
    copper = collections.defaultdict(list)
    for pad in pads:
        g = pad["g"]
        if pad["hole"] > 0:
            g = g.difference(Point(pad["c"]).buffer(pad["hole"] / 2, quad_segs=32))
        for layer in pad["layers"]:
            copper[layer].append(g)
    for layer, edges in edges_by_layer.items():
        for e in edges:
            copper[layer].append(e["ls"].buffer(e["w"] / 2, quad_segs=24))
    for arc in arcs:
        pts = arc_polyline(arc["cx"], arc["cy"], arc["r"], arc["sa"], arc["ea"], steps_per_90=48)
        copper[arc["layer"]].append(LineString(pts).buffer(arc["w"] / 2, quad_segs=24))
    for region in regions:
        copper[region["layer"]].append(region["g"])
    trees = {layer: STRtree(items) for layer, items in copper.items()}

    for via in vias:
        pt = Point(via["x"], via["y"])
        annulus = pt.buffer(via["d"] / 2, quad_segs=48).difference(
            pt.buffer(via["h"] / 2, quad_segs=48)
        )
        span = via_span(via, layers)
        contacts = [
            layer for layer in span if layer in trees and any(
                annulus.intersection(copper[layer][j]).area > 1e-10
                for j in trees[layer].query(annulus)
            )
        ]
        exemption = "testpoint" if via.get("testpoint") else None
        if via.get("thermal"):
            exemption = "declared thermal via"
        for pad in pads:
            if not pad["layers"].intersection(span) or not pad["g"].covers(pt):
                continue
            pin = pad["pin"].upper()
            pkg = str(comps.get(pad["ref"], {}).get("pkg") or "")
            if pad.get("testpoint") or pin.startswith("TP") or re.search(r"TEST[-_ ]?POINT", pkg, re.I):
                exemption = "testpoint"
            pin_count = _IC_PIN_COUNT_RE.search(pkg)
            numbered_ep = (_EP_PKG_RE.search(pkg) and pin_count and pin.isdigit()
                           and int(pin) > int(pin_count[1]))
            if pad.get("thermal") or pin in {"EP", "THERMAL", "GND_EP", "SLUG"} or numbered_ep or (
                pin == "0" and _THERMAL_IC_RE.search(pkg) and min(pad["w"], pad["h"]) >= 1.2
            ):
                exemption = "thermal pad"
        yield via, contacts, exemption


def scan_craft_defects(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    *,
    skip_nets: set[str] | None = None,
    placements: dict[str, Any] | None = None,
    bulge_ratio: float = 1.6,
    short_seg_mm: float = 0.25,
    allow_pofv: bool = False,
    pofv_pads: set[str] | None = None,
    strict_45: bool = False,
    angle_tol_deg: float = 1.0,
    eccentric_via_min_mm: float | None = None,
) -> dict[str, Any]:
    """Scan all routed nets for geometric craftsmanship defects.

    Parameters
    ----------
    board:
        Board dictionary following ``board.json`` schema.
    route:
        Route dictionary (or scenario wrapper) following ``scenario.json`` schema.
    skip_nets:
        Nets to omit from scanning. Defaults to ``{"GND"}`` when ``None``.
    placements:
        Optional component placement override map.
    bulge_ratio:
        Minimum ``w_big / w_small`` ratio to flag an un-tapered ``WIDTH_BULGE``.
    short_seg_mm:
        Short bridge threshold (mm) for ``FALSE_90_CAP`` (and scaled for ``Z_KINK``).

    Returns
    -------
    dict
        ``{"summary": {kind: count}, "findings": [...], "total": int}``.
    """
    pofv_set = set(pofv_pads or ())
    comps_meta = board.get("comps") or {}
    layers_all = board_layers(board)
    pads = effective_pad_geoms(board, placements)
    tracks, vias, _arcs, regions = iter_merged_primitives(board, route)
    if skip_nets is None:
        all_net_names = {
            str(x.get("net") or "")
            for seq in (tracks, vias, pads, regions)
            for x in seq
            if x.get("net")
        } | {str(k) for k in (board.get("nets") or {})}
        matched_gnds = {n for n in all_net_names if is_gnd_plane_net(n)}
        skip = matched_gnds if matched_gnds else {"GND"}
        gnd_included_flag = False
    else:
        skip = {str(s).strip() for s in skip_nets if str(s).strip()}
        gnd_included_flag = not any(is_gnd_plane_net(n) for n in skip)

    net_tracks: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_vias: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_pads: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_regions: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    net_arcs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for arc in _arcs:
        net_arcs[arc["net"]].append(arc)
    for t in tracks:
        for sg in t.get("segs") or ():
            if sg and sg[0] == "A" and len(sg) >= 6:
                cx, cy, r, sa, ea = map(float, sg[1:6])
                net_arcs[t["net"]].append(dict(layer=t["layer"], w=t["w"], cx=cx, cy=cy, r=r, sa=sa, ea=ea))
        if t["net"] and t["net"] not in skip:
            net_tracks[t["net"]].append(t)
    for v in vias:
        if v["net"] and v["net"] not in skip:
            net_vias[v["net"]].append(v)
    for p in pads:
        if p["net"] and p["net"] not in skip:
            net_pads[p["net"]].append(p)
    raw_invalid_regions: list[tuple[dict[str, Any], Polygon, str]] = []
    for reg in regions:
        if reg["net"] and reg["net"] not in skip:
            is_raw_ok, invalid_reason = check_region_validity(reg)
            poly = region_polygon(reg)
            if not is_raw_ok:
                raw_invalid_regions.append((reg, poly, invalid_reason))
            if not poly.is_empty:
                net_regions[reg["net"]].append(
                    {"id": reg["id"], "layer": reg["layer"], "g": poly}
                )

    all_nets = sorted(
        set(net_tracks.keys()) | set(net_vias.keys()) | set(net_regions.keys())
    )

    # Identify repeated same-(ref, pin) SMD GND thermal sub-pad arrays on multi-pin
    # modules/ICs (count >= 4, combined area >= 4.0 mm^2), strictly excluding synthetic
    # _FREE_* wire-solder pads, discrete passives, connectors, and low-pin switches.
    unique_pins_by_ref: dict[str, set[str]] = collections.defaultdict(set)
    _subpad_counts: dict[tuple[str, str], int] = collections.Counter()
    _subpad_areas: dict[tuple[str, str], float] = collections.defaultdict(float)
    for p in pads:
        ref_s = str(p.get("ref") or "")
        pin_s = str(p.get("pin") or "")
        if not ref_s or not pin_s:
            continue
        unique_pins_by_ref[ref_s].add(pin_s)
        if p["th"] or ref_s.startswith("_FREE_"):
            continue
        if not is_gnd_plane_net(str(p.get("net") or "")):
            continue
        comp_d = comps_meta.get(ref_s) or {}
        pkg_s = str(comp_d.get("pkg") or comp_d.get("footprint") or "")
        if pkg_s.upper() == "FREE_PADS":
            continue
        if _DISCRETE_PASSIVE_REF_RE.match(ref_s) or (pkg_s and _DISCRETE_PASSIVE_PKG_RE.search(pkg_s)):
            continue
        if pkg_s and _CONNECTOR_PKG_RE.search(pkg_s):
            continue
        key = (ref_s, pin_s)
        _subpad_counts[key] += 1
        _subpad_areas[key] += float(p.get("w", 0.0)) * float(p.get("h", 0.0))
    gnd_subpad_arrays: set[tuple[str, str]] = {
        key
        for key, cnt in _subpad_counts.items()
        if cnt >= 4 and _subpad_areas[key] >= 4.0 and len(unique_pins_by_ref[key[0]]) >= 5
    }

    # Identify differential-pair member nets once so symmetric 45-deg tuning trapezoids
    # with clean >= 0.80 mm flat bridges are not misflagged as short Z_KINK zigzags.
    from pcbtwin.checks.diff_pair import auto_detect_diff_pairs

    _all_board_nets: set[str] = {str(n) for n in (board.get("nets") or {}) if n}
    _active_board_nets: set[str] = set(all_nets)
    for _p in pads:
        if _p["net"]:
            _all_board_nets.add(_p["net"])
    for _t in tracks:
        if _t["net"]:
            _all_board_nets.add(_t["net"])
            _active_board_nets.add(_t["net"])
    for _a in _arcs:
        if _a["net"]:
            _all_board_nets.add(_a["net"])
            _active_board_nets.add(_a["net"])
    for _v in vias:
        if _v["net"]:
            _all_board_nets.add(_v["net"])
            _active_board_nets.add(_v["net"])
    diff_pair_nets: set[str] = {
        n
        for pair in auto_detect_diff_pairs(
            _all_board_nets,
            active_nets=_active_board_nets,
            comps=board.get("comps"),
        )
        for n in pair
    }

    # Index copper-pour keepouts (PROHIBIT with empty types or FILL/COPPER/PLANE)
    # so stranded thermal/stitching vias trapped inside a keepout slit are caught
    # even when carrying a thermal-pad exemption or residing on GND (when included).
    pour_keepouts: list[tuple[str, set[str], Any]] = []
    for ko_idx, ko in enumerate(board.get("keepouts") or []):
        if not isinstance(ko, dict):
            continue
        pts_raw = ko.get("poly") or ko.get("pts") or []
        if not isinstance(pts_raw, (list, tuple)) or len(pts_raw) < 3:
            continue
        try:
            ko_poly = Polygon([(float(pt[0]), float(pt[1])) for pt in pts_raw])
        except (TypeError, ValueError, IndexError):
            continue
        if not ko_poly.is_valid:
            ko_poly = ko_poly.buffer(0)
        if ko_poly.is_empty or ko_poly.area <= 1e-6:
            continue
        p_types = {str(x).upper() for x in (ko.get("prohibit_types") or []) if str(x).strip()}
        if p_types and not (p_types & {"FILL", "COPPER", "PLANE"}):
            continue
        ko_layer = str(ko.get("layer") or "MULTI").upper()
        k_layers = set(layers_all) if ko_layer in ("MULTI", "ALL", "*") else {ko_layer}
        pour_keepouts.append((str(ko.get("id") or f"ko_{ko_idx}"), k_layers, ko_poly))

    findings: list[dict[str, Any]] = []

    via_contacts = []
    pending_pad_contacts = []
    overlap_mm = 0.0

    def add_finding(
        net: str,
        layer: str,
        kind: str,
        severity: str,
        xy: tuple[float, float],
        ids: list[str],
        detail: str,
    ) -> None:
        findings.append(
            {
                "net": net,
                "layer": layer,
                "kind": kind,
                "severity": severity,
                "x": round(float(xy[0]), 4),
                "y": round(float(xy[1]), 4),
                "ids": list(ids),
                "detail": detail,
            }
        )

    # Emit pre-repair topological validity diagnostics for raw copper regions
    for reg, repaired_poly, inv_reason in raw_invalid_regions:
        if not repaired_poly.is_empty:
            rp = repaired_poly.representative_point()
            inv_xy = (float(rp.x), float(rp.y))
        else:
            inv_xy = (float(reg["pts"][0][0]), float(reg["pts"][0][1]))
        add_finding(
            reg["net"],
            reg["layer"],
            "INVALID_REGION_POLYGON",
            "LOW",
            inv_xy,
            [reg["id"]],
            f"invalid raw copper region polygon {reg['id']} prior to .buffer(0) repair: {inv_reason}",
        )
        findings[-1]["validity_reason"] = inv_reason

    def _on_via_or_pad(net: str, layer: str, xy: tuple[float, float]) -> tuple[str, str] | None:
        pt = Point(xy)
        for v in net_vias[net]:
            if layer not in via_span(v, layers_all):
                continue
            if math.hypot(v["x"] - xy[0], v["y"] - xy[1]) < max(0.16, v["d"] / 2.0 + 0.02):
                return ("via", v["id"])
        for p in net_pads[net]:
            if layer in p["layers"] and p["g"].buffer(0.02).contains(pt):
                return ("pad", p["id"])
        return None

    def _inside_smd_pad(net: str, layer: str, geom: Any) -> bool:
        for p in net_pads[net]:
            if not p["th"] and layer in p["layers"] and p["g"].buffer(1e-3).contains(geom):
                return True
        return False

    def _bend_inside_smd_pad(
        net: str,
        layer: str,
        seg_a: tuple[tuple[float, float], float, tuple[float, float], tuple[float, float]],
        seg_b: tuple[tuple[float, float], float, tuple[float, float], tuple[float, float]],
    ) -> bool:
        v_pt = Point(seg_a[3])
        ls_a = LineString([seg_a[2], seg_a[3]])
        ls_b = LineString([seg_b[2], seg_b[3]])
        for p in net_pads[net]:
            if not p["th"] and layer in p["layers"]:
                pg = p["g"].buffer(1e-3)
                if pg.contains(v_pt) and (pg.contains(ls_a) or pg.contains(ls_b)):
                    return True
        return False

    kink_lim = max(short_seg_mm * 1.4, short_seg_mm)
    vpeak_lim = max(0.8, short_seg_mm * 3.2)

    for net in all_nets:
        by_layer: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        reg_by_layer: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for rg in net_regions[net]:
            reg_by_layer[rg["layer"]].append(rg)

        # Normalize both grouped polylines and compact straight primitives.
        # All shape checks below use the same topology, independent of source ID.
        for t in net_tracks[net]:
            layer = t["layer"]
            tid = t["id"]
            is_spoke = str(t.get("kind") or "") == "thermal_spoke"
            for a, b in _track_straight_segments(t):
                a, b = sorted((a, b))
                u, length = _vec(a, b)
                if not is_spoke and length <= 1e-3 + 1e-12:
                    add_finding(net, layer, "DEGENERATE_SEG", "HIGH",
                                ((a[0]+b[0])/2, (a[1]+b[1])/2), [tid],
                                f"degenerate micro/zero-length segment {length:.6f}mm <= 0.0010mm")
                edge = {"a": a, "b": b, "u": u, "len": length, "tid": tid,
                        "w": t["w"], "ls": LineString([a, b]), "is_spoke": is_spoke}
                by_layer[layer].append(edge)
                if is_spoke:
                    continue
                if 1e-3 + 1e-12 < length < 0.08 - 1e-10 and not _inside_smd_pad(net, layer, edge["ls"]):
                    add_finding(net, layer, "TINY_SEG", "MED",
                                ((a[0]+b[0])/2, (a[1]+b[1])/2), [tid],
                                f"micro segment {length:.6f}mm")
                elif strict_45 and length >= 0.08 - 1e-10 and not _inside_smd_pad(net, layer, edge["ls"]):
                    in_same_reg = any(
                        rg["g"].buffer(1e-3).contains(edge["ls"]) for rg in reg_by_layer[layer]
                    )
                    if not in_same_reg:
                        ang180 = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
                        rem45 = ang180 % 45.0
                        dev45 = min(rem45, 45.0 - rem45)
                        if dev45 > angle_tol_deg:
                            add_finding(
                                net,
                                layer,
                                "NON_45_SEGMENT",
                                "MED",
                                ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0),
                                [tid],
                                f"non-0/45/90-deg straight segment ({ang180:.1f} deg, off by {dev45:.1f} deg)",
                            )
                        for pt_in, pt_out in ((a, b), (b, a)):
                            for p in net_pads[net]:
                                if p["th"] or layer not in p["layers"]:
                                    continue
                                pshape = str(p.get("shape") or "").lower()
                                if pshape in {"circle", "polygon"} or min(p["w"], p["h"]) >= 1.3:
                                    continue
                                if p["g"].buffer(1e-3).contains(Point(pt_in)) and not p["g"].buffer(0.02).contains(Point(pt_out)):
                                    rel90 = (ang180 - float(p.get("arot", 0.0))) % 90.0
                                    dev90 = min(rel90, 90.0 - rel90)
                                    if dev90 > max(5.0, angle_tol_deg):
                                        pad_label = f"{pshape} pad" if pshape else "pad"
                                        add_finding(
                                            net,
                                            layer,
                                            "OBLIQUE_PAD_EXIT",
                                            "MED",
                                            pt_in,
                                            [tid, p["id"]],
                                            f"oblique exit from {pad_label} {p['id']} ({dev90:.1f} deg off pad axis)",
                                        )
                                    break

        if net_vias[net]:
            for via, contacts, exempt in _via_contacts(
                net_vias[net], net_pads[net], by_layer, net_arcs[net],
                net_regions[net], layers_all, comps_meta
            ):
                ko_blocked: list[str] = []
                effective_exempt = exempt
                if len(contacts) < 2 and pour_keepouts:
                    missing_layers = set(via_span(via, layers_all)) - set(contacts)
                    if missing_layers:
                        vdisk = Point(via["x"], via["y"]).buffer(
                            max(float(via.get("d", 0.30)), 0.0) * 0.5, quad_segs=16
                        )
                        ko_blocked = sorted(
                            {
                                kid
                                for kid, k_layers, k_poly in pour_keepouts
                                if (k_layers & missing_layers) and k_poly.intersects(vdisk)
                            }
                        )
                        if ko_blocked and exempt in ("thermal pad", "declared thermal via"):
                            effective_exempt = None
                row = dict(net=net, id=via["id"], x=via["x"], y=via["y"],
                           connected_layers=contacts, layer_count=len(contacts),
                           exemption=effective_exempt)
                if ko_blocked:
                    row["keepout_blocked"] = True
                    row["keepout_ids"] = ko_blocked
                    if exempt and effective_exempt is None:
                        row["raw_exemption"] = exempt
                via_contacts.append(row)
                if len(contacts) < 2 and not effective_exempt:
                    detail = f"connected layers: {', '.join(contacts) or 'none'}"
                    if ko_blocked:
                        detail += f"; blocked by keepout: {', '.join(ko_blocked)}"
                    add_finding(net, contacts[0] if contacts else "NONE", "DEAD_END_VIA",
                                "MEDIUM" if contacts else "HIGH", (via["x"], via["y"]), [via["id"]],
                                detail)
                    findings[-1].update(row)
                    # On a pad-only placement there are no routed paths yet. Report
                    # single-pad contacts separately from the historic VIP count.
                    if contacts and not (tracks or _arcs or regions):
                        pending_pad_contacts.append(findings.pop())

        inspected = collections.defaultdict(set)
        for layer in sorted(by_layer):
            edges = by_layer[layer]
            edges.sort(key=lambda e: (e["a"], e["b"], e["w"], e["tid"]))
            craft_edges = [e for e in edges if not e.get("is_spoke")]
            if craft_edges:
                for ids, piece in _overlapping_lines(craft_edges):
                    mid = piece.interpolate(0.5, normalized=True)
                    add_finding(net, layer, "DUPLICATE_SEGMENT", "MEDIUM", (mid.x, mid.y), ids,
                                f"repeated centerline {piece.length:.6f}mm")
                    findings[-1].update(start=list(piece.coords[0]), end=list(piece.coords[-1]),
                                        overlap_mm=round(piece.length, 9))
                    overlap_mm += piece.length
            # Degenerate pieces must never become turn vectors.
            edges[:] = [e for e in edges if e["len"] > 1e-3 + 1e-12]
            craft_edges = [e for e in edges if not e.get("is_spoke")]
            if not craft_edges:
                continue
            stops = [p["g"] for p in net_pads[net] if layer in p["layers"]]
            stops.extend(Point(v["x"], v["y"]) for v in net_vias[net] if layer in via_span(v, layers_all))
            for arc in net_arcs[net]:
                if arc["layer"] == layer:
                    stops.append(LineString(arc_polyline(
                        arc["cx"], arc["cy"], arc["r"], arc["sa"], arc["ea"], steps_per_90=48
                    )))
            stop_tree = STRtree(stops)

            def at_stop(p):
                return len(stop_tree.query(Point(p), predicate="dwithin", distance=1e-4)) > 0

            # Exact copies are one physical edge. Keep all originals for the
            # overlap report, width checks, contacts and merged-copper checks.
            unique = {(e["a"], e["b"]): e for e in craft_edges}
            for chain, closed in straight_chains(list(unique.values()), at_stop):
                if len(chain) < 2:
                    continue
                # Repeat two edges to inspect the seam of a cycle once.
                run = chain + chain[:2] if closed else chain
                segs = [(*_vec(a, b), a, b) for a, b, _, _ in run]

                def source_ids(start, size):
                    return sorted({edge[2] for edge in run[start:start + size]})

                turns: list[tuple[int, float]] = []
                for i in range(len(segs) - 1):
                    td = _turn_deg(segs[i][0], segs[i + 1][0])
                    turns.append((i, td))
                    if i >= len(chain):
                        continue
                    vertex = segs[i][3]
                    inspected[layer].add(vertex)
                    abs_td = abs(td)
                    if abs_td <= 100 and any(
                        reg["g"].distance(Point(vertex)) <= 0.02 for reg in reg_by_layer[layer]
                    ):
                        continue
                    if abs_td > 100.0:
                        # Interior angle < 80 deg: acute hairpin acid trap
                        add_finding(
                            net,
                            layer,
                            "ACUTE_JUNCTION",
                            "HIGH",
                            segs[i][3],
                            source_ids(i, 2),
                            f"acute intra-track bend {td:.1f}deg (interior {180.0 - abs_td:.1f}deg)",
                        )
                    elif abs_td > 50.0:
                        if _is_diag(segs[i][0]) and _is_diag(segs[i + 1][0]) and abs_td >= 75.0:
                            add_finding(
                                net,
                                layer,
                                "V_SPIKE",
                                "HIGH",
                                segs[i][3],
                                source_ids(i, 2),
                                f"sharp diagonal V-spike bend {td:.1f}deg",
                            )
                        elif not _bend_inside_smd_pad(net, layer, segs[i], segs[i + 1]):
                            add_finding(
                                net,
                                layer,
                                "BAD_CORNER",
                                "HIGH",
                                segs[i][3],
                                source_ids(i, 2),
                                f"bend {td:.1f}deg > 50deg",
                            )

                # Identify clean symmetric 45-deg diff-pair phase-tuning trapezoids
                # (two opposing 45-deg risers flanking a clean >=0.80 mm flat bridge).
                exempt_trapezoid_kinks: set[int] = set()
                if net in diff_pair_nets and len(turns) >= 4:
                    for k0 in range(len(turns) - 3):
                        i0, a0 = turns[k0]
                        i1_, a1_ = turns[k0 + 1]
                        i2_, a2_ = turns[k0 + 2]
                        i3_, a3_ = turns[k0 + 3]
                        if not (i1_ == i0 + 1 and i2_ == i1_ + 1 and i3_ == i2_ + 1):
                            continue
                        if run[i1_][3] or run[i2_][3] or run[i3_][3]:
                            continue
                        if not all(40.0 <= abs(ang) <= 50.0 for ang in (a0, a1_, a2_, a3_)):
                            continue
                        if not (a0 * a1_ < 0 and a1_ * a2_ > 0 and a2_ * a3_ < 0):
                            continue
                        u_lead = segs[i0][0]
                        u_flat = segs[i2_][0]
                        u_trail = segs[i3_ + 1][0]
                        if (u_lead[0] * u_trail[0] + u_lead[1] * u_trail[1]) < 0.995:
                            continue
                        if (u_lead[0] * u_flat[0] + u_lead[1] * u_flat[1]) < 0.995:
                            continue
                        l_rise = segs[i1_][1]
                        l_flat = segs[i2_][1]
                        l_fall = segs[i3_][1]
                        if l_flat < 0.80 - 1e-6:
                            continue
                        if not (l_rise < kink_lim and l_fall < kink_lim):
                            continue
                        if abs(l_rise - l_fall) > max(0.03, 0.10 * max(l_rise, l_fall)):
                            continue
                        bump_h = l_rise * math.sin(math.radians(abs(a0)))
                        if bump_h > 0.40:
                            continue
                        exempt_trapezoid_kinks.add(k0)
                        exempt_trapezoid_kinks.add(k0 + 2)

                for k in range(len(turns) - 1):
                    i1, a1 = turns[k]
                    i2, a2 = turns[k + 1]
                    if i2 == i1 + 1 and not run[i2][3]:
                        bl = segs[i2][1]
                        mid_xy = (
                            (segs[i2][2][0] + segs[i2][3][0]) / 2.0,
                            (segs[i2][2][1] + segs[i2][3][1]) / 2.0,
                        )
                        if a1 * a2 > 0 and abs(a1) > 35.0 and abs(a2) > 35.0:
                            if _is_diag(segs[i1][0]) and _is_diag(segs[i2 + 1][0]) and bl < vpeak_lim:
                                add_finding(
                                    net,
                                    layer,
                                    "V_SPIKE",
                                    "MED",
                                    mid_xy,
                                    source_ids(i1, 3),
                                    f"chamfered V/U-spike bridge={bl:.3f}mm (turns {a1:.0f},{a2:.0f})",
                                )
                            elif bl < short_seg_mm:
                                add_finding(
                                    net,
                                    layer,
                                    "FALSE_90_CAP",
                                    "HIGH",
                                    mid_xy,
                                    source_ids(i1, 3),
                                    f"false 90-deg cap bridge={bl:.3f}mm < {short_seg_mm:.3f}mm",
                                )
                        elif (
                            a1 * a2 < 0
                            and abs(a1) > 20.0
                            and abs(a2) > 20.0
                            and bl < kink_lim
                            and k not in exempt_trapezoid_kinks
                        ):
                            add_finding(
                                net,
                                layer,
                                "Z_KINK",
                                "MED",
                                mid_xy,
                                source_ids(i1, 3),
                                f"short Z-kink bridge={bl:.3f}mm (turns {a1:.0f},{a2:.0f})",
                            )

                if not closed and len(turns) >= 2:
                    if segs[0][1] < 0.8 and turns[0][1] * turns[1][1] > 0 and segs[1][1] < 0.4 and not run[1][3]:
                        add_finding(
                            net,
                            layer,
                            "END_HOOK",
                            "LOW",
                            segs[0][3],
                            source_ids(0, 3),
                            f"start hook seg0={segs[0][1]:.2f}mm seg1={segs[1][1]:.2f}mm",
                        )
                    if segs[-1][1] < 0.8 and turns[-1][1] * turns[-2][1] > 0 and segs[-2][1] < 0.4 and not run[-2][3]:
                        add_finding(
                            net,
                            layer,
                            "END_HOOK",
                            "LOW",
                            segs[-1][2],
                            source_ids(len(run) - 3, 3),
                            f"end hook seg-2={segs[-2][1]:.2f}mm seg-1={segs[-1][1]:.2f}mm",
                        )

        # ---- 2. Inter-segment junctions (ACUTE_JUNCTION + WIDTH_BULGE) ----
        for layer, slist in by_layer.items():
            craft_slist = [s for s in slist if not s.get("is_spoke")]
            if not craft_slist:
                continue
            junc_pts: list[tuple[float, float]] = []

            def _add_jpt(xy: tuple[float, float]) -> None:
                for jp in junc_pts:
                    if math.hypot(jp[0] - xy[0], jp[1] - xy[1]) < 0.015:
                        return
                junc_pts.append(xy)

            for s in craft_slist:
                _add_jpt(s["a"])
                _add_jpt(s["b"])

            # Spatial index for fast segment-segment crossings & interior T-touches
            ls_list = [s["ls"] for s in craft_slist]
            tree = STRtree(ls_list)
            for i, s1 in enumerate(craft_slist):
                for j_idx in tree.query(s1["ls"].buffer(0.01)):
                    j = int(j_idx)
                    if j <= i:
                        continue
                    inter = _seg_intersection(s1["ls"], craft_slist[j]["ls"])
                    if inter is not None:
                        _add_jpt(inter)

            layer_regs = reg_by_layer.get(layer, [])
            layer_pads = [p for p in net_pads[net] if layer in p["layers"]]

            for jp in junc_pts:
                # Collect incident rays: (ux, uy, tid, is_interior, w)
                dirs: list[tuple[float, float, str, bool, float]] = []
                for s in craft_slist:
                    da = math.hypot(s["a"][0] - jp[0], s["a"][1] - jp[1])
                    db = math.hypot(s["b"][0] - jp[0], s["b"][1] - jp[1])
                    u = s["u"]
                    if da < 0.015:
                        dirs.append((u[0], u[1], s["tid"], False, s["w"]))
                    elif db < 0.015:
                        dirs.append((-u[0], -u[1], s["tid"], False, s["w"]))
                    elif _pt_on_seg_interior(jp, s["a"], s["b"], tol=0.015):
                        dirs.append((u[0], u[1], s["tid"], True, s["w"]))
                        dirs.append((-u[0], -u[1], s["tid"], True, s["w"]))

                if len(dirs) < 2:
                    continue

                # Deduplicate near-identical ray directions (keeping widest width per ray)
                uniq_dirs: list[tuple[float, float, str, bool, float]] = []
                for d in dirs:
                    merged = False
                    for idx_q, q in enumerate(uniq_dirs):
                        if _ang_between((d[0], d[1]), (q[0], q[1])) < 3.0:
                            if d[4] > q[4]:
                                uniq_dirs[idx_q] = d
                            merged = True
                            break
                    if not merged:
                        uniq_dirs.append(d)

                # 2a. ACUTE_JUNCTION check
                if len(uniq_dirs) >= 3:
                    uniq_sorted = sorted(uniq_dirs, key=lambda d: math.atan2(d[1], d[0]))
                    min_ang = 360.0
                    for k in range(len(uniq_sorted)):
                        d1 = uniq_sorted[k]
                        d2 = uniq_sorted[(k + 1) % len(uniq_sorted)]
                        a1_rad = math.atan2(d1[1], d1[0])
                        a2_rad = math.atan2(d2[1], d2[0])
                        diff = math.degrees((a2_rad - a1_rad) % (2.0 * math.pi))
                        if diff < min_ang:
                            min_ang = diff
                    if min_ang < 80.0:
                        vp = _on_via_or_pad(net, layer, jp)
                        sev = "HIGH" if vp is None else "MED"
                        loc_tag = "open-copper" if vp is None else f"on-{vp[0]}({vp[1]})"
                        tids = sorted({d[2] for d in dirs})
                        add_finding(
                            net,
                            layer,
                            "ACUTE_JUNCTION",
                            sev,
                            jp,
                            tids,
                            f"{len(uniq_sorted)}-way junction min_angle={min_ang:.1f}deg ({loc_tag})",
                        )
                    elif len(uniq_sorted) == 3 and not is_power_or_gnd_net(net):
                        max_pair_ang = max(
                            _ang_between(
                                (uniq_sorted[a][0], uniq_sorted[a][1]),
                                (uniq_sorted[b][0], uniq_sorted[b][1]),
                            )
                            for a in range(3)
                            for b in range(a + 1, 3)
                        )
                        if max_pair_ang < 174.0:
                            vp = _on_via_or_pad(net, layer, jp)
                            covered_reg = any(
                                rg["g"].buffer(0.02).contains(Point(jp)) for rg in layer_regs
                            )
                            if vp is None and not covered_reg:
                                tids = sorted({d[2] for d in dirs})
                                add_finding(
                                    net,
                                    layer,
                                    "NON_ORTHO_TEE",
                                    "LOW",
                                    jp,
                                    tids,
                                    f"3-way non-orthogonal signal fork min_angle={min_ang:.1f}deg "
                                    f"without collinear trunk (open-copper)",
                                )
                elif len(uniq_dirs) == 2:
                    tids = sorted({d[2] for d in dirs})
                    if jp not in inspected[layer] and len(dirs) >= 2:
                        ang = _ang_between(
                            (uniq_dirs[0][0], uniq_dirs[0][1]),
                            (uniq_dirs[1][0], uniq_dirs[1][1]),
                        )
                        if ang < 80.0:
                            vp = _on_via_or_pad(net, layer, jp)
                            sev = "HIGH" if vp is None else "MED"
                            loc_tag = "open-copper" if vp is None else f"on-{vp[0]}({vp[1]})"
                            add_finding(
                                net,
                                layer,
                                "ACUTE_JUNCTION",
                                sev,
                                jp,
                                tids,
                                f"cross-track acute join angle={ang:.1f}deg ({loc_tag})",
                            )
                        elif 80.0 <= ang <= 125.0:
                            vp = _on_via_or_pad(net, layer, jp)
                            covered_reg = any(
                                rg["g"].buffer(0.02).contains(Point(jp)) for rg in layer_regs
                            )
                            if vp is None and not covered_reg:
                                u0 = (uniq_dirs[0][0], uniq_dirs[0][1])
                                u1 = (uniq_dirs[1][0], uniq_dirs[1][1])
                                if _is_diag(u0) and _is_diag(u1) and ang <= 105.0:
                                    add_finding(
                                        net,
                                        layer,
                                        "V_SPIKE",
                                        "HIGH",
                                        jp,
                                        tids,
                                        f"cross-track sharp diagonal V-spike interior={ang:.1f}deg (open-copper)",
                                    )
                                else:
                                    add_finding(
                                        net,
                                        layer,
                                        "BAD_CORNER",
                                        "HIGH",
                                        jp,
                                        tids,
                                        f"cross-track {180.0 - ang:.1f}deg bend (interior {ang:.1f}deg, open-copper)",
                                    )

                # 2b. WIDTH_BULGE check: wide track end-cap exposed against a much narrower track
                widths = [d[4] for d in dirs if d[4] > 1e-6]
                if len(widths) >= 2:
                    w_big = max(widths)
                    w_small = min(widths)
                    if w_small > 1e-6 and (w_big / w_small) >= bulge_ratio:
                        # Identify wide rays that TERMINATE at jp (not interior pass-through)
                        wide_ends = [
                            d for d in dirs if not d[3] and d[4] >= w_big * 0.99
                        ]
                        exposed_cap = False
                        for we in wide_ends:
                            # If continued collinearly by another wide segment, cap is buried
                            continued_wide = any(
                                (other is not we)
                                and other[4] >= w_big * 0.95
                                and _ang_between((we[0], we[1]), (other[0], other[1])) >= 175.0
                                for other in dirs
                            )
                            if not continued_wide:
                                exposed_cap = True
                                break

                        if exposed_cap:
                            pt_jp = Point(jp)
                            covered_by_region = any(
                                rg["g"].buffer(0.02).contains(pt_jp) for rg in layer_regs
                            )
                            cap_disc = pt_jp.buffer(max(w_big / 2.0 - 0.01, 0.01), quad_segs=12)
                            swallowed_by_pad = any(
                                p["g"].buffer(0.01).contains(cap_disc) for p in layer_pads
                            )
                            if not covered_by_region and not swallowed_by_pad:
                                tids = sorted({d[2] for d in dirs})
                                add_finding(
                                    net,
                                    layer,
                                    "WIDTH_BULGE",
                                    "MED",
                                    jp,
                                    tids,
                                    f"width jump {w_big:.3f}mm -> {w_small:.3f}mm "
                                    f"(ratio={w_big / w_small:.2f} >= {bulge_ratio:.2f}) without taper region",
                                )

            # 2c. PAD_ACUTE_NOTCH check: oblique track entering rectangular/polygon SMD pad edge
            # forming an exposed <75 deg concave copper acid-trap wedge on merged copper
            for p in layer_pads:
                if p["th"]:
                    continue
                pshape = str(p.get("shape") or "").lower()
                if pshape in {"circle", "round", "oval", "ellipse"}:
                    continue
                pad_g = p["g"]
                pad_rot = float(p.get("arot", 0.0))
                pad_touch_box = pad_g.buffer(0.015)
                pad_contain_box = pad_g.buffer(0.02)
                oblique_segs: list[dict[str, Any]] = []
                for s in craft_slist:
                    if not pad_touch_box.intersects(s["ls"]):
                        continue
                    if pad_contain_box.contains(s["ls"]):
                        continue
                    seg_ang = math.degrees(math.atan2(s["u"][1], s["u"][0]))
                    rel_mod = abs((seg_ang - pad_rot) % 90.0)
                    if 12.0 <= rel_mod <= 78.0:
                        oblique_segs.append(s)
                if not oblique_segs:
                    continue

                clip_env = pad_g.buffer(0.65, quad_segs=12)
                cu_parts: list[Any] = [pad_g]
                oblique_bufs: list[Any] = []
                oblique_ids = {id(s) for s in oblique_segs}
                for s in slist:
                    if clip_env.intersects(s["ls"]):
                        tb = s["ls"].buffer(
                            max(float(s["w"]) * 0.5, 0.02),
                            cap_style=1,
                            join_style=1,
                            quad_segs=12,
                        )
                        cu_parts.append(tb)
                        if id(s) in oblique_ids:
                            oblique_bufs.append(tb)
                for rg in layer_regs:
                    if clip_env.intersects(rg["g"]):
                        cu_parts.append(rg["g"])
                for v in net_vias[net]:
                    if layer not in via_span(v, layers_all):
                        continue
                    vpt_loc = Point(v["x"], v["y"])
                    if clip_env.intersects(vpt_loc):
                        cu_parts.append(vpt_loc.buffer(max(v["d"], 1e-4) * 0.5, quad_segs=12))
                for op in layer_pads:
                    if op is not p and clip_env.intersects(op["g"]):
                        cu_parts.append(op["g"])

                merged_cu = unary_union(cu_parts).intersection(clip_env)
                if merged_cu.is_empty:
                    continue
                merged_cu = merged_cu.simplify(0.0025, preserve_topology=True)
                polys = (
                    [merged_cu]
                    if merged_cu.geom_type == "Polygon"
                    else [g for g in getattr(merged_cu, "geoms", ()) if g.geom_type == "Polygon"]
                )
                pad_bnd = pad_g.boundary
                clip_bnd = clip_env.boundary
                best_notch: tuple[float, tuple[float, float]] | None = None
                for poly_raw in polys:
                    if poly_raw.is_empty:
                        continue
                    poly_ccw = orient(poly_raw, sign=1.0)
                    rings = [poly_ccw.exterior, *poly_ccw.interiors]
                    for ring in rings:
                        rcoords = list(ring.coords)[:-1]
                        rn = len(rcoords)
                        if rn < 3:
                            continue
                        for vi_idx in range(rn):
                            p_curr = (float(rcoords[vi_idx][0]), float(rcoords[vi_idx][1]))
                            pt_c = Point(p_curr)
                            if pad_bnd.distance(pt_c) > 0.025:
                                continue
                            if clip_bnd.distance(pt_c) < 0.03:
                                continue
                            if not any(ob.boundary.distance(pt_c) <= 0.025 for ob in oblique_bufs):
                                continue
                            p_prev = (
                                float(rcoords[(vi_idx - 1) % rn][0]),
                                float(rcoords[(vi_idx - 1) % rn][1]),
                            )
                            p_next = (
                                float(rcoords[(vi_idx + 1) % rn][0]),
                                float(rcoords[(vi_idx + 1) % rn][1]),
                            )
                            e1, len1 = _vec(p_curr, p_prev)
                            e2, len2 = _vec(p_curr, p_next)
                            if len1 < 0.04 or len2 < 0.04:
                                continue
                            vin_x, vin_y = p_curr[0] - p_prev[0], p_curr[1] - p_prev[1]
                            vout_x, vout_y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
                            if (vin_x * vout_y - vin_y * vout_x) >= -1e-9:
                                continue
                            air_ang = _ang_between(e1, e2)
                            if 10.0 <= air_ang < 75.0:
                                if best_notch is None or air_ang < best_notch[0]:
                                    best_notch = (air_ang, p_curr)

                if best_notch is not None:
                    ob_tids = sorted({s["tid"] for s in oblique_segs})
                    add_finding(
                        net,
                        layer,
                        "PAD_ACUTE_NOTCH",
                        "MED",
                        best_notch[1],
                        [p["id"], *ob_tids],
                        f"oblique track forms {best_notch[0]:.1f}deg concave copper acid-trap notch "
                        f"against {p['id']} pad edge",
                    )

        # ---- 3. NIBBLING_VIA / POWER_PAD_EDGE_VIA check ----
        # Distinguish large thermal/power pads (or power-plane-submerged wide pads)
        # from fine-pitch/regular signal SMD pads where pad-in-via/nibbling risks
        # solder wicking without POFV/VIPPO.
        for v in net_vias[net]:
            vx, vy, vr = v["x"], v["y"], max(v["d"], 1e-4) / 2.0
            vpt = Point(vx, vy)
            vg = vpt.buffer(vr, quad_segs=16)
            for p in net_pads[net]:
                if p["th"]:
                    continue
                if not vg.intersects(p["g"]):
                    continue
                inter_area = vg.intersection(p["g"]).area
                if inter_area <= 1e-4:
                    continue
                dc = math.hypot(vx - p["c"][0], vy - p["c"][1])
                ov_ratio = inter_area / max(vg.area, 1e-9)
                pad_layer = next(iter(p["layers"])) if len(p["layers"]) == 1 else "MULTI"
                pw = float(p.get("w", 0.0))
                ph = float(p.get("h", 0.0))
                pmin = min(pw, ph)
                pmax = max(pw, ph)
                parea = pw * ph
                pad_a = max(float(p["g"].area), 1e-9)
                comp_d = comps_meta.get(p["ref"]) or {}
                pkg = str(comp_d.get("pkg") or comp_d.get("footprint") or "")
                hr = max(float(v.get("h", 0.0)), 0.0) / 2.0
                drill_in_pad = (hr > 1e-4) and p["g"].buffer(0.015).contains(
                    vpt.buffer(hr, quad_segs=16)
                )
                in_pad_clean = p["g"].buffer(0.015).contains(vg)
                pofv_exempt = _is_pofv_exempt_pad(
                    p,
                    pkg,
                    allow_pofv,
                    pofv_set,
                    gnd_subpad_arrays=gnd_subpad_arrays,
                )
                is_discrete_small_passive = (parea < 2.5) and (
                    bool(pkg and _DISCRETE_PASSIVE_PKG_RE.search(pkg))
                    or bool(_DISCRETE_PASSIVE_REF_RE.match(str(p.get("ref") or "")))
                )
                is_large_power_pad = (
                    (parea >= 2.5)
                    or (pmin >= 2.0)
                    or pofv_exempt
                )
                if in_pad_clean or dc <= 0.025:
                    if pofv_exempt:
                        continue
                    add_finding(
                        net,
                        pad_layer,
                        "VIA_IN_PAD_NON_POFV",
                        "HIGH",
                        (vx, vy),
                        [v["id"], p["id"]],
                        (
                            f"non-POFV via-in-pad on {p['id']} ({pkg or 'SMD'}, "
                            f"{pw:.2f}x{ph:.2f}mm, dc={dc:.3f}mm, drill={v['h']:.2f}mm, "
                            f"overlap={ov_ratio:.0%}); route short exit stub before dropping via "
                            f"or pass --allow-pofv / --pofv-pads"
                        ),
                    )
                    continue
                if drill_in_pad and ov_ratio >= 0.85:
                    if pofv_exempt:
                        continue
                    if not is_large_power_pad:
                        add_finding(
                            net,
                            pad_layer,
                            "VIA_IN_PAD_NON_POFV",
                            "HIGH",
                            (vx, vy),
                            [v["id"], p["id"]],
                            (
                                f"non-POFV drill-in-pad via on {p['id']} ({pkg or 'SMD'}, "
                                f"{pw:.2f}x{ph:.2f}mm, dc={dc:.3f}mm, drill={v['h']:.2f}mm, "
                                f"overlap={ov_ratio:.0%}); route short exit stub before dropping via "
                                f"or pass --allow-pofv / --pofv-pads"
                            ),
                        )
                        continue
                # Restrict POWER_PAD_EDGE_VIA relaxation to genuine large power/thermal/EP
                # pads (>= 2.5 mm^2, min>=2.0 mm, POFV-exempt EP/BGA/shield, or non-passive
                # >= 2.0 mm^2 pour-submerged tabs) so standard discrete 2-pin SMD passives
                # (0201/0402/0603/0805/SOD-123) never silently downgrade to INFO.
                pad_regs = [rg for lay_r in p["layers"] for rg in reg_by_layer.get(lay_r, [])]
                in_power_pour = False
                is_pour_eligible_pad = (
                    (not is_discrete_small_passive)
                    and (pad_a >= 2.0 or (pmin >= 1.2 and pmax >= 1.2))
                )
                if is_pour_eligible_pad and pad_regs:
                    in_power_pour = any(
                        rg["g"].area >= 2.0 * pad_a
                        and rg["g"].intersection(p["g"]).area >= 0.70 * pad_a
                        and rg["g"].buffer(0.01).contains(vpt)
                        for rg in pad_regs
                    )
                is_power_thermal_pad = is_large_power_pad or in_power_pour
                if is_power_thermal_pad:
                    add_finding(
                        net,
                        pad_layer,
                        "POWER_PAD_EDGE_VIA",
                        "INFO",
                        (vx, vy),
                        [v["id"], p["id"]],
                        f"power/thermal pad edge via on {p['id']} ({pw:.2f}x{ph:.2f}mm, dc={dc:.3f}mm, overlap={ov_ratio:.0%})",
                    )
                else:
                    add_finding(
                        net,
                        pad_layer,
                        "NIBBLING_VIA",
                        "HIGH",
                        (vx, vy),
                        [v["id"], p["id"]],
                        f"fine-pitch/SMD pad-in-via nibbles {p['id']} edge ({pw:.2f}x{ph:.2f}mm, dc={dc:.3f}mm, overlap={ov_ratio:.0%})",
                    )

        # ---- 4. ASYMMETRIC_DUAL_VIA check (dual/multi-via clusters) ----
        vlist = net_vias[net]
        if len(vlist) >= 2:
            used_v: set[int] = set()
            clusters: list[list[int]] = []
            for i in range(len(vlist)):
                if i in used_v:
                    continue
                cl = [i]
                used_v.add(i)
                queue = [i]
                while queue:
                    u_idx = queue.pop()
                    hu = float(vlist[u_idx].get("h", 0.0))
                    for j in range(len(vlist)):
                        if j not in used_v:
                            hj = float(vlist[j].get("h", 0.0))
                            if abs(hu - hj) > 0.06 + 1e-6:
                                continue
                            dist_v = math.hypot(
                                vlist[u_idx]["x"] - vlist[j]["x"],
                                vlist[u_idx]["y"] - vlist[j]["y"],
                            )
                            # Keep co-located dual/multi-via clusters (<0.75 mm) separate
                            # from independent >=0.80 mm-pitch BGA dog-bone fanout vias.
                            if dist_v < 0.75:
                                used_v.add(j)
                                cl.append(j)
                                queue.append(j)
                if len(cl) >= 2:
                    clusters.append(cl)

            for cl in clusters:
                v_ids = [vlist[i]["id"] for i in cl]
                v_pts = [(vlist[i]["x"], vlist[i]["y"]) for i in cl]
                mid_xy = (
                    sum(p[0] for p in v_pts) / len(v_pts),
                    sum(p[1] for p in v_pts) / len(v_pts),
                )

                # Count layers where ALL cluster vias share the SAME solid copper region
                # (parallel power/ground plane or single-layer power-island stitching).
                shared_same_region_layers = 0
                max_shared_region_area = 0.0
                for lay in layers_all:
                    lay_regs = reg_by_layer.get(lay, [])
                    shared_areas = [
                        rg["g"].area
                        for rg in lay_regs
                        if all(
                            rg["g"].buffer(0.01).contains(Point(vlist[vi]["x"], vlist[vi]["y"]))
                            for vi in cl
                        )
                    ]
                    if shared_areas:
                        shared_same_region_layers += 1
                        max_shared_region_area = max(max_shared_region_area, max(shared_areas))

                # 4a. Partial layer connectivity across cluster vias
                partial_flagged = False
                power_array_tap = False
                active_layers: list[str] = []
                for lay in layers_all:
                    lay_segs = by_layer.get(lay, [])
                    lay_regs = reg_by_layer.get(lay, [])
                    hits: list[int] = []
                    for vi in cl:
                        pt = Point(vlist[vi]["x"], vlist[vi]["y"])
                        has_t = any(s["ls"].distance(pt) < 0.02 for s in lay_segs)
                        has_p = any(
                            lay in p["layers"] and p["g"].buffer(0.01).contains(pt)
                            for p in net_pads[net]
                        )
                        has_r = any(rg["g"].buffer(0.01).contains(pt) for rg in lay_regs)
                        if has_t or has_p or has_r:
                            hits.append(vi)
                    if hits:
                        active_layers.append(lay)
                        if len(hits) < len(cl):
                            # Ignore single-via branch taps on parallel plane stitching arrays
                            # or valid single-layer power/ground islands tying all cluster vias.
                            any_in_reg_on_lay = any(
                                any(rg["g"].buffer(0.01).contains(Point(vlist[vi]["x"], vlist[vi]["y"])) for rg in lay_regs)
                                for vi in hits
                            )
                            is_shared_island_tap = (
                                shared_same_region_layers >= 2
                                or (shared_same_region_layers >= 1 and is_power_or_gnd_net(net))
                            )
                            if is_shared_island_tap and not any_in_reg_on_lay:
                                power_array_tap = True
                                continue
                            partial_flagged = True
                            add_finding(
                                net,
                                lay,
                                "ASYMMETRIC_DUAL_VIA",
                                "HIGH",
                                mid_xy,
                                v_ids,
                                f"dual/multi-via cluster only {len(hits)}/{len(cl)} vias connected on {lay}",
                            )

                # 4b. Geometric one-sided hang-off relative to incoming trunk or pad.
                # Skip independent GND/plane stitching, thermal, and decoupling vias
                # sitting inside a shared continuous board-wide plane (area >= 10 mm^2
                # on GND nets, or shared across >= 2 layers on GND/power plane nets),
                # while keeping Section 4a and single-layer non-GND power/signal checks active.
                is_gnd_plane = is_gnd_plane_net(net)
                in_shared_continuous_plane = (
                    (is_gnd_plane and (shared_same_region_layers >= 2 or max_shared_region_area >= 10.0))
                    or (is_power_or_gnd_net(net) and shared_same_region_layers >= 2)
                )
                if not partial_flagged and not power_array_tap and not in_shared_continuous_plane and len(cl) == 2:
                    p0, p1 = v_pts[0], v_pts[1]
                    # Only treat two close vias as a redundant parallel dual-via transition
                    # when they share the same layer span and remain in the same same-layer
                    # connected copper component on every active layer (so distinct bridge vs
                    # launch vias sharing only one stub layer are not falsely clustered).
                    span0 = tuple(via_span(vlist[cl[0]], layers_all))
                    span1 = tuple(via_span(vlist[cl[1]], layers_all))
                    is_parallel_cluster = span0 == span1
                    if is_parallel_cluster:
                        pt0, pt1 = Point(p0), Point(p1)
                        net_pds = net_pads[net]
                        for lay in active_layers:
                            c_geoms = [s["ls"].buffer(0.02, quad_segs=4) for s in by_layer.get(lay, [])]
                            c_geoms.extend(rg["g"].buffer(0.01) for rg in reg_by_layer.get(lay, []))
                            c_geoms.extend(pd["g"].buffer(0.01) for pd in net_pds if lay in pd["layers"])
                            if not c_geoms:
                                is_parallel_cluster = False
                                break
                            c_tree = STRtree(c_geoms)
                            start = [int(i) for i in c_tree.query(pt0) if c_geoms[int(i)].contains(pt0)]
                            goal = {int(i) for i in c_tree.query(pt1) if c_geoms[int(i)].contains(pt1)}
                            if not start or not goal:
                                is_parallel_cluster = False
                                break
                            if set(start) & goal:
                                continue
                            seen_g = set(start)
                            bfs = list(start)
                            reached = False
                            while bfs and not reached:
                                cur = bfs.pop()
                                gc = c_geoms[cur]
                                for nb in c_tree.query(gc):
                                    nbi = int(nb)
                                    if nbi in seen_g:
                                        continue
                                    if gc.intersects(c_geoms[nbi]):
                                        if nbi in goal:
                                            reached = True
                                            break
                                        seen_g.add(nbi)
                                        bfs.append(nbi)
                            if not reached:
                                is_parallel_cluster = False
                                break
                    reported_asym = not is_parallel_cluster
                    for lay in active_layers:
                        if reported_asym:
                            break
                        lay_regs = reg_by_layer.get(lay, [])
                        # Check external trunk segments touching either via (excluding bridge between p0 and p1)
                        for s in by_layer.get(lay, []):
                            if s["len"] < 0.10:
                                continue
                            # Skip segment that directly connects p0 <-> p1
                            d_a0 = math.hypot(s["a"][0] - p0[0], s["a"][1] - p0[1])
                            d_b0 = math.hypot(s["b"][0] - p0[0], s["b"][1] - p0[1])
                            d_a1 = math.hypot(s["a"][0] - p1[0], s["a"][1] - p1[1])
                            d_b1 = math.hypot(s["b"][0] - p1[0], s["b"][1] - p1[1])
                            if (d_a0 < 0.03 and d_b1 < 0.03) or (d_a1 < 0.03 and d_b0 < 0.03):
                                continue
                            if min(d_a0, d_b0, d_a1, d_b1) > 0.03:
                                continue

                            dp0 = _signed_perp_dist(p0, s["a"], s["u"])
                            dp1 = _signed_perp_dist(p1, s["a"], s["u"])
                            if min(abs(dp0), abs(dp1)) <= 0.05 and max(abs(dp0), abs(dp1)) >= 0.15:
                                # Check if a symmetric solid region centered on trunk covers both
                                sym_reg = False
                                for rg in lay_regs:
                                    if rg["g"].buffer(0.01).contains(Point(p0)) and rg["g"].buffer(0.01).contains(Point(p1)):
                                        rc = rg["g"].centroid
                                        if abs(_signed_perp_dist((rc.x, rc.y), s["a"], s["u"])) <= 0.06:
                                            sym_reg = True
                                            break
                                if not sym_reg:
                                    add_finding(
                                        net,
                                        lay,
                                        "ASYMMETRIC_DUAL_VIA",
                                        "MED",
                                        mid_xy,
                                        v_ids + [s["tid"]],
                                        f"dual vias hang off one side of trunk {s['tid']} "
                                        f"(perp offsets {dp0:+.3f}mm, {dp1:+.3f}mm)",
                                    )
                                    reported_asym = True
                                    break

                    if not reported_asym:
                        # Check one via centered on pad while partner hangs outside one side
                        for p in net_pads[net]:
                            d0 = math.hypot(p0[0] - p["c"][0], p0[1] - p["c"][1])
                            d1 = math.hypot(p1[0] - p["c"][0], p1[1] - p["c"][1])
                            if min(d0, d1) <= 0.05 and max(d0, d1) >= 0.15:
                                in0 = p["g"].buffer(0.01).contains(Point(p0))
                                in1 = p["g"].buffer(0.01).contains(Point(p1))
                                if in0 != in1:
                                    pad_lay = next(iter(p["layers"])) if len(p["layers"]) == 1 else "MULTI"
                                    add_finding(
                                        net,
                                        pad_lay,
                                        "ASYMMETRIC_DUAL_VIA",
                                        "MED",
                                        mid_xy,
                                        v_ids + [p["id"]],
                                        f"dual vias asymmetric around pad {p['id']} "
                                        f"(center dists {d0:.3f}mm, {d1:.3f}mm)",
                                    )
                                    break

        # ---- 4c. ECCENTRIC_VIA_LANDING advisory check ----
        # Flag a via landed on a layer exclusively by off-center track/arc geometry
        # (no covering same-net pad/region, and no touching track/arc covering the
        # via center or passing within the drill radius — or explicit threshold).
        if net_vias[net] and (eccentric_via_min_mm is None or eccentric_via_min_mm > 0.0):
            ecc_prims_by_lay: dict[str, list[tuple[str, str, float, LineString, tuple[float, float, float, float]]]] = (
                collections.defaultdict(list)
            )
            for t in net_tracks[net]:
                if str(t.get("kind") or "") == "thermal_spoke":
                    continue
                tlay = t["layer"]
                tw = float(t.get("w", 0.0))
                tid = t["id"]
                segs_spec = t.get("segs")
                if segs_spec:
                    for sg in segs_spec:
                        if sg and sg[0] == "L" and len(sg) >= 5:
                            ls_e = LineString([(float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4]))])
                            ecc_prims_by_lay[tlay].append(("track", tid, tw, ls_e, ls_e.bounds))
                else:
                    pts_e = t.get("pts") or []
                    if len(pts_e) >= 2:
                        ls_e = LineString(pts_e)
                        ecc_prims_by_lay[tlay].append(("track", tid, tw, ls_e, ls_e.bounds))
            for arc in net_arcs[net]:
                alay = str(arc.get("layer") or "")
                if not alay or "cx" not in arc:
                    continue
                ap_e = arc_polyline(
                    float(arc["cx"]), float(arc["cy"]), float(arc["r"]), float(arc["sa"]), float(arc["ea"]), steps_per_90=16
                )
                if len(ap_e) >= 2:
                    ls_e = LineString(ap_e)
                    ecc_prims_by_lay[alay].append(("arc", str(arc.get("id") or "arc"), float(arc.get("w", 0.0)), ls_e, ls_e.bounds))

            for v in net_vias[net]:
                vx, vy = float(v["x"]), float(v["y"])
                pad_r = max(float(v.get("d", 0.30)), 0.0) * 0.5
                drill_r = max(float(v.get("h", 0.15)), 0.0) * 0.5
                vpt = Point(vx, vy)
                for lay in via_span(v, layers_all):
                    cands_e = ecc_prims_by_lay.get(lay)
                    if not cands_e:
                        continue
                    if any(lay in p["layers"] and p["g"].buffer(0.01).contains(vpt) for p in net_pads[net]):
                        continue
                    if any(rg["g"].buffer(0.01).contains(vpt) for rg in reg_by_layer.get(lay, ())):
                        continue
                    best_touch: tuple[float, float, str, str] | None = None
                    valid_landed = False
                    for skind, sid, tw, ls_e, eb in cands_e:
                        tol_e = pad_r + tw * 0.5 + 0.02
                        if vx < eb[0] - tol_e or vx > eb[2] + tol_e or vy < eb[1] - tol_e or vy > eb[3] + tol_e:
                            continue
                        d_cl = float(ls_e.distance(vpt))
                        if d_cl > pad_r + tw * 0.5 + 1e-4:
                            continue
                        if eccentric_via_min_mm is None:
                            if d_cl <= max(drill_r, tw * 0.5) + 1e-4:
                                valid_landed = True
                                break
                        else:
                            if d_cl <= eccentric_via_min_mm + 1e-4 or (
                                tw >= max(2.0 * pad_r, 0.50) and d_cl <= tw * 0.5 + 1e-4
                            ):
                                valid_landed = True
                                break
                        if best_touch is None or d_cl < best_touch[0]:
                            best_touch = (d_cl, tw, sid, skind)
                    if not valid_landed and best_touch is not None:
                        d_cl, tw, sid, skind = best_touch
                        drill_margin = drill_r - d_cl
                        add_finding(
                            net,
                            lay,
                            "ECCENTRIC_VIA_LANDING",
                            "INFO",
                            (vx, vy),
                            [v["id"], sid],
                            (
                                f"eccentric {skind} {sid} (w={tw:.3f}mm) touches via {v['id']} pad edge "
                                f"at {d_cl:.4f}mm offset (drill_r={drill_r:.4f}mm, drill_margin={drill_margin:+.4f}mm)"
                            ),
                        )
                        findings[-1].update(
                            offset_mm=round(d_cl, 4),
                            drill_r_mm=round(drill_r, 4),
                            pad_r_mm=round(pad_r, 4),
                            drill_edge_margin_mm=round(drill_margin, 4),
                            trace_width_mm=round(tw, 4),
                            source_kind=skind,
                        )

        # ---- 5. DEAD_COPPER_ISLAND & inner POWER_PLANE_FRAGMENTED ----
        inner_layers = set(layers_all[1:-1]) if len(layers_all) > 2 else set()
        is_gnd_net = bool(_GND_PLANE_NET_RE.match(net.strip()))
        is_pwr_non_gnd = is_power_or_gnd_net(net) and not is_gnd_net
        reg_contact_tol = 0.015
        for lay in sorted(reg_by_layer):
            lay_regs = reg_by_layer[lay]
            if not lay_regs:
                continue
            valid_regs = [rg for rg in lay_regs if not rg["g"].is_empty and float(rg["g"].area) > 1e-4]
            if not valid_regs:
                continue
            u_lay = unary_union([rg["g"] for rg in valid_regs])
            raw_parts = list(u_lay.geoms) if hasattr(u_lay, "geoms") else [u_lay]
            parts = [pt for pt in raw_parts if pt.geom_type in ("Polygon",) and float(pt.area) > 1e-3]
            if not parts:
                continue

            # Prebuild copper contact geometries for this (net, layer)
            c_geoms: list[Any] = []
            for p in net_pads[net]:
                if lay in p["layers"]:
                    c_geoms.append(p["g"])
            for v in net_vias[net]:
                if lay in via_span(v, layers_all):
                    c_geoms.append(Point(v["x"], v["y"]).buffer(max(float(v.get("d", 0.30)) * 0.5, 0.05), quad_segs=8))
            for s in by_layer.get(lay, []):
                c_geoms.append(s["ls"].buffer(max(float(s.get("w", 0.0)) * 0.5, 0.005), quad_segs=4))
            for arc in net_arcs[net]:
                if arc.get("layer") == lay and "cx" in arc:
                    apts = arc_polyline(arc["cx"], arc["cy"], arc["r"], arc["sa"], arc["ea"])
                    if len(apts) >= 2:
                        c_geoms.append(LineString(apts).buffer(max(float(arc.get("w", 0.0)) * 0.5, 0.005), quad_segs=4))
            c_tree = STRtree(c_geoms) if c_geoms else None

            for part in parts:
                pb = part.buffer(reg_contact_tol)
                contacted = False
                if c_tree is not None:
                    for ci in c_tree.query(pb):
                        if pb.intersects(c_geoms[int(ci)]):
                            contacted = True
                            break
                if not contacted:
                    island_rids = sorted(
                        rg["id"] for rg in valid_regs if pb.intersects(rg["g"])
                    )
                    rp = part.representative_point()
                    sev = "MED" if is_gnd_net else "HIGH"
                    add_finding(
                        net,
                        lay,
                        "DEAD_COPPER_ISLAND",
                        sev,
                        (rp.x, rp.y),
                        island_rids,
                        f"floating copper island ({float(part.area):.2f} mm2) with zero pad/via/track contact on {lay}",
                    )
                    findings[-1]["area_mm2"] = round(float(part.area), 4)

            if is_pwr_non_gnd and lay in inner_layers and len(parts) >= 2:
                parts_sorted = sorted(parts, key=lambda g: float(g.area), reverse=True)
                min_gap = math.inf
                for pi in range(len(parts_sorted)):
                    for pj in range(pi + 1, len(parts_sorted)):
                        gd = float(parts_sorted[pi].distance(parts_sorted[pj]))
                        if gd < min_gap:
                            min_gap = gd
                areas = [round(float(g.area), 2) for g in parts_sorted]
                areas_s = ",".join(f"{a:.2f}" for a in areas[:6])
                if len(areas) > 6:
                    areas_s += ",..."
                rp0 = parts_sorted[0].representative_point()
                add_finding(
                    net,
                    lay,
                    "POWER_PLANE_FRAGMENTED",
                    "INFO",
                    (rp0.x, rp0.y),
                    sorted(rg["id"] for rg in valid_regs),
                    (
                        f"inner power plane {net} on {lay} split into {len(parts_sorted)} "
                        f"disconnected islands (areas=[{areas_s}] mm2, min_gap={min_gap:.3f}mm)"
                    ),
                )
                findings[-1].update(
                    island_count=len(parts_sorted),
                    areas_mm2=areas,
                    min_gap_mm=round(min_gap, 4) if math.isfinite(min_gap) else None,
                )

    summary = dict(sorted(collections.Counter(f["kind"] for f in findings).items()))
    defect_findings = [f for f in findings if f.get("severity") != "INFO"]
    defect_summary = dict(sorted(collections.Counter(f["kind"] for f in defect_findings).items()))
    return {
        "summary": summary,
        "skip_nets": sorted(skip),
        "gnd_included": gnd_included_flag,
        "duplicate_overlap_mm": round(overlap_mm, 9),
        "via_contacts": via_contacts,
        "unrouted_pad_findings": pending_pad_contacts,
        "dead_end_via_count": sum(
            row["layer_count"] < 2 and not row["exemption"] for row in via_contacts
        ),
        "defect_summary": defect_summary,
        "findings": findings,
        "total": len(findings),
        "defect_total": len(defect_findings),
        "info_total": len(findings) - len(defect_findings),
    }


def _render_single_tile(
    idx: int,
    net: str,
    *,
    tile_px: int,
    outline: list[tuple[float, float]],
    cutouts: list[list[tuple[float, float]]],
    all_pads: list[dict[str, Any]],
    all_tracks: list[dict[str, Any]],
    net_tracks: list[dict[str, Any]],
    net_arcs: list[dict[str, Any]],
    net_vias: list[dict[str, Any]],
    net_regions: list[dict[str, Any]],
    net_pads: list[dict[str, Any]],
    net_findings: list[dict[str, Any]],
    layer_order: list[str],
) -> Image.Image:
    """Render one net's zoomed highlight tile."""
    tw = max(160, int(tile_px))
    th = max(160, int(tile_px))
    hdr = max(22, min(32, tw // 12))
    img = Image.new("RGB", (tw, th), (14, 17, 24))
    dr = ImageDraw.Draw(img)

    xs: list[float] = []
    ys: list[float] = []
    for t in net_tracks:
        for x, y in t["pts"]:
            xs.append(x)
            ys.append(y)
    for a in net_arcs:
        for x, y in arc_polyline(a["cx"], a["cy"], a["r"], a["sa"], a["ea"]):
            xs.append(x)
            ys.append(y)
    for v in net_vias:
        xs.append(v["x"])
        ys.append(v["y"])
    for reg in net_regions:
        for x, y in reg["pts"]:
            xs.append(x)
            ys.append(y)
    for p in net_pads:
        b = p["g"].bounds
        xs.extend([b[0], b[2]])
        ys.extend([b[1], b[3]])

    if not xs:
        if outline:
            xs = [p[0] for p in outline]
            ys = [p[1] for p in outline]
        else:
            xs, ys = [-5.0, 5.0], [-5.0, 5.0]

    span = max(max(xs) - min(xs), max(ys) - min(ys), 2.0)
    margin = max(0.8, 0.14 * span)
    x0, x1 = min(xs) - margin, max(xs) + margin
    y0, y1 = min(ys) - margin, max(ys) + margin
    sc = min((tw - 18) / max(0.5, x1 - x0), (th - hdr - 16) / max(0.5, y1 - y0))
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0

    def to_px(x: float, y: float) -> tuple[float, float]:
        return (tw / 2.0 + (x - cx) * sc, hdr + (th - hdr) / 2.0 - (y - cy) * sc)

    # 1. Board outline & cutouts (dimmed context)
    if len(outline) >= 3:
        ol_px = [to_px(p[0], p[1]) for p in outline]
        dr.polygon(ol_px, outline=(42, 52, 68))
    for cut in cutouts:
        if len(cut) >= 3:
            c_px = [to_px(p[0], p[1]) for p in cut]
            dr.polygon(c_px, fill=(10, 12, 18), outline=(72, 82, 98))

    # 2. Dim background pads & bright target-net pads
    for p in all_pads:
        b = p["g"].bounds
        if b[2] < x0 or b[0] > x1 or b[3] < y0 or b[1] > y1:
            continue
        p0 = to_px(b[0], b[3])
        p1 = to_px(b[2], b[1])
        is_target = p["net"] == net
        fill_c = (245, 245, 165) if is_target else (34, 42, 54)
        out_c = (255, 255, 255) if is_target else (48, 56, 70)
        dr.rectangle([p0[0], p0[1], p1[0], p1[1]], fill=fill_c, outline=out_c)

    # 3. Very dim context tracks for other nets
    for t in all_tracks:
        if t["net"] == net or len(t["pts"]) < 2:
            continue
        txs = [pt[0] for pt in t["pts"]]
        tys = [pt[1] for pt in t["pts"]]
        if max(txs) < x0 or min(txs) > x1 or max(tys) < y0 or min(tys) > y1:
            continue
        ppx = [to_px(x, y) for x, y in t["pts"]]
        dr.line(ppx, fill=(28, 33, 44), width=1)

    layer_idx_map = {lay: i for i, lay in enumerate(layer_order)}
    lays_used: set[str] = set()

    # 4. Highlighted target-net regions
    for reg in net_regions:
        lay = reg["layer"]
        lays_used.add(lay)
        col = _layer_color(lay, layer_idx_map.get(lay, 0))
        dim_fill = (col[0] // 2, col[1] // 2, col[2] // 2)
        if len(reg["pts"]) >= 3:
            r_px = [to_px(x, y) for x, y in reg["pts"]]
            dr.polygon(r_px, fill=dim_fill, outline=col)

    # 5. Highlighted target-net tracks
    tot_len = 0.0
    for t in net_tracks:
        lay = t["layer"]
        lays_used.add(lay)
        col = _layer_color(lay, layer_idx_map.get(lay, 0))
        pw = max(3, int(round(t["w"] * sc)))
        ppx = [to_px(x, y) for x, y in t["pts"]]
        if len(ppx) >= 2:
            tot_len += LineString(t["pts"]).length
            dr.line(ppx, fill=col, width=pw, joint="curve")
            r_cap = pw / 2.0
            for px, py in ppx:
                dr.ellipse([px - r_cap, py - r_cap, px + r_cap, py + r_cap], fill=col)

    # 6. Highlighted target-net arcs
    for a in net_arcs:
        lay = a["layer"]
        lays_used.add(lay)
        col = _layer_color(lay, layer_idx_map.get(lay, 0))
        pw = max(3, int(round(a["w"] * sc)))
        apts = arc_polyline(a["cx"], a["cy"], a["r"], a["sa"], a["ea"])
        if len(apts) >= 2:
            tot_len += LineString(apts).length
            ppx = [to_px(x, y) for x, y in apts]
            dr.line(ppx, fill=col, width=pw, joint="curve")

    # 7. Highlighted target-net vias
    for v in net_vias:
        vx, vy = to_px(v["x"], v["y"])
        vr = max(3.5, v["d"] * sc / 2.0)
        hr = max(1.5, v["h"] * sc / 2.0)
        dr.ellipse([vx - vr, vy - vr, vx + vr, vy + vr], fill=(240, 240, 245), outline=(255, 255, 255))
        dr.ellipse([vx - hr, vy - hr, vx + hr, vy + hr], fill=(20, 22, 30))

    # 8. Pad labels (for readable net counts)
    if len(net_pads) <= 14:
        for p in net_pads:
            px, py = to_px(p["c"][0], p["c"][1])
            dr.text((px + 4, py - 8), p["id"], fill=(255, 255, 210))

    # 9. Defect markers (red = HIGH, amber = MED)
    hi = [f for f in net_findings if f["severity"] == "HIGH"]
    md = [f for f in net_findings if f["severity"] == "MED"]
    for f in md:
        fx, fy = to_px(f["x"], f["y"])
        dr.ellipse([fx - 10, fy - 10, fx + 10, fy + 10], outline=(255, 190, 40), width=2)
    for f in hi:
        fx, fy = to_px(f["x"], f["y"])
        dr.ellipse([fx - 13, fy - 13, fx + 13, fy + 13], outline=(255, 45, 45), width=2)

    # 10. Header bar & border
    hdr_bg = (68, 22, 26) if hi else ((58, 44, 18) if md else (24, 30, 42))
    dr.rectangle([0, 0, tw, hdr], fill=hdr_bg)
    dr.line([(0, hdr), (tw, hdr)], fill=(60, 72, 92), width=1)
    lay_s = ",".join(
        sorted(lays_used, key=lambda l: layer_idx_map.get(l, 999))
    )
    flag_s = f" [H:{len(hi)} M:{len(md)}]" if (hi or md) else ""
    label = f"#{idx:03d} {net} | {len(net_pads)}p {tot_len:.1f}mm {len(net_vias)}v [{lay_s}]{flag_s}"
    dr.text((6, max(4, (hdr - 12) // 2)), label, fill=(255, 245, 245) if hi else (235, 242, 255))
    dr.rectangle([0, 0, tw - 1, th - 1], outline=(70, 82, 102), width=1)
    return img


def render_net_montage(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    out_dir: str | Path,
    *,
    nets: list[str] | None = None,
    skip_nets: set[str] | None = None,
    cols: int = 4,
    rows: int = 3,
    tile_px: int = 360,
    placements: dict[str, Any] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Render per-net single-highlight montage contact sheets as PNG files.

    Returns the list of written PNG file paths (strings).
    """
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    layer_order = board_layers(board)
    all_pads = effective_pad_geoms(board, placements)
    all_tracks, all_vias, all_arcs, all_regions = iter_merged_primitives(board, route)

    net_tracks: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_arcs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_vias: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_regions: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_pads: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for t in all_tracks:
        if t["net"]:
            net_tracks[t["net"]].append(t)
    for a in all_arcs:
        if a["net"]:
            net_arcs[a["net"]].append(a)
    for v in all_vias:
        if v["net"]:
            net_vias[v["net"]].append(v)
    for r in all_regions:
        if r["net"]:
            net_regions[r["net"]].append(r)
    for p in all_pads:
        if p["net"]:
            net_pads[p["net"]].append(p)

    if nets is not None:
        skip = set(skip_nets or set())
        target_nets = [n for n in nets if n and n not in skip]
    else:
        candidates = (
            {n for n, ps in net_pads.items() if len(ps) >= 2}
            | set(net_tracks.keys())
            | set(net_arcs.keys())
            | set(net_vias.keys())
            | set(net_regions.keys())
        )
        if skip_nets is None:
            matched_gnds = {n for n in candidates if is_gnd_plane_net(n)}
            skip = matched_gnds if matched_gnds else {"GND"}
        else:
            skip = {str(s).strip() for s in skip_nets if str(s).strip()}
        target_nets = sorted(n for n in candidates if n and n not in skip)

    if not target_nets:
        return []

    f_by_net: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    if findings:
        for f in findings:
            f_by_net[str(f.get("net", ""))].append(f)

    outline = [(float(p[0]), float(p[1])) for p in board.get("outline", [])]
    cutouts = [
        [(float(p[0]), float(p[1])) for p in c]
        for c in board.get("cutouts", [])
    ]

    cols = max(1, int(cols))
    rows = max(1, int(rows))
    per_sheet = cols * rows
    banner_h = 28
    written: list[str] = []
    total_sheets = (len(target_nets) + per_sheet - 1) // per_sheet

    for s_idx in range(0, len(target_nets), per_sheet):
        batch = target_nets[s_idx : s_idx + per_sheet]
        sheet_num = s_idx // per_sheet + 1
        actual_rows = min(rows, (len(batch) + cols - 1) // cols)
        actual_cols = min(cols, len(batch)) if actual_rows == 1 else cols

        sheet = Image.new(
            "RGB",
            (actual_cols * tile_px, actual_rows * tile_px + banner_h),
            (10, 12, 18),
        )
        sdr = ImageDraw.Draw(sheet)
        banner = (
            f"NET HIGHLIGHT MONTAGE  Sheet {sheet_num:02d}/{total_sheets:02d}  "
            f"(#{s_idx + 1:03d}..#{s_idx + len(batch):03d} of {len(target_nets)})  |  "
            f"TOP=Red  L3=Green  L4=Yellow  L5=Magenta  L6=Orange  BOT=Cyan"
        )
        sdr.text((10, 7), banner, fill=(235, 240, 255))

        for k, net in enumerate(batch):
            num = s_idx + k + 1
            tile = _render_single_tile(
                num,
                net,
                tile_px=tile_px,
                outline=outline,
                cutouts=cutouts,
                all_pads=all_pads,
                all_tracks=all_tracks,
                net_tracks=net_tracks[net],
                net_arcs=net_arcs[net],
                net_vias=net_vias[net],
                net_regions=net_regions[net],
                net_pads=net_pads[net],
                net_findings=f_by_net[net],
                layer_order=layer_order,
            )
            r_idx, c_idx = divmod(k, actual_cols)
            sheet.paste(tile, (c_idx * tile_px, banner_h + r_idx * tile_px))

        fp = out_path / f"net_montage_{sheet_num:02d}.png"
        sheet.save(fp, format="PNG")
        written.append(str(fp))

    return written


def _mst_length_mm(points: list[tuple[float, float]]) -> float:
    """Compute Euclidean minimum spanning tree length (mm) via Prim's algorithm."""
    uniq: list[tuple[float, float]] = []
    for x, y in points:
        if not any(math.hypot(x - ux, y - uy) < 1e-4 for ux, uy in uniq):
            uniq.append((x, y))
    n = len(uniq)
    if n < 2:
        return 0.0
    in_tree = [False] * n
    min_dist = [float("inf")] * n
    min_dist[0] = 0.0
    total = 0.0
    for _ in range(n):
        u = -1
        best = float("inf")
        for i in range(n):
            if not in_tree[i] and min_dist[i] < best:
                best = min_dist[i]
                u = i
        if u < 0:
            break
        in_tree[u] = True
        total += best
        ux, uy = uniq[u]
        for v in range(n):
            if not in_tree[v]:
                d = math.hypot(ux - uniq[v][0], uy - uniq[v][1])
                if d < min_dist[v]:
                    min_dist[v] = d
    return total


def _arc_length_mm(r: float, sa_deg: float, ea_deg: float) -> float:
    span = (float(ea_deg) - float(sa_deg)) % 360.0
    if span <= 1e-6:
        span = 360.0
    return abs(float(r)) * math.radians(span)


def _track_length_mm(track: dict[str, Any]) -> float:
    segs_spec = track.get("segs")
    if segs_spec:
        total = 0.0
        for sg in segs_spec:
            if not sg:
                continue
            if sg[0] == "L" and len(sg) >= 5:
                total += math.hypot(float(sg[3]) - float(sg[1]), float(sg[4]) - float(sg[2]))
            elif sg[0] == "A" and len(sg) >= 6:
                total += _arc_length_mm(float(sg[3]), float(sg[4]), float(sg[5]))
        return total
    pts = track.get("pts", [])
    return sum(
        math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        for i in range(len(pts) - 1)
    )


def _detect_track_u_turns(
    track: dict[str, Any],
    *,
    min_u_turn_mm: float = 2.0,
) -> list[dict[str, Any]]:
    """Detect tall same-layer U-turns (orthogonal 90+90 or chamfered 45+45+45+45)."""
    raw_segs = _track_straight_segments(track)
    segs: list[tuple[tuple[float, float], float, tuple[float, float], tuple[float, float]]] = []
    for a, b in raw_segs:
        u, length = _vec(a, b)
        if length > 1e-4:
            segs.append((u, length, a, b))
    if len(segs) < 3:
        return []

    turns = [_turn_deg(segs[i][0], segs[i + 1][0]) for i in range(len(segs) - 1)]
    hits: list[dict[str, Any]] = []
    i = 0
    while i < len(segs) - 2:
        t0 = turns[i]
        if abs(t0) < 20.0:
            i += 1
            continue
        sign = 1.0 if t0 > 0.0 else -1.0
        cum = t0
        matched_j = -1
        for j in range(i + 2, min(len(segs), i + 5)):
            tk = turns[j - 1]
            if tk * sign <= 0.0 or abs(tk) < 20.0:
                break
            cum += tk
            if 150.0 <= abs(cum) <= 210.0:
                # Anti-parallel flanking legs confirm a true U-turn reversal
                dot = segs[i][0][0] * segs[j][0][0] + segs[i][0][1] * segs[j][0][1]
                if dot <= -0.85:
                    matched_j = j
                    break
            elif abs(cum) > 210.0:
                break

        if matched_j > 0:
            depth = min(segs[i][1], segs[matched_j][1])
            bridge = sum(segs[k][1] for k in range(i + 1, matched_j))
            if depth >= min_u_turn_mm:
                p_start = segs[i][3]
                p_end = segs[matched_j][2]
                hits.append(
                    {
                        "layer": track["layer"],
                        "track_id": track["id"],
                        "depth_mm": round(depth, 3),
                        "bridge_mm": round(bridge, 3),
                        "x": round((p_start[0] + p_end[0]) / 2.0, 4),
                        "y": round((p_start[1] + p_end[1]) / 2.0, 4),
                    }
                )
                i = matched_j
                continue
        i += 1
    return hits


def _score_simple_branch(
    layer: str,
    path: list[tuple[float, float]],
) -> dict[str, Any] | None:
    """Collapse collinear segments and compute tortuosity metrics for one simple branch."""
    raw_vecs: list[tuple[float, float, float, tuple[float, float], tuple[float, float]]] = []
    for p1, p2 in zip(path, path[1:]):
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        d = math.hypot(dx, dy)
        if d > 1e-4:
            raw_vecs.append((dx / d, dy / d, d, p1, p2))
    if not raw_vecs:
        return None

    # Merge consecutive collinear sub-segments (< 2.5 deg) so EDA intersection splits never inflate segs
    vecs: list[tuple[float, float, float, tuple[float, float], tuple[float, float]]] = [raw_vecs[0]]
    for ux, uy, d, p1, p2 in raw_vecs[1:]:
        pux, puy, pd, pp1, _pp2 = vecs[-1]
        dot = max(-1.0, min(1.0, pux * ux + puy * uy))
        if math.degrees(math.acos(dot)) <= 2.5:
            nd = math.hypot(p2[0] - pp1[0], p2[1] - pp1[1])
            if nd > 1e-4:
                vecs[-1] = ((p2[0] - pp1[0]) / nd, (p2[1] - pp1[1]) / nd, pd + d, pp1, p2)
            continue
        vecs.append((ux, uy, d, p1, p2))

    total_len = sum(v[2] for v in vecs)
    cum_turn = 0.0
    revs_x = 0
    revs_y = 0
    prev_sx = 0
    prev_sy = 0
    for idx, (ux, uy, _d, _p1, _p2) in enumerate(vecs):
        sx = 1 if ux > 0.1 else (-1 if ux < -0.1 else 0)
        sy = 1 if uy > 0.1 else (-1 if uy < -0.1 else 0)
        if sx != 0:
            if prev_sx != 0 and sx != prev_sx:
                revs_x += 1
            prev_sx = sx
        if sy != 0:
            if prev_sy != 0 and sy != prev_sy:
                revs_y += 1
            prev_sy = sy
        if idx > 0:
            pux, puy = vecs[idx - 1][0], vecs[idx - 1][1]
            dot = max(-1.0, min(1.0, pux * ux + puy * uy))
            cum_turn += math.degrees(math.acos(dot))

    p_start = vecs[0][3]
    p_end = vecs[-1][4]
    chord = math.hypot(p_end[0] - p_start[0], p_end[1] - p_start[1])
    ratio = total_len / max(chord, 0.01)
    return {
        "layer": layer,
        "segs": len(vecs),
        "cum_turn_deg": round(cum_turn, 1),
        "reversals": revs_x + revs_y,
        "length_mm": round(total_len, 3),
        "chord_mm": round(chord, 3),
        "branch_ratio": round(ratio, 3),
        "start": [round(p_start[0], 3), round(p_start[1], 3)],
        "end": [round(p_end[0], 3), round(p_end[1], 3)],
    }


def _detect_pretzel_branches(
    tracks: list[dict[str, Any]],
    *,
    regions: list[dict[str, Any]] | None = None,
    max_branch_turn_deg: float = 225.0,
    min_reversals: int = 2,
    max_branch_segs: int = 6,
    min_weave_ratio: float = 1.35,
) -> list[dict[str, Any]]:
    """Detect S-curve via-slalom / multi-jog 'pretzel' branches on each copper layer."""
    if max_branch_turn_deg <= 0:
        return []

    reg_by_layer: dict[str, Any] = {}
    if regions:
        from shapely.ops import unary_union

        grouped: dict[str, list[Any]] = collections.defaultdict(list)
        for rg in regions:
            poly = region_polygon(rg)
            if not poly.is_empty:
                grouped[str(rg.get("layer", ""))].append(poly)
        for lay, polys in grouped.items():
            if polys:
                reg_by_layer[lay] = unary_union(polys).buffer(0.02)

    by_layer: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = collections.defaultdict(list)
    for t in tracks:
        lay = str(t.get("layer", ""))
        reg_u = reg_by_layer.get(lay)
        for a, b in _track_straight_segments(t):
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-4:
                continue
            # Short tie-lines/stubs wholly inside a same-layer same-net solid copper region
            # are electrically absorbed by the plane/island and should not trigger PRETZEL.
            if reg_u is not None and reg_u.covers(LineString([a, b])):
                continue
            by_layer[lay].append((a, b))

    hits: list[dict[str, Any]] = []
    for lay, segs in sorted(by_layer.items()):
        adj: dict[tuple[float, float], list[tuple[tuple[float, float], int]]] = collections.defaultdict(list)

        def _key(pt: tuple[float, float]) -> tuple[float, float]:
            return (round(float(pt[0]), 3), round(float(pt[1]), 3))

        for idx, (a, b) in enumerate(segs):
            ka, kb = _key(a), _key(b)
            if ka == kb:
                continue
            adj[ka].append((kb, idx))
            adj[kb].append((ka, idx))

        used: set[int] = set()
        paths: list[list[tuple[float, float]]] = []
        starts = [v for v, nb in adj.items() if len(nb) != 2]
        for s in starts:
            for nxt, eidx in adj[s]:
                if eidx in used:
                    continue
                used.add(eidx)
                path = [s, nxt]
                cur = nxt
                while len(adj[cur]) == 2:
                    advanced = False
                    for nn, ne in adj[cur]:
                        if ne not in used:
                            used.add(ne)
                            cur = nn
                            path.append(cur)
                            advanced = True
                            break
                    if not advanced:
                        break
                paths.append(path)

        # Any remaining closed degree-2 loops
        for idx, (a, b) in enumerate(segs):
            if idx in used:
                continue
            ka, kb = _key(a), _key(b)
            if ka == kb:
                continue
            used.add(idx)
            path = [ka, kb]
            cur = kb
            while True:
                advanced = False
                for nn, ne in adj[cur]:
                    if ne not in used:
                        used.add(ne)
                        cur = nn
                        path.append(cur)
                        advanced = True
                        break
                if not advanced:
                    break
            paths.append(path)

        for path in paths:
            sc = _score_simple_branch(lay, path)
            if sc is None or sc["length_mm"] < 1.0:
                continue
            is_weave = (
                sc["reversals"] >= min_reversals
                and sc["cum_turn_deg"] >= max_branch_turn_deg
                and sc["branch_ratio"] >= min_weave_ratio
            )
            is_stair = (
                sc["segs"] >= max_branch_segs
                and sc["cum_turn_deg"] >= max_branch_turn_deg
                and sc["branch_ratio"] >= min_weave_ratio
            )
            if is_weave or is_stair:
                hits.append(sc)
    return hits


_POWER_NET_RE = POWER_OR_GND_NET_RE
_CHASSIS_GUARD_NET_RE = re.compile(
    r"^(?:PE|FG|EARTH|CHASSIS|(?:[A-Z0-9]+[_-])*SHIELD(?:[_-][A-Z0-9]+)*)$",
    re.IGNORECASE,
)


def _is_power_net_name(net: str) -> bool:
    return is_power_or_gnd_net(net)


def _is_chassis_guard_net(net: str) -> bool:
    s = str(net or "").strip()
    return bool(s and _CHASSIS_GUARD_NET_RE.match(s) and is_power_or_gnd_net(s))


def _extract_layer_carrier_branches(
    tracks: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract simple per-layer routing branches (from tracks + arcs) for parallel-bus analysis."""
    by_layer: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = collections.defaultdict(list)
    for t in tracks:
        lay = str(t.get("layer", ""))
        for a, b in _track_straight_segments(t):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                by_layer[lay].append((a, b))
    for arc in arcs:
        lay = str(arc.get("layer", ""))
        apts = arc_polyline(arc["cx"], arc["cy"], arc["r"], arc["sa"], arc["ea"], steps_per_90=4)
        for a, b in zip(apts, apts[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                by_layer[lay].append((a, b))

    def _key(pt: tuple[float, float]) -> tuple[float, float]:
        return (round(float(pt[0]), 3), round(float(pt[1]), 3))

    branches: list[dict[str, Any]] = []
    for lay, segs in sorted(by_layer.items()):
        adj: dict[tuple[float, float], list[tuple[tuple[float, float], int]]] = collections.defaultdict(list)
        for idx, (a, b) in enumerate(segs):
            ka, kb = _key(a), _key(b)
            if ka == kb:
                continue
            adj[ka].append((kb, idx))
            adj[kb].append((ka, idx))

        used: set[int] = set()
        paths: list[list[tuple[float, float]]] = []
        starts = [v for v, nb in adj.items() if len(nb) != 2]
        for s in starts:
            for nxt, eidx in adj[s]:
                if eidx in used:
                    continue
                used.add(eidx)
                path = [s, nxt]
                cur = nxt
                while len(adj[cur]) == 2:
                    advanced = False
                    for nn, ne in adj[cur]:
                        if ne not in used:
                            used.add(ne)
                            cur = nn
                            path.append(cur)
                            advanced = True
                            break
                    if not advanced:
                        break
                paths.append(path)

        for idx, (a, b) in enumerate(segs):
            if idx in used:
                continue
            ka, kb = _key(a), _key(b)
            if ka == kb:
                continue
            used.add(idx)
            path = [ka, kb]
            cur = kb
            while True:
                advanced = False
                for nn, ne in adj[cur]:
                    if ne not in used:
                        used.add(ne)
                        cur = nn
                        path.append(cur)
                        advanced = True
                        break
                if not advanced:
                    break
            paths.append(path)

        for path in paths:
            total_len = sum(math.dist(p0, p1) for p0, p1 in zip(path, path[1:]))
            if total_len < 2.0:
                continue
            p0, p1 = path[0], path[-1]
            chord = math.dist(p0, p1)
            if chord < 1.5 or (chord / total_len) < 0.65:
                continue
            branches.append(
                {
                    "layer": lay,
                    "length": total_len,
                    "chord": chord,
                    "p0": p0,
                    "p1": p1,
                    "u": ((p1[0] - p0[0]) / chord, (p1[1] - p0[1]) / chord),
                    "mid": ((p0[0] + p1[0]) / 2.0, (p0[1] + p1[1]) / 2.0),
                }
            )
    return branches


def _classify_parallel_power_bus(
    net: str,
    pad_count: int,
    tracks: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
    u_turns: list[dict[str, Any]],
    pretzels: list[dict[str, Any]],
    *,
    via_count: int = 0,
    actual: float,
    mst: float,
    min_ratio: float,
    min_extra_mm: float,
) -> dict[str, Any] | None:
    """Identify legitimate multi-branch parallel high-current power buses (not star fanouts or detours)."""
    if not _is_power_net_name(net) or u_turns or pretzels or pad_count < 4 or mst <= 1e-6:
        return None
    branches = _extract_layer_carrier_branches(tracks, arcs)
    if len(branches) < 2:
        return None

    max_ep_cluster_mm = 2.5
    max_lat_sep_mm = 2.5
    max_ep_len_ratio = 0.35

    pair_overlaps: dict[tuple[int, int], float] = {}
    parallel_idxs: set[int] = set()
    for i in range(len(branches)):
        bi = branches[i]
        ui = bi["u"]
        for j in range(i + 1, len(branches)):
            bj = branches[j]
            uj = bj["u"]
            dot = ui[0] * uj[0] + ui[1] * uj[1]
            if abs(dot) < 0.85:
                continue
            uj_al = uj if dot >= 0.0 else (-uj[0], -uj[1])
            ax_x, ax_y = ui[0] + uj_al[0], ui[1] + uj_al[1]
            ax_n = math.hypot(ax_x, ax_y)
            if ax_n <= 1e-9:
                continue
            ux, uy = ax_x / ax_n, ax_y / ax_n
            pi0 = bi["p0"][0] * ux + bi["p0"][1] * uy
            pi1 = bi["p1"][0] * ux + bi["p1"][1] * uy
            if pi0 > pi1:
                pi0, pi1 = pi1, pi0
            pj0 = bj["p0"][0] * ux + bj["p0"][1] * uy
            pj1 = bj["p1"][0] * ux + bj["p1"][1] * uy
            if pj0 > pj1:
                pj0, pj1 = pj1, pj0
            overlap = min(pi1, pj1) - max(pi0, pj0)
            min_span = min(pi1 - pi0, pj1 - pj0)
            if overlap < max(2.0, 0.50 * min_span):
                continue

            nx, ny = -uy, ux
            lat_sep = abs(
                (bj["mid"][0] - bi["mid"][0]) * nx
                + (bj["mid"][1] - bi["mid"][1]) * ny
            )
            same_layer = bi["layer"] == bj["layer"]
            if same_layer and lat_sep < 0.15:
                continue
            if lat_sep > max_lat_sep_mm:
                continue

            # Require both endpoints to share redundant source/sink clusters.
            d0_dir = math.dist(bi["p0"], bj["p0"])
            d1_dir = math.dist(bi["p1"], bj["p1"])
            d0_flp = math.dist(bi["p0"], bj["p1"])
            d1_flp = math.dist(bi["p1"], bj["p0"])
            d0, d1 = (d0_dir, d1_dir) if (d0_dir + d1_dir) <= (d0_flp + d1_flp) else (d0_flp, d1_flp)
            min_len = min(bi["length"], bj["length"])
            if d0 > max_ep_cluster_mm or d1 > max_ep_cluster_mm:
                continue
            if min_len <= 1e-6 or max(d0, d1) > max_ep_len_ratio * min_len:
                continue
            # Reject same-layer V-shaped star fanout sharing a single hub vertex.
            if same_layer and min(d0, d1) < 0.15 and max(d0, d1) > 0.50:
                continue

            ov_eff = min(overlap, bi["length"], bj["length"])
            pair_overlaps[(i, j)] = ov_eff
            pair_overlaps[(j, i)] = ov_eff
            parallel_idxs.add(i)
            parallel_idxs.add(j)

    if len(parallel_idxs) < 2:
        return None

    parallel_layers = sorted({branches[i]["layer"] for i in parallel_idxs})
    # Never exempt single-layer zero-via star fanouts.
    if len(parallel_layers) < 2 and via_count <= 0:
        return None

    # Group genuinely paired redundant trunks and deduct only direct redundant overlap.
    parent = {i: i for i in parallel_idxs}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for (i, j) in pair_overlaps:
        if i < j:
            ri, rj = _find(i), _find(j)
            if ri != rj:
                parent[rj] = ri

    comps: dict[int, list[int]] = collections.defaultdict(list)
    for i in sorted(parallel_idxs):
        comps[_find(i)].append(i)

    redundant_len = 0.0
    for members in comps.values():
        if len(members) < 2:
            continue
        members_sorted = sorted(members, key=lambda idx: (-branches[idx]["length"], idx))
        kept = [members_sorted[0]]
        for idx in members_sorted[1:]:
            best_ov = max(
                (pair_overlaps[(idx, k)] for k in kept if (idx, k) in pair_overlaps),
                default=0.0,
            )
            redundant_len += min(best_ov, branches[idx]["length"])
            kept.append(idx)

    if redundant_len <= 1e-6:
        return None

    # Enforce MST lower-bound invariant so effective_detour_ratio is never < 1.0.
    eff_single_len = max(mst, actual - redundant_len)
    eff_extra = max(0.0, eff_single_len - mst)
    eff_ratio = eff_single_len / mst
    if eff_ratio >= min_ratio and eff_extra >= min_extra_mm:
        return None

    p_branches = [branches[i] for i in sorted(parallel_idxs)]
    return {
        "net": net,
        "kind": "PARALLEL_POWER_BUS",
        "severity": "INFO",
        "parallel_branches": len(p_branches),
        "parallel_pair_count": len(pair_overlaps) // 2,
        "parallel_layers": parallel_layers,
        "actual_length_mm": round(actual, 3),
        "pad_mst_mm": round(mst, 3),
        "detour_ratio": round(actual / mst, 3),
        "redundant_overlap_mm": round(redundant_len, 3),
        "effective_single_length_mm": round(eff_single_len, 3),
        "effective_detour_ratio": round(eff_ratio, 3),
        "note": (
            f"Multi-branch parallel high-current power bus ({len(p_branches)} parallel trunks "
            f"across {','.join(parallel_layers)}); exempt from DETOUR_RATIO failure"
        ),
    }


def _classify_typec_ab_bridge(
    net: str,
    pad_recs: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    regions: list[dict[str, Any]],
    ordered_layers: list[str],
    u_turns: list[dict[str, Any]],
    pretzels: list[dict[str, Any]],
    *,
    comp_pkgs: dict[str, str] | None = None,
    actual: float,
    mst: float,
    min_ratio: float,
    min_extra_mm: float,
    max_compact_stub_mm: float = 5.5,
) -> dict[str, Any] | None:
    """Detect compact USB Type-C dual-face short bridges (A6/B6, A7/B7, or numeric 2-pin).

    Returns annotation metadata for ``detour-audit``; sets ``exempt=True`` only
    when ``u_turns==0``, ``pretzels==0``, the dual-face stub is compact, and removing
    the redundant face-bridge overhead brings the main trunk back within the
    detour thresholds. Genuine large decoupling bulges or U-turns stay flagged.
    """
    if len(pad_recs) < 3 or mst <= 1e-6:
        return None
    from pcbtwin.checks.diff_pair import typec_ab_bridge_stats

    ab = typec_ab_bridge_stats(
        net,
        pad_recs,
        tracks,
        arcs,
        vias,
        regions,
        ordered_layers,
        comp_pkgs=comp_pkgs,
    )
    if ab is None:
        return None
    conn_ref = ab["connector"]
    pin_set = set(ab["pins"])
    others = [p["c"] for p in pad_recs if p["ref"] != conn_ref]
    pa_pt = next((p["c"] for p in pad_recs if p["ref"] == conn_ref and str(p["pin"]).upper() == ab["pins"][0]), None)
    pb_pt = next((p["c"] for p in pad_recs if p["ref"] == conn_ref and str(p["pin"]).upper() == ab["pins"][1]), None)
    if not others or pa_pt is None or pb_pt is None:
        return None
    mst_single = min(_mst_length_mm(others + [pa_pt]), _mst_length_mm(others + [pb_pt]))
    eff_len = ab["min_run_mm"]
    eff_extra = max(0.0, eff_len - mst_single) if mst_single > 1e-6 else 0.0
    eff_ratio = (eff_len / mst_single) if mst_single > 1e-6 else 1.0
    compact_stub = ab["stub_mm"] <= max_compact_stub_mm
    exempt = (
        not u_turns
        and not pretzels
        and compact_stub
        and not (eff_ratio >= min_ratio and eff_extra >= min_extra_mm)
    )
    return {
        "net": net,
        "kind": "TYPEC_AB_BRIDGE",
        "connector": conn_ref,
        "pins": sorted(pin_set),
        "actual_length_mm": round(actual, 3),
        "pad_mst_mm": round(mst, 3),
        "detour_ratio": round(actual / mst, 3),
        "ab_stub_mm": round(ab["stub_mm"], 3),
        "effective_single_length_mm": round(eff_len, 3),
        "effective_single_mst_mm": round(mst_single, 3),
        "effective_extra_mm": round(eff_extra, 3),
        "effective_detour_ratio": round(eff_ratio, 3),
        "compact_stub": compact_stub,
        "exempt": exempt,
        "note": (
            f"Type-C {conn_ref} {'/'.join(sorted(pin_set))} dual-face short bridge "
            f"(stub={ab['stub_mm']:.2f}mm, trunk={eff_len:.2f}mm / MST={mst_single:.2f}mm = {eff_ratio:.3f}x)"
        ),
    }


def _is_connector_pin_bridge(
    p_start: tuple[float, float],
    p_end: tuple[float, float],
    layer: str,
    length_mm: float,
    pad_recs: list[dict[str, Any]],
    comp_pkgs: dict[str, str],
    *,
    depth_mm: float | None = None,
    leg_lengths: tuple[float, float] | None = None,
) -> bool:
    """Return True for a compact symmetric dual-row connector pin-pair bridge on one component."""
    chord_mm = math.hypot(p_end[0] - p_start[0], p_end[1] - p_start[1])
    if chord_mm <= 1e-3 or chord_mm > 6.0 or length_mm > 12.0:
        return False
    if depth_mm is not None and depth_mm > 5.0:
        return False
    if leg_lengths is not None:
        l0, l1 = leg_lengths
        if max(l0, l1) > 1e-6 and abs(l0 - l1) > max(0.50, 0.25 * max(l0, l1)):
            return False

    pt0, pt1 = Point(p_start), Point(p_end)
    hits0 = [
        p for p in pad_recs
        if layer in p["layers"] and p["g"].buffer(0.06).contains(pt0)
    ]
    hits1 = [
        p for p in pad_recs
        if layer in p["layers"] and p["g"].buffer(0.06).contains(pt1)
    ]
    for p0 in hits0:
        ref = str(p0.get("ref") or "")
        if not ref or not _CONNECTOR_PKG_RE.search(str(comp_pkgs.get(ref) or "")):
            continue
        for p1 in hits1:
            if str(p1.get("ref") or "") == ref and str(p1.get("pin") or "") != str(p0.get("pin") or ""):
                return True
    return False


def _is_local_rc_divider_hop(
    net: str,
    ratio: float | None,
    actual_mm: float,
    extra_mm: float,
    pad_recs: list[dict[str, Any]],
    comps_meta: dict[str, Any],
    u_turns: list[dict[str, Any]],
    pretzels: list[dict[str, Any]],
) -> bool:
    """Return True for a compact low-ratio (<=1.20) local passive RC/divider hop."""
    if is_power_or_gnd_net(net) or u_turns or not pretzels:
        return False
    if ratio is None or ratio > 1.20 or actual_mm > 12.0 or extra_mm > 2.5:
        return False
    if any(int(p.get("reversals", 0)) > 1 or float(p.get("length_mm", 0.0)) > 12.0 for p in pretzels):
        return False
    refs = sorted({str(p.get("ref") or "") for p in pad_recs if p.get("ref")})
    if not refs:
        return False
    non_passive_refs = [
        r for r in refs
        if len((comps_meta.get(r) or {}).get("pads") or []) > 2
    ]
    if len(non_passive_refs) > 1:
        return False
    return len(refs) - len(non_passive_refs) >= 1


_MATCHED_BUS_STEM_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*?)(\d+)$")


def _exempt_matched_parallel_buses(
    net_rows: list[dict[str, Any]],
    *,
    min_ratio: float,
    min_members: int = 4,
    min_length_mm: float = 5.0,
    abs_spread_mm: float = 1.0,
    rel_spread: float = 0.05,
) -> list[dict[str, Any]]:
    """Exempt DETOUR_RATIO on tightly length-matched parallel indexed bus families.

    A family qualifies only when ``>= min_members`` non-power indexed nets share
    the same alphabetic stem, all span ``>= min_length_mm``, their total length
    spread stays within ``max(abs_spread_mm, rel_spread * max_len)``, and the
    bus routing anchor (member with largest pad MST) itself meets ``ratio < min_ratio``.
    Genuine ``U_TURN`` / ``PRETZEL`` defects on bus members are never suppressed.
    """
    by_stem: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for row in net_rows:
        net = str(row.get("net") or "")
        if is_power_or_gnd_net(net):
            continue
        m = _MATCHED_BUS_STEM_RE.match(net)
        if not m:
            continue
        by_stem[m.group(1)].append(row)

    bus_info: list[dict[str, Any]] = []
    for stem in sorted(by_stem):
        members = by_stem[stem]
        if len(members) < min_members:
            continue
        if any(
            r.get("detour_ratio") is None
            or float(r.get("pad_mst_mm", 0.0)) <= 1e-6
            or float(r.get("actual_length_mm", 0.0)) < min_length_mm
            for r in members
        ):
            continue
        lens = [float(r["actual_length_mm"]) for r in members]
        min_len = min(lens)
        max_len = max(lens)
        spread = max_len - min_len
        tol = max(abs_spread_mm, rel_spread * max_len)
        if spread > tol + 1e-6:
            continue
        anchor = max(members, key=lambda r: float(r["pad_mst_mm"]))
        anchor_ratio = float(anchor["detour_ratio"])
        if anchor_ratio >= min_ratio:
            continue
        exempted_nets: list[str] = []
        for row in members:
            row["matched_parallel_bus"] = True
            row["matched_bus_stem"] = stem
            if (
                "DETOUR_RATIO" in row["reasons"]
                and not row.get("u_turns")
                and not row.get("pretzels")
            ):
                row["reasons"] = [rs for rs in row["reasons"] if rs != "DETOUR_RATIO"]
                row["matched_parallel_bus_exempt"] = True
                row["exempted_detour_ratio"] = True
                row["flagged"] = bool(row["reasons"])
                exempted_nets.append(str(row["net"]))
        if exempted_nets:
            bus_info.append(
                {
                    "stem": stem,
                    "kind": "MATCHED_PARALLEL_BUS",
                    "severity": "INFO",
                    "member_count": len(members),
                    "anchor_net": str(anchor["net"]),
                    "anchor_detour_ratio": round(anchor_ratio, 3),
                    "min_length_mm": round(min_len, 3),
                    "max_length_mm": round(max_len, 3),
                    "spread_mm": round(spread, 3),
                    "tolerance_mm": round(tol, 3),
                    "exempted_count": len(exempted_nets),
                    "exempted_nets": sorted(exempted_nets),
                    "members": sorted(str(r["net"]) for r in members),
                    "note": (
                        f"Length-matched parallel bus '{stem}*' ({len(members)} members, "
                        f"spread={spread:.3f}mm <= {tol:.3f}mm, anchor={anchor['net']} "
                        f"{anchor_ratio:.3f}x); DETOUR_RATIO exempted for {len(exempted_nets)} member(s)"
                    ),
                }
            )
    return bus_info


def scan_detour_audit(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    *,
    skip_nets: set[str] | None = None,
    skip_power: bool = False,
    placements: dict[str, Any] | None = None,
    min_ratio: float = 1.65,
    min_extra_mm: float = 6.0,
    min_u_turn_mm: float = 2.0,
    max_branch_turn_deg: float = 225.0,
    min_reversals: int = 2,
    max_branch_segs: int = 6,
) -> dict[str, Any]:
    """Audit post-routing global detour ratio (actual/pad-MST), via count, U-turns, and pretzel branches.

    Run after convergence and before ``padfix -> arcify -> finalize`` or cloud/EDA sync
    to identify nets that benefit from shortest-path shortening, channel straightening, and 1-neighbor swaps.
    """
    ordered_layers = board_layers(board)
    comps_meta = board.get("comps") or {}
    comp_pkgs = {
        str(ref): str(comp.get("pkg") or "")
        for ref, comp in comps_meta.items()
    }
    pads = effective_pad_geoms(board, placements)
    tracks, vias, arcs, regions = iter_merged_primitives(board, route)
    if skip_nets is None:
        all_det_nets = {
            str(x.get("net") or "")
            for seq in (pads, tracks, arcs, vias, regions)
            for x in seq
            if x.get("net")
        } | {str(k) for k in (board.get("nets") or {})}
        matched_gnds = {n for n in all_det_nets if is_gnd_plane_net(n)}
        skip = matched_gnds if matched_gnds else {"GND"}
        gnd_vias_excluded_flag = True
    else:
        skip = {str(s).strip() for s in skip_nets if str(s).strip()}
        gnd_vias_excluded_flag = any(is_gnd_plane_net(s) for s in skip)

    net_pads: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
    net_pad_recs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_tracks: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_arcs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_vias: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_regions: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for p in pads:
        if p["net"] and p["net"] not in skip:
            net_pads[p["net"]].append(p["c"])
            net_pad_recs[p["net"]].append(p)
    for t in tracks:
        if t["net"] and t["net"] not in skip:
            net_tracks[t["net"]].append(t)
    for a in arcs:
        if a["net"] and a["net"] not in skip:
            net_arcs[a["net"]].append(a)
    for v in vias:
        if v["net"] and v["net"] not in skip:
            net_vias[v["net"]].append(v)
    for rg in regions:
        if rg["net"] and rg["net"] not in skip:
            net_regions[rg["net"]].append(rg)

    routed_nets = sorted(set(net_tracks.keys()) | set(net_arcs.keys()) | set(net_vias.keys()))
    if skip_power:
        routed_nets = [n for n in routed_nets if not _is_power_net_name(n)]
    net_rows: list[dict[str, Any]] = []
    flagged: list[dict[str, Any]] = []
    parallel_power_bus_info: list[dict[str, Any]] = []
    typec_ab_bridge_info: list[dict[str, Any]] = []
    total_length = 0.0
    total_mst = 0.0
    total_vias = 0

    for net in routed_nets:
        actual = sum(_track_length_mm(t) for t in net_tracks[net]) + sum(
            _arc_length_mm(a["r"], a["sa"], a["ea"]) for a in net_arcs[net]
        )
        mst = _mst_length_mm(net_pads[net])
        extra = max(0.0, actual - mst) if mst > 1e-6 else 0.0
        ratio = (actual / mst) if mst > 1e-6 else None
        vcnt = len(net_vias[net])
        u_turns_raw: list[dict[str, Any]] = []
        exempted_u_turns: list[dict[str, Any]] = []
        for t in net_tracks[net]:
            found_ut = _detect_track_u_turns(t, min_u_turn_mm=min_u_turn_mm)
            if not found_ut:
                continue
            pts_t = t.get("pts") or []
            if len(pts_t) >= 2:
                t_start = (float(pts_t[0][0]), float(pts_t[0][1]))
                t_end = (float(pts_t[-1][0]), float(pts_t[-1][1]))
                t_len = _track_length_mm(t)
                max_depth = max(float(u.get("depth_mm", 0.0)) for u in found_ut)
                # Compare total side reach from the U-turn arch apex to each endpoint
                # (handles chamfered corners at one endpoint cleanly).
                u0 = found_ut[0]
                apex = (float(u0.get("x", 0.0)), float(u0.get("y", 0.0)))
                leg_pair = (math.dist(t_start, apex), math.dist(t_end, apex))
                if _is_connector_pin_bridge(
                    t_start,
                    t_end,
                    str(t.get("layer", "")),
                    t_len,
                    net_pad_recs[net],
                    comp_pkgs,
                    depth_mm=max_depth,
                    leg_lengths=leg_pair,
                ):
                    exempted_u_turns.extend(found_ut)
                    continue
            u_turns_raw.extend(found_ut)
        u_turns = u_turns_raw

        pretzels_all = _detect_pretzel_branches(
            net_tracks[net],
            regions=net_regions[net],
            max_branch_turn_deg=max_branch_turn_deg,
            min_reversals=min_reversals,
            max_branch_segs=max_branch_segs,
        )
        pretzels: list[dict[str, Any]] = []
        exempted_pretzels: list[dict[str, Any]] = []
        conn_bridge_exempt = bool(exempted_u_turns)
        for pz in pretzels_all:
            if _is_connector_pin_bridge(
                (float(pz["start"][0]), float(pz["start"][1])),
                (float(pz["end"][0]), float(pz["end"][1])),
                str(pz["layer"]),
                float(pz["length_mm"]),
                net_pad_recs[net],
                comp_pkgs,
            ) or (
                _is_chassis_guard_net(net)
                and len(net_pads[net]) >= 2
                and float(pz.get("chord_mm", 1.0)) <= 0.1
            ):
                exempted_pretzels.append(pz)
                conn_bridge_exempt = True
            else:
                pretzels.append(pz)

        local_rc_hop_exempt = False
        if pretzels and _is_local_rc_divider_hop(
            net,
            ratio,
            actual,
            extra,
            net_pad_recs[net],
            comps_meta,
            u_turns,
            pretzels,
        ):
            exempted_pretzels.extend(pretzels)
            pretzels = []
            local_rc_hop_exempt = True

        reasons: list[str] = []
        pbus_info: dict[str, Any] | None = None
        typec_info: dict[str, Any] | None = None
        if ratio is not None and ratio >= min_ratio and extra >= min_extra_mm:
            pbus_info = _classify_parallel_power_bus(
                net,
                len(net_pads[net]),
                net_tracks[net],
                net_arcs[net],
                u_turns,
                pretzels,
                via_count=vcnt,
                actual=actual,
                mst=mst,
                min_ratio=min_ratio,
                min_extra_mm=min_extra_mm,
            )
            if pbus_info is not None:
                parallel_power_bus_info.append(pbus_info)
            elif (
                _is_chassis_guard_net(net)
                and not u_turns
                and not pretzels
                and len(net_pads[net]) >= 2
            ):
                pass
            else:
                typec_info = _classify_typec_ab_bridge(
                    net,
                    net_pad_recs[net],
                    net_tracks[net],
                    net_arcs[net],
                    net_vias[net],
                    net_regions[net],
                    ordered_layers,
                    u_turns,
                    pretzels,
                    comp_pkgs=comp_pkgs,
                    actual=actual,
                    mst=mst,
                    min_ratio=min_ratio,
                    min_extra_mm=min_extra_mm,
                )
                if typec_info is not None:
                    typec_ab_bridge_info.append(typec_info)
                if typec_info is None or not typec_info["exempt"]:
                    reasons.append("DETOUR_RATIO")
        if u_turns:
            reasons.append("U_TURN")
        if pretzels:
            reasons.append("PRETZEL")

        row = {
            "net": net,
            "actual_length_mm": round(actual, 3),
            "pad_mst_mm": round(mst, 3),
            "extra_mm": round(extra, 3),
            "detour_ratio": round(ratio, 3) if ratio is not None else None,
            "via_count": vcnt,
            "u_turns": u_turns,
            "pretzels": pretzels,
            "flagged": bool(reasons),
            "reasons": reasons,
            "parallel_power_bus": pbus_info is not None,
            "typec_ab_bridge": typec_info is not None,
        }
        if typec_info is not None:
            row["typec_ab_bridge_exempt"] = bool(typec_info["exempt"])
            row["effective_detour_ratio"] = typec_info["effective_detour_ratio"]
            row["ab_stub_mm"] = typec_info["ab_stub_mm"]
        if conn_bridge_exempt:
            row["connector_pin_bridge_exempt"] = True
        if local_rc_hop_exempt:
            row["local_rc_hop_exempt"] = True
        if exempted_u_turns:
            row["exempted_u_turns"] = exempted_u_turns
        if exempted_pretzels:
            row["exempted_pretzels"] = exempted_pretzels
        net_rows.append(row)
        total_length += actual
        total_mst += mst
        total_vias += vcnt

    matched_bus_info = _exempt_matched_parallel_buses(net_rows, min_ratio=min_ratio)
    flagged = [r for r in net_rows if r["flagged"]]

    flagged.sort(
        key=lambda r: (
            -r["extra_mm"],
            -(r["detour_ratio"] or 0.0),
            -len(r["u_turns"]),
            -len(r["pretzels"]),
            r["net"],
        )
    )
    return {
        "ok": len(flagged) == 0,
        "flagged_count": len(flagged),
        "parallel_power_bus_count": len(parallel_power_bus_info),
        "parallel_power_bus_info": parallel_power_bus_info,
        "typec_ab_bridge_count": len(typec_ab_bridge_info),
        "typec_ab_bridge_info": typec_ab_bridge_info,
        "matched_parallel_bus_count": len(matched_bus_info),
        "matched_parallel_bus_info": matched_bus_info,
        "total_nets": len(net_rows),
        "total_length_mm": round(total_length, 3),
        "total_mst_mm": round(total_mst, 3),
        "total_vias": total_vias,
        "gnd_vias_excluded": gnd_vias_excluded_flag,
        "skip_nets": sorted(skip),
        "thresholds": {
            "min_ratio": float(min_ratio),
            "min_extra_mm": float(min_extra_mm),
            "min_u_turn_mm": float(min_u_turn_mm),
            "max_branch_turn_deg": float(max_branch_turn_deg),
            "min_reversals": int(min_reversals),
            "max_branch_segs": int(max_branch_segs),
        },
        "flagged": flagged,
        "nets": net_rows,
    }
