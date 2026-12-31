"""Headless per-layer copper and composite PCB renderer using matplotlib Agg.

Produces crisp, high-contrast dark-background engineering PNGs directly from
``board.json`` (and optional ``scenario.json`` overlays) with zero GUI or web
server requirement:

- Board outline, internal cutouts, and NPTH holes (round and capsule slots)
- Layer-filtered pads (SMD on owning layer, plated TH on every layer in stackup)
- Translucent copper regions/polygons preserving anti-pad holes so traces show through
- True-width round-capped tracks and discretized circular arcs in mm coordinates
- Vias respecting blind/buried layer span (gold annular ring + dark drill hole)
- Single-layer, composite, zoomed ROI, and unified-scale side-by-side comparison views

All coordinates follow canonical ``pcbtwin`` conventions (mm, +Y upward).
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

import numpy as np
from shapely.geometry import Polygon
from shapely.geometry.polygon import orient

from pcbtwin.checks._geom import (
    arc_polyline,
    board_layers,
    effective_pad_geoms,
    iter_merged_primitives,
    region_polygon,
    via_span,
)

# High-contrast dark-slate PCB copper palette
_FIG_BG = "#070B14"
_AX_BG = "#0B1120"
_SUBSTRATE_FILL = "#131B2E"
_OUTLINE_COLOR = "#E2E8F0"
_CUTOUT_EDGE = "#94A3B8"
_GRID_COLOR = "#1E293B"
_TEXT_PRIMARY = "#F1F5F9"
_TEXT_MUTED = "#94A3B8"
_VIA_RING_COLOR = "#FACC15"
_VIA_EDGE_COLOR = "#FEF08A"
_TH_RIM_COLOR = "#EAB308"

_TOP_COLOR = "#EF4444"
_BOT_COLOR = "#3B82F6"
_INNER_COLORS: tuple[str, ...] = (
    "#10B981",  # emerald green (e.g. L2)
    "#A855F7",  # purple (e.g. L3)
    "#F97316",  # orange
    "#06B6D4",  # cyan
    "#EC4899",  # pink
    "#84CC16",  # lime
)


def _layer_color_map(layers: list[str]) -> dict[str, str]:
    """Assign deterministic high-contrast copper colors for an ordered stackup."""
    colors: dict[str, str] = {}
    n = len(layers)
    inner_idx = 0
    for i, lay in enumerate(layers):
        up = lay.upper()
        if i == 0 or up == "TOP":
            colors[lay] = _TOP_COLOR
        elif (n > 1 and i == n - 1) or up == "BOT":
            colors[lay] = _BOT_COLOR
        else:
            colors[lay] = _INNER_COLORS[inner_idx % len(_INNER_COLORS)]
            inner_idx += 1
    return colors


def _poly_ring_from_spec(spec: Any) -> list[tuple[float, float]]:
    if isinstance(spec, dict):
        raw = spec.get("poly") or spec.get("pts") or spec.get("outline") or []
    else:
        raw = spec or []
    pts: list[tuple[float, float]] = []
    if not isinstance(raw, (list, tuple)):
        return pts
    for pt in raw:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            try:
                pts.append((float(pt[0]), float(pt[1])))
            except (TypeError, ValueError):
                continue
    return pts


def _extract_npth_polys(board: dict[str, Any]) -> list[Polygon]:
    """Build Shapely polygons for round and capsule-slot NPTH holes."""
    from shapely.geometry import LineString, Point

    polys: list[Polygon] = []
    for nh in board.get("npth_holes") or []:
        if not isinstance(nh, dict):
            continue
        try:
            hx = float(nh["x"])
            hy = float(nh["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if (
            str(nh.get("hole_shape") or "").lower() == "slot"
            and nh.get("slot_length") is not None
            and nh.get("slot_width") is not None
        ):
            try:
                sl = float(nh["slot_length"])
                sw = float(nh["slot_width"])
                srot = math.radians(float(nh.get("slot_rot") or 0.0))
                if sw > 1e-6 and sl > 1e-6:
                    half = max(0.0, (sl - sw) * 0.5)
                    dx, dy = half * math.cos(srot), half * math.sin(srot)
                    polys.append(
                        LineString([(hx - dx, hy - dy), (hx + dx, hy + dy)]).buffer(
                            sw * 0.5, quad_segs=16
                        )
                    )
                    continue
            except (TypeError, ValueError):
                pass
        try:
            r = float(nh["r"]) if nh.get("r") is not None else float(nh.get("dia", 0.0)) * 0.5
        except (TypeError, ValueError):
            continue
        if r > 1e-6:
            polys.append(Point(hx, hy).buffer(r, quad_segs=20))
    return polys


def _pad_drill_key(pad: dict[str, Any]) -> tuple[Any, ...] | None:
    """Return an unambiguous geometric dedup key for a plated through-hole pad drill."""
    if not pad.get("th"):
        return None
    hole = float(pad.get("hole", 0.0) or 0.0)
    if hole <= 1e-6:
        return None
    c = pad.get("c")
    if not isinstance(c, (list, tuple)) or len(c) < 2:
        return None
    cx, cy = float(c[0]), float(c[1])
    if str(pad.get("hole_shape") or "").lower() == "slot":
        sl = float(pad.get("slot_length", 0.0) or 0.0)
        sw = float(pad.get("slot_width", 0.0) or 0.0)
        if sl > sw > 1e-6:
            srot = float(pad.get("slot_rot", pad.get("arot", 0.0)) or 0.0)
            srot_mod = round(srot % 180.0, 4) % 180.0
            return (
                round(cx, 6),
                round(cy, 6),
                round(hole, 6),
                "slot",
                round(sl, 6),
                round(sw, 6),
                srot_mod,
            )
    return (round(cx, 6), round(cy, 6), round(hole, 6), "round")


def _pad_drill_poly(pad: dict[str, Any]) -> Polygon | None:
    """Build drill hole Shapely polygon for a plated through-hole pad (round or slot)."""
    from shapely.geometry import LineString, Point

    if not pad.get("th"):
        return None
    hole = float(pad.get("hole", 0.0) or 0.0)
    if hole <= 1e-6:
        return None
    cx, cy = float(pad["c"][0]), float(pad["c"][1])
    if str(pad.get("hole_shape") or "").lower() == "slot":
        sl = float(pad.get("slot_length", 0.0) or 0.0)
        sw = float(pad.get("slot_width", 0.0) or 0.0)
        if sl > sw > 1e-6:
            srot = math.radians(float(pad.get("slot_rot", pad.get("arot", 0.0)) or 0.0))
            half = max(0.0, (sl - sw) * 0.5)
            dx, dy = half * math.cos(srot), half * math.sin(srot)
            return LineString([(cx - dx, cy - dy), (cx + dx, cy + dy)]).buffer(
                sw * 0.5, quad_segs=12
            )
    return Point(cx, cy).buffer(hole * 0.5, quad_segs=16)


def _iter_polygons(geom: Any) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom] if geom.area > 1e-9 else []
    if hasattr(geom, "geoms"):
        out: list[Polygon] = []
        for sub in geom.geoms:
            out.extend(_iter_polygons(sub))
        return out
    return []


def _shapely_poly_to_mpl_path(poly: Polygon, mpl_path_cls: Any) -> Any | None:
    """Convert a Shapely Polygon (with optional holes) into a winding-safe matplotlib Path."""
    if poly is None or poly.is_empty:
        return None
    op = orient(poly, sign=1.0)
    ext = list(op.exterior.coords)
    if len(ext) < 4:
        return None
    verts: list[tuple[float, float]] = [(float(x), float(y)) for x, y in ext]
    codes: list[int] = [mpl_path_cls.MOVETO] + [mpl_path_cls.LINETO] * (len(ext) - 2) + [mpl_path_cls.CLOSEPOLY]
    for interior in op.interiors:
        ring = list(interior.coords)
        if len(ring) < 4:
            continue
        verts.extend((float(x), float(y)) for x, y in ring)
        codes.extend([mpl_path_cls.MOVETO] + [mpl_path_cls.LINETO] * (len(ring) - 2) + [mpl_path_cls.CLOSEPOLY])
    return mpl_path_cls(np.asarray(verts, dtype=float), np.asarray(codes, dtype=np.uint8))


def _circle_verts(cx: float, cy: float, r: float, n: int = 24) -> np.ndarray:
    ang = np.linspace(0.0, 2.0 * math.pi, n, endpoint=False)
    return np.column_stack((cx + r * np.cos(ang), cy + r * np.sin(ang)))


def _prepare_board_data(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    placements: dict[str, Any] | None = None,
) -> dict[str, Any]:
    layers = board_layers(board)
    pads = effective_pad_geoms(board, placements=placements)
    tracks, vias, arcs, regions = iter_merged_primitives(board, route)
    outline_ring = _poly_ring_from_spec(board.get("outline"))
    cutout_rings = [r for r in (_poly_ring_from_spec(c) for c in (board.get("cutouts") or [])) if len(r) >= 3]
    npth_polys = _extract_npth_polys(board)

    # Pre-resolve region polygons once across layer/composite renders
    reg_entries: list[dict[str, Any]] = []
    for reg in regions:
        poly = region_polygon(reg)
        polys = _iter_polygons(poly)
        if polys:
            reg_entries.append({"layer": str(reg["layer"]), "net": str(reg.get("net") or ""), "polys": polys})

    # Pre-discretize arcs once
    arc_entries: list[dict[str, Any]] = []
    for arc in arcs:
        pts = arc_polyline(arc["cx"], arc["cy"], arc["r"], arc["sa"], arc["ea"], steps_per_90=10)
        if len(pts) >= 2:
            arc_entries.append(
                {
                    "layer": str(arc["layer"]),
                    "net": str(arc.get("net") or ""),
                    "w": float(arc["w"]),
                    "pts": pts,
                }
            )

    # Pre-resolve via spans
    via_entries: list[dict[str, Any]] = []
    for v in vias:
        span = set(via_span(v, layers))
        via_entries.append(
            {
                "x": float(v["x"]),
                "y": float(v["y"]),
                "d": float(v.get("d", 0.30)),
                "h": float(v.get("h", 0.15)),
                "net": str(v.get("net") or ""),
                "span": span,
            }
        )

    # Compute bounding box spanning outline AND copper (so protruding defects stay visible!)
    xs: list[float] = [p[0] for p in outline_ring]
    ys: list[float] = [p[1] for p in outline_ring]
    for ring in cutout_rings:
        xs.extend(p[0] for p in ring)
        ys.extend(p[1] for p in ring)
    for t in tracks:
        w2 = float(t["w"]) * 0.5
        for px, py in t["pts"]:
            xs.extend((px - w2, px + w2))
            ys.extend((py - w2, py + w2))
    for a in arc_entries:
        w2 = a["w"] * 0.5
        for px, py in a["pts"]:
            xs.extend((px - w2, px + w2))
            ys.extend((py - w2, py + w2))
    for v in via_entries:
        vr = v["d"] * 0.5
        xs.extend((v["x"] - vr, v["x"] + vr))
        ys.extend((v["y"] - vr, v["y"] + vr))
    for p in pads:
        b = p["g"].bounds
        xs.extend((b[0], b[2]))
        ys.extend((b[1], b[3]))
    if not xs or not ys:
        bounds = (-10.0, -10.0, 10.0, 10.0)
    else:
        bounds = (min(xs), min(ys), max(xs), max(ys))

    return {
        "layers": layers,
        "pads": pads,
        "tracks": tracks,
        "arcs": arc_entries,
        "vias": via_entries,
        "regions": reg_entries,
        "outline_ring": outline_ring,
        "cutout_rings": cutout_rings,
        "npth_polys": npth_polys,
        "bounds": bounds,
        "title": str(board.get("title") or ""),
    }


def _track_length_mm(tracks: list[dict[str, Any]], arcs: list[dict[str, Any]]) -> float:
    total = 0.0
    for t in tracks:
        pts = t["pts"]
        for i in range(len(pts) - 1):
            total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
    for a in arcs:
        pts = a["pts"]
        for i in range(len(pts) - 1):
            total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
    return total


def _layer_counts(data: dict[str, Any], target: str) -> dict[str, Any]:
    if target == "composite":
        tracks = data["tracks"]
        arcs = data["arcs"]
        vias = data["vias"]
        regions = data["regions"]
        pads = data["pads"]
    else:
        t_up = target.upper()
        tracks = [t for t in data["tracks"] if str(t["layer"]).upper() == t_up]
        arcs = [a for a in data["arcs"] if a["layer"].upper() == t_up]
        vias = [v for v in data["vias"] if any(s.upper() == t_up for s in v["span"])]
        regions = [r for r in data["regions"] if r["layer"].upper() == t_up]
        pads = [p for p in data["pads"] if any(str(s).upper() == t_up for s in p["layers"])]
    return {
        "tracks": len(tracks),
        "arcs": len(arcs),
        "vias": len(vias),
        "regions": len(regions),
        "pads": len(pads),
        "track_len_mm": round(_track_length_mm(tracks, arcs), 2),
    }


def _resolve_requested_layers(
    layers_arg: list[str] | str | None,
    board_layer_order: list[str],
) -> list[str]:
    """Normalize requested layer names against stackup order, keeping 'composite' canonical."""
    if layers_arg is None:
        return [*board_layer_order, "composite"]
    if isinstance(layers_arg, str):
        raw_items = [tok.strip() for tok in layers_arg.split(",") if tok.strip()]
    else:
        raw_items = []
        for item in layers_arg:
            raw_items.extend(tok.strip() for tok in str(item).split(",") if tok.strip())
    if not raw_items:
        return [*board_layer_order, "composite"]
    by_upper = {lay.upper(): lay for lay in board_layer_order}
    out: list[str] = []
    seen: set[str] = set()
    for tok in raw_items:
        up = tok.upper()
        if up in ("COMPOSITE", "ALL"):
            canon = "composite"
        else:
            canon = by_upper.get(up, tok)
        if canon not in seen:
            seen.add(canon)
            out.append(canon)
    return out


def _draw_board_panel(
    ax: Any,
    data: dict[str, Any],
    target: str,
    color_map: dict[str, str],
    xlim: tuple[float, float],
    ylim: tuple[float, float],
    mm_to_pt: float,
    panel_title: str,
) -> dict[str, Any]:
    """Draw one PCB copper panel (single layer or composite) onto ``ax``."""
    from matplotlib.collections import LineCollection, PolyCollection
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MplPath

    ax.set_facecolor(_AX_BG)
    ax.set_xlim(xlim)
    ax.set_ylim(ylim)
    ax.set_aspect("equal", adjustable="box")
    ax.grid(True, color=_GRID_COLOR, linewidth=0.5, linestyle="--", alpha=0.55, zorder=0)
    ax.tick_params(colors=_TEXT_MUTED, labelsize=7.5)
    for spine in ax.spines.values():
        spine.set_edgecolor("#334155")
        spine.set_linewidth(0.8)

    # 1. Board substrate (with internal cutouts punched out) + outline border
    outline_ring = data["outline_ring"]
    cutout_rings = data["cutout_rings"]
    if len(outline_ring) >= 3:
        sub_poly = Polygon(outline_ring).buffer(0)
        for cring in cutout_rings:
            cp = Polygon(cring).buffer(0)
            if not cp.is_empty:
                sub_poly = sub_poly.difference(cp)
        for p in _iter_polygons(sub_poly):
            mp = _shapely_poly_to_mpl_path(p, MplPath)
            if mp is not None:
                ax.add_patch(
                    PathPatch(
                        mp,
                        facecolor=_SUBSTRATE_FILL,
                        edgecolor=_OUTLINE_COLOR,
                        linewidth=1.15,
                        zorder=1,
                    )
                )
        # Ensure cutout borders remain crisp even when overlapping copper
        for cring in cutout_rings:
            cp = Polygon(cring).buffer(0)
            for p in _iter_polygons(cp):
                mp = _shapely_poly_to_mpl_path(p, MplPath)
                if mp is not None:
                    ax.add_patch(
                        PathPatch(
                            mp,
                            facecolor=_FIG_BG,
                            edgecolor=_CUTOUT_EDGE,
                            linewidth=0.85,
                            linestyle="--",
                            zorder=18,
                        )
                    )

    is_composite = target == "composite"
    layers_order = data["layers"]
    if is_composite:
        # Draw BOT first, then inner layers bottom-to-top, then TOP on top
        draw_layers = list(reversed(layers_order))
        reg_alpha = 0.20
        pad_alpha = 0.78
        trk_alpha = 0.85
    else:
        t_up = target.upper()
        matched = [lay for lay in layers_order if lay.upper() == t_up]
        draw_layers = matched if matched else [target]
        reg_alpha = 0.34
        pad_alpha = 0.92
        trk_alpha = 0.96

    # 2. Copper regions/polygons, tracks/arcs, and layer-filtered pads
    th_drill_verts: list[np.ndarray] = []
    seen_th_drills: set[tuple[Any, ...]] = set()
    for li, lay in enumerate(draw_layers):
        l_up = lay.upper()
        col = color_map.get(lay, _INNER_COLORS[li % len(_INNER_COLORS)])
        z_base = 3.0 + li * 3.0

        # Regions (translucent fills with proper anti-pad holes)
        for reg in data["regions"]:
            if reg["layer"].upper() != l_up:
                continue
            for poly in reg["polys"]:
                mp = _shapely_poly_to_mpl_path(poly, MplPath)
                if mp is not None:
                    ax.add_patch(
                        PathPatch(
                            mp,
                            facecolor=col,
                            alpha=reg_alpha,
                            edgecolor=col,
                            linewidth=0.45,
                            zorder=z_base,
                        )
                    )

        # Tracks + discretized arcs at exact data-unit mm width
        segs: list[list[tuple[float, float]]] = []
        lws: list[float] = []
        for t in data["tracks"]:
            if str(t["layer"]).upper() != l_up:
                continue
            pts = t["pts"]
            lw = max(0.35, float(t["w"]) * mm_to_pt)
            for i in range(len(pts) - 1):
                segs.append([pts[i], pts[i + 1]])
                lws.append(lw)
        for a in data["arcs"]:
            if a["layer"].upper() != l_up:
                continue
            pts = a["pts"]
            lw = max(0.35, a["w"] * mm_to_pt)
            segs.append(pts)
            lws.append(lw)
        if segs:
            lc = LineCollection(
                segs,
                linewidths=lws,
                colors=col,
                alpha=trk_alpha,
                capstyle="round",
                joinstyle="round",
                zorder=z_base + 1.0,
            )
            ax.add_collection(lc)

        # Pads on this layer (SMD on owning layer + TH on every layer)
        smd_verts: list[np.ndarray] = []
        th_verts: list[np.ndarray] = []
        for pad in data["pads"]:
            if not any(str(s).upper() == l_up for s in pad["layers"]):
                continue
            for poly in _iter_polygons(pad["g"]):
                coords = np.asarray(poly.exterior.coords, dtype=float)
                if pad.get("th"):
                    th_verts.append(coords)
                else:
                    smd_verts.append(coords)
            if pad.get("th"):
                dkey = _pad_drill_key(pad)
                if dkey is not None and dkey not in seen_th_drills:
                    seen_th_drills.add(dkey)
                    dpoly = _pad_drill_poly(pad)
                    for dp in _iter_polygons(dpoly):
                        th_drill_verts.append(np.asarray(dp.exterior.coords, dtype=float))
        if smd_verts:
            ax.add_collection(
                PolyCollection(
                    smd_verts,
                    facecolors=col,
                    edgecolors="#FFFFFF" if not is_composite else col,
                    linewidths=0.3 if not is_composite else 0.15,
                    alpha=pad_alpha,
                    zorder=z_base + 1.5,
                )
            )
        if th_verts:
            ax.add_collection(
                PolyCollection(
                    th_verts,
                    facecolors=col if not is_composite else _TH_RIM_COLOR,
                    edgecolors=_TH_RIM_COLOR,
                    linewidths=0.55,
                    alpha=0.90 if not is_composite else 0.85,
                    zorder=z_base + 1.7,
                )
            )

    # 3. NPTH holes & TH pad drill holes
    npth_verts: list[np.ndarray] = []
    for npoly in data["npth_polys"]:
        for p in _iter_polygons(npoly):
            npth_verts.append(np.asarray(p.exterior.coords, dtype=float))
    if npth_verts:
        ax.add_collection(
            PolyCollection(
                npth_verts,
                facecolors=_FIG_BG,
                edgecolors=_CUTOUT_EDGE,
                linewidths=0.8,
                zorder=19.0,
            )
        )
    if th_drill_verts:
        ax.add_collection(
            PolyCollection(
                th_drill_verts,
                facecolors=_FIG_BG,
                edgecolors="none",
                zorder=20.0,
            )
        )

    # 4. Vias (annular pad + drill hole) filtered by blind/buried layer span
    if is_composite:
        active_vias = data["vias"]
    else:
        t_up = target.upper()
        active_vias = [v for v in data["vias"] if any(s.upper() == t_up for s in v["span"])]
    if active_vias:
        via_outer = [_circle_verts(v["x"], v["y"], max(v["d"] * 0.5, 0.03), 20) for v in active_vias]
        via_inner = [_circle_verts(v["x"], v["y"], max(v["h"] * 0.5, 0.015), 16) for v in active_vias if v["h"] > 1e-6]
        ax.add_collection(
            PolyCollection(
                via_outer,
                facecolors=_VIA_RING_COLOR,
                edgecolors=_VIA_EDGE_COLOR,
                linewidths=0.25,
                alpha=0.95,
                zorder=21.0,
            )
        )
        if via_inner:
            ax.add_collection(
                PolyCollection(
                    via_inner,
                    facecolors=_FIG_BG,
                    edgecolors="none",
                    zorder=22.0,
                )
            )

    # 5. Re-draw crisp board outline on top (hairline) so edge protrusions stand out vividly
    if len(outline_ring) >= 3:
        ox = [p[0] for p in outline_ring] + [outline_ring[0][0]]
        oy = [p[1] for p in outline_ring] + [outline_ring[0][1]]
        ax.plot(ox, oy, color=_OUTLINE_COLOR, linewidth=0.95, alpha=0.88, zorder=23.0)

    counts = _layer_counts(data, target)
    sub = (
        f"{counts['tracks']} trk ({counts['track_len_mm']:.1f} mm) | "
        f"{counts['arcs']} arc | {counts['vias']} via | "
        f"{counts['regions']} reg | {counts['pads']} pad"
    )
    ax.set_title(
        f"{panel_title}\n{sub}",
        color=_TEXT_PRIMARY,
        fontsize=9.5,
        fontweight="bold",
        pad=7,
    )
    ax.set_xlabel("X (mm)", color=_TEXT_MUTED, fontsize=7.5, labelpad=2)
    ax.set_ylabel("Y (mm)", color=_TEXT_MUTED, fontsize=7.5, labelpad=2)
    return counts


def _render_single_output(
    out_path: Path,
    left_data: dict[str, Any],
    right_data: dict[str, Any] | None,
    target: str,
    left_title: str,
    right_title: str,
    color_map: dict[str, str],
    all_layers: list[str],
    *,
    dpi: int,
    zoom: tuple[float, float, float, float] | None,
) -> dict[str, Any]:
    """Render one PNG (single board or side-by-side comparison) with exact mm-to-pt scaling."""
    import matplotlib

    matplotlib.use("Agg", force=True)
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    if zoom is not None:
        x0, y0, x1, y1 = zoom
        xlim = (float(x0), float(x1))
        ylim = (float(y0), float(y1))
    else:
        b0 = left_data["bounds"]
        if right_data is not None:
            b1 = right_data["bounds"]
            bx0, by0 = min(b0[0], b1[0]), min(b0[1], b1[1])
            bx1, by1 = max(b0[2], b1[2]), max(b0[3], b1[3])
        else:
            bx0, by0, bx1, by1 = b0
        pad_x = max(1.0, (bx1 - bx0) * 0.05)
        pad_y = max(1.0, (by1 - by0) * 0.05)
        xlim = (bx0 - pad_x, bx1 + pad_x)
        ylim = (by0 - pad_y, by1 + pad_y)

    span_x = max(1e-3, xlim[1] - xlim[0])
    span_y = max(1e-3, ylim[1] - ylim[0])
    aspect = span_x / span_y

    # Size each data axis analytically so mm_to_pt is exact with zero aspect distortion
    panel_h_in = 5.4
    panel_w_in = max(3.6, min(8.2, panel_h_in * aspect))
    if panel_w_in == 8.2 and aspect > 0:
        panel_h_in = max(3.0, panel_w_in / aspect)
    elif panel_w_in == 3.6 and aspect > 0:
        panel_h_in = min(7.6, panel_w_in / aspect)

    pad_left_in = 0.68
    pad_right_in = 0.30
    pad_top_in = 0.88
    pad_bot_in = 0.78
    gap_in = 0.72 if right_data is not None else 0.0

    n_panels = 2 if right_data is not None else 1
    fig_w_in = pad_left_in + n_panels * panel_w_in + gap_in + pad_right_in
    fig_h_in = pad_bot_in + panel_h_in + pad_top_in

    fig = Figure(figsize=(fig_w_in, fig_h_in), dpi=dpi, facecolor=_FIG_BG)
    canvas = FigureCanvasAgg(fig)
    mm_to_pt = (panel_w_in * 72.0) / span_x

    ax_l = fig.add_axes(
        [pad_left_in / fig_w_in, pad_bot_in / fig_h_in, panel_w_in / fig_w_in, panel_h_in / fig_h_in]
    )
    layer_label = "COMPOSITE (ALL COPPER)" if target == "composite" else target
    left_counts = _draw_board_panel(
        ax_l,
        left_data,
        target,
        color_map,
        xlim,
        ylim,
        mm_to_pt,
        f"{left_title} — {layer_label}",
    )

    right_counts: dict[str, Any] | None = None
    if right_data is not None:
        rx = pad_left_in + panel_w_in + gap_in
        ax_r = fig.add_axes([rx / fig_w_in, pad_bot_in / fig_h_in, panel_w_in / fig_w_in, panel_h_in / fig_h_in])
        right_counts = _draw_board_panel(
            ax_r,
            right_data,
            target,
            color_map,
            xlim,
            ylim,
            mm_to_pt,
            f"{right_title} — {layer_label}",
        )

    # Compact legend along bottom edge (wrap cleanly on narrow portrait boards)
    handles: list[Any] = []
    if target == "composite":
        for lay in all_layers:
            handles.append(Patch(facecolor=color_map.get(lay, _TEXT_MUTED), edgecolor="none", label=lay))
    else:
        col = color_map.get(target, _TOP_COLOR)
        handles.append(Patch(facecolor=col, edgecolor="none", label=f"{target} SMD"))
        handles.append(Patch(facecolor=col, edgecolor=_TH_RIM_COLOR, linewidth=1.0, label="TH pad"))
    handles.append(
        Line2D([0], [0], marker="o", color="none", markerfacecolor=_VIA_RING_COLOR, markeredgecolor=_VIA_EDGE_COLOR, markersize=6, label="Via")
    )
    handles.append(
        Patch(facecolor=_FIG_BG, edgecolor=_OUTLINE_COLOR, linewidth=1.0, label="Outline/NPTH")
    )
    max_cols = 3 if fig_w_in < 5.4 else (4 if fig_w_in < 6.8 else 7)
    legend_cols = min(len(handles), max_cols)
    legend_rows = math.ceil(len(handles) / max(1, legend_cols))
    extra_bot_in = 0.24 * max(0, legend_rows - 1)
    if extra_bot_in > 0.0:
        fig_h_in += extra_bot_in
        pad_bot_in += extra_bot_in
        fig.set_size_inches(fig_w_in, fig_h_in)
        ax_l.set_position(
            [pad_left_in / fig_w_in, pad_bot_in / fig_h_in, panel_w_in / fig_w_in, panel_h_in / fig_h_in]
        )
        if right_data is not None:
            rx = pad_left_in + panel_w_in + gap_in
            ax_r.set_position(
                [rx / fig_w_in, pad_bot_in / fig_h_in, panel_w_in / fig_w_in, panel_h_in / fig_h_in]
            )
    fig.legend(
        handles=handles,
        loc="lower center",
        ncol=legend_cols,
        frameon=True,
        facecolor="#0F172A",
        edgecolor="#334155",
        labelcolor=_TEXT_PRIMARY,
        fontsize=7.6,
        columnspacing=1.1,
        handletextpad=0.5,
        bbox_to_anchor=(0.5, 0.012),
    )

    zoom_str = (
        f"  |  zoom [{zoom[0]:.2f}, {zoom[1]:.2f}]..[{zoom[2]:.2f}, {zoom[3]:.2f}] mm"
        if zoom is not None
        else ""
    )
    sup = f"pcbtwin route-render  |  {layer_label}{zoom_str}"
    fig.suptitle(sup, color=_TEXT_MUTED, fontsize=8.5, y=0.985)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.print_png(str(out_path))
    raw = out_path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    w_px = int(round(fig_w_in * dpi))
    h_px = int(round(fig_h_in * dpi))
    entry: dict[str, Any] = {
        "layer": target,
        "path": str(out_path.resolve()),
        "width_px": w_px,
        "height_px": h_px,
        "bytes": len(raw),
        "sha256": sha,
        "counts": left_counts,
    }
    if right_counts is not None:
        entry["compare_counts"] = right_counts
    return entry


def render_route_layers(
    board: dict[str, Any],
    *,
    out_dir: str | Path | None = None,
    out_file: str | Path | None = None,
    layers: list[str] | str | None = None,
    layer: str | None = None,
    route: dict[str, Any] | None = None,
    placements: dict[str, Any] | None = None,
    compare_board: dict[str, Any] | None = None,
    compare_route: dict[str, Any] | None = None,
    compare_placements: dict[str, Any] | None = None,
    titles: tuple[str, str] | None = None,
    dpi: int = 180,
    zoom: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Render per-layer copper PNG(s) and/or a composite PCB copper image headlessly.

    Supports either ``out_dir`` (writes ``<layer>.png`` per requested layer) or
    ``out_file`` (writes one image for ``layer``, defaulting to ``"composite"``).
    When ``compare_board`` is provided, renders unified-scale Left | Right panels.
    """
    if dpi < 48 or dpi > 600:
        raise ValueError(f"dpi must be within [48, 600], got {dpi}")
    if zoom is not None:
        x0, y0, x1, y1 = zoom
        if not (x1 > x0 and y1 > y0):
            raise ValueError(f"zoom must satisfy x1 > x0 and y1 > y0, got {zoom}")
    if out_dir is None and out_file is None:
        raise ValueError("Provide either out_dir or out_file")

    left_data = _prepare_board_data(board, route=route, placements=placements)
    right_data = (
        _prepare_board_data(compare_board, route=compare_route, placements=compare_placements)
        if compare_board is not None
        else None
    )

    all_layers: list[str] = list(left_data["layers"])
    if right_data is not None:
        seen_u = {lay.upper() for lay in all_layers}
        for lay in right_data["layers"]:
            if lay.upper() not in seen_u:
                seen_u.add(lay.upper())
                all_layers.append(lay)
    color_map = _layer_color_map(all_layers)

    if titles is not None:
        left_title, right_title = titles[0], titles[1]
    else:
        left_title = left_data["title"] or ("Left" if right_data is not None else "Board")
        right_title = (right_data["title"] or "Right") if right_data is not None else ""

    outputs: list[dict[str, Any]] = []
    if out_file is not None and out_dir is None:
        req = _resolve_requested_layers(layer or "composite", all_layers)
        target = req[0]
        outputs.append(
            _render_single_output(
                Path(out_file),
                left_data,
                right_data,
                target,
                left_title,
                right_title,
                color_map,
                all_layers,
                dpi=dpi,
                zoom=zoom,
            )
        )
        req_layers = [target]
    else:
        assert out_dir is not None
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        req_layers = _resolve_requested_layers(layers if layers is not None else layer, all_layers)
        for target in req_layers:
            fname = "composite.png" if target == "composite" else f"{target}.png"
            outputs.append(
                _render_single_output(
                    out_root / fname,
                    left_data,
                    right_data,
                    target,
                    left_title,
                    right_title,
                    color_map,
                    all_layers,
                    dpi=dpi,
                    zoom=zoom,
                )
            )

    return {
        "ok": True,
        "compare": right_data is not None,
        "dpi": dpi,
        "zoom": list(zoom) if zoom is not None else None,
        "layers": req_layers,
        "outputs": outputs,
    }
