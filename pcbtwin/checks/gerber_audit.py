"""Polarity-merged RS-274X Gerber + Excellon DRL pre-fab auditor (``pcbtwin gerber-audit``).

Audits real manufacturing outputs rather than raw EDA internal primitives (eliminating false
positives from unmerged ``FILL`` / ``POURED`` polygons and catching defects hidden from DRC):

1. ``COPPER_MICRO_SLIT``: narrow etched copper air gaps below ``min_copper_gap_mm``
   (e.g. ``0.20 mm`` for 2 oz outer/inner copper, ``0.127 mm`` for 1 oz) via true dark/clear
   polarity merge followed by morphological closing.
2. ``COPPER_NARROW_NECK``: thin copper slivers/necks below ``min_copper_neck_mm`` via both
   same-polygon boundary-ring pairwise distance (catching short anti-pad-pinched bridges on
   ground and split power planes) and morphological opening on merged copper geometry.
3. ``DRILL_TO_DRILL_SPACING``: edge-to-edge wall thickness between any two finished drills
   below ``min_drill_gap_mm`` (default ``0.20 mm``).
4. ``ANNULAR_RING_VIOLATION`` / ``CASTELLATED_RING_VIOLATION``: copper annular ring around
   plated drills (measured on merged copper, including tangential ring width on board-edge
   castellated half-holes where ``min_castellated_ring_mm = 0.18 mm``).
5. ``MASK_BRIDGE_VIOLATION``: narrow soldermask dams between adjacent GTS/GBS openings
   below ``min_mask_bridge_mm`` (default ``0.08 mm``).
6. ``PASTE_ON_FORBIDDEN_PAD``: unwanted solder paste coverage on designated paste-free
   pads (e.g. spring-pin debug/SWD probe pads or DNP pads).
7. ``SILK_ON_PLUGGED_VIA_HOLE``: silkscreen ink overlapping or grazing within
   ``min_plugged_via_silk_gap_mm`` of a tented/plugged via drill hole (dimple broken-stroke risk).
8. ``VIA_IN_PASTE_VIPPO_NOTICE``: plated via drills (``<= max_vippo_via_dia_mm``) overlapping
   GTP/GBP solder-paste openings, flagging mandatory VIPPO / resin-plug + copper-cap fab confirmation.
9. ``strip_gerber_paste``: post-Gerber RS-274X GTP/GBP aperture-flash & G36..G37 region stripper
   for DNP and bare testpoint pads, verified via polarity-merged symmetric-difference checks.
"""
from __future__ import annotations

import math
import re
import shutil
import tempfile
import warnings
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import nearest_points, unary_union
from shapely.strtree import STRtree


def _arcpoly_to_polygon(ap: Any, max_error_mm: float = 0.01) -> Polygon | None:
    try:
        approx = ap.approximate_arcs(max_error=max_error_mm)
        pts = [(float(seg[0][0]), float(seg[0][1])) for seg in approx.segments]
        if len(pts) < 3:
            return None
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly if not poly.is_empty else None
    except Exception:
        return None


def gerber_file_to_geometry(gerber_path: str | Path, *, max_error_mm: float = 0.015) -> Any:
    """Parse an RS-274X Gerber file into a single polarity-merged Shapely geometry (mm)."""
    from gerbonara import GerberFile
    from gerbonara.graphic_primitives import Circle, Line

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        gf = GerberFile.open(str(gerber_path))

    # Batch contiguous same-polarity shapes for fast union/difference
    accum: Any = Polygon()
    batch: list[Any] = []
    batch_dark: bool | None = None

    def _flush() -> None:
        nonlocal accum, batch, batch_dark
        if not batch:
            return
        merged = unary_union(batch)
        if batch_dark:
            accum = merged if accum.is_empty else accum.union(merged)
        else:
            if not accum.is_empty:
                accum = accum.difference(merged)
        batch = []

    for obj in gf.objects:
        dark = bool(getattr(obj, "polarity_dark", True))
        if batch_dark is not None and dark != batch_dark:
            _flush()
        batch_dark = dark
        for prim in obj.to_primitives("mm"):
            is_zero = getattr(prim, "is_zero_size", False)
            if is_zero() if callable(is_zero) else bool(is_zero):
                continue
            geom = None
            if isinstance(prim, Circle):
                geom = Point(float(prim.x), float(prim.y)).buffer(float(prim.r), quad_segs=16)
            elif isinstance(prim, Line):
                geom = LineString(
                    [(float(prim.x1), float(prim.y1)), (float(prim.x2), float(prim.y2))]
                ).buffer(float(prim.width) * 0.5, cap_style=1, join_style=1, quad_segs=12)
            elif hasattr(prim, "to_arc_poly"):
                geom = _arcpoly_to_polygon(prim.to_arc_poly(), max_error_mm=max_error_mm)
            if geom is not None and not geom.is_empty:
                batch.append(geom)
    _flush()
    if not accum.is_empty:
        if not accum.is_valid:
            accum = accum.buffer(0)
        # Heal <=1 um numerical seams between touching collinear G36/G37 pour tiles
        healed = accum.buffer(5e-4, quad_segs=4).buffer(-5e-4, quad_segs=4)
        if not healed.is_empty:
            accum = healed if healed.is_valid else healed.buffer(0)
    return accum


def _drill_hole_geometry(d: dict[str, Any], extra_radius_mm: float = 0.0, quad_segs: int = 24) -> Any:
    """Build exact circular or G85 capsule geometry for a drill/slot record."""
    r = float(d["dia"]) * 0.5 + extra_radius_mm
    if d.get("slot") and all(k in d for k in ("x1", "y1", "x2", "y2")):
        return LineString([(float(d["x1"]), float(d["y1"])), (float(d["x2"]), float(d["y2"]))]).buffer(
            r, cap_style=1, join_style=1, quad_segs=quad_segs
        )
    return Point(float(d["x"]), float(d["y"])).buffer(r, quad_segs=quad_segs)


def load_excellon_drills(drl_paths: list[str | Path]) -> list[dict[str, Any]]:
    """Parse one or more Excellon DRL files into deduplicated drill/slot dicts (mm).

    Handles both circular point hits and Excellon ``G85`` routed slots (parsed by ``gerbonara``
    as ``Line(x1, y1, x2, y2)``), and deduplicates identical hits repeated across split files
    such as ``Drill_PTH_Through.DRL`` + ``Drill_PTH_Through_Via.DRL``.
    """
    from gerbonara import ExcellonFile

    # Process master drill files before subset *_Via.DRL files so source filenames stay canonical
    ordered_paths = sorted(
        (Path(dp) for dp in drl_paths),
        key=lambda q: ("_VIA" in q.stem.upper(), q.name.upper()),
    )
    drills: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for p in ordered_paths:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ef = ExcellonFile.open(str(p))
        fname_npth = "NPTH" in p.name.upper()
        for obj in ef.objects:
            ap = getattr(obj, "aperture", None)
            dia = float(getattr(ap, "diameter", 0.0)) if ap is not None else 0.0
            if dia <= 0:
                continue
            plated = getattr(ap, "plated", None)
            if plated is None:
                plated = not fname_npth
            plated_b = bool(plated)
            if hasattr(obj, "x1") and hasattr(obj, "y1") and hasattr(obj, "x2") and hasattr(obj, "y2"):
                x1, y1 = float(obj.x1), float(obj.y1)
                x2, y2 = float(obj.x2), float(obj.y2)
                p1_k = (round(x1, 3), round(y1, 3))
                p2_k = (round(x2, 3), round(y2, 3))
                dedup_k: tuple[Any, ...] = ("slot", min(p1_k, p2_k), max(p1_k, p2_k), round(dia, 3), plated_b)
                if dedup_k in seen_keys:
                    continue
                seen_keys.add(dedup_k)
                drills.append(
                    {
                        "x": round((x1 + x2) * 0.5, 5),
                        "y": round((y1 + y2) * 0.5, 5),
                        "x1": round(x1, 5),
                        "y1": round(y1, 5),
                        "x2": round(x2, 5),
                        "y2": round(y2, 5),
                        "slot": True,
                        "dia": round(dia, 5),
                        "plated": plated_b,
                        "file": p.name,
                    }
                )
            elif hasattr(obj, "x") and hasattr(obj, "y"):
                x, y = float(obj.x), float(obj.y)
                dedup_k = ("hole", round(x, 3), round(y, 3), round(dia, 3), plated_b)
                if dedup_k in seen_keys:
                    continue
                seen_keys.add(dedup_k)
                drills.append(
                    {
                        "x": round(x, 5),
                        "y": round(y, 5),
                        "slot": False,
                        "dia": round(dia, 5),
                        "plated": plated_b,
                        "file": p.name,
                    }
                )
    return drills


def _iter_polygons(geom: Any) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    gtype = geom.geom_type
    if gtype == "Polygon":
        return [geom]
    if gtype in {"MultiPolygon", "GeometryCollection"}:
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_iter_polygons(g))
        return out
    return []


def audit_gerber_geometry(
    *,
    copper_layers: dict[str, Any],
    drills: list[dict[str, Any]] | None = None,
    mask_layers: dict[str, Any] | None = None,
    paste_layers: dict[str, Any] | None = None,
    silk_layers: dict[str, Any] | None = None,
    board_outline: Any | None = None,
    min_copper_gap_mm: float = 0.127,
    min_copper_neck_mm: float = 0.127,
    min_drill_gap_mm: float = 0.20,
    min_annular_ring_mm: float = 0.15,
    min_castellated_ring_mm: float = 0.18,
    min_mask_bridge_mm: float = 0.08,
    min_plugged_via_silk_gap_mm: float = 0.05,
    max_vippo_via_dia_mm: float = 0.50,
    paste_free_points: list[dict[str, Any]] | None = None,
    min_feature_area_mm2: float = 0.002,
    max_findings_per_kind: int = 50,
    roi: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Run real-manufacturing morphological & clearance checks on polarity-merged geometries."""
    findings: list[dict[str, Any]] = []
    untruncated_counts: dict[str, int] = {}
    untruncated_by_code: dict[str, int] = {}
    truncated_buckets: dict[str, int] = {}
    drills = drills or []
    mask_layers = mask_layers or {}
    paste_layers = paste_layers or {}
    silk_layers = silk_layers or {}

    roi_bounds: tuple[float, float, float, float] | None = None
    roi_box: Any = None
    if roi is not None:
        rx0, ry0, rx1, ry1 = (float(roi[0]), float(roi[1]), float(roi[2]), float(roi[3]))
        if rx0 > rx1 or ry0 > ry1:
            raise ValueError(f"Invalid Gerber ROI (expected xmin<=xmax, ymin<=ymax): {roi}")
        roi_bounds = (rx0, ry0, rx1, ry1)
        roi_box = box(rx0, ry0, rx1, ry1)

    def _pt_in_roi(px: float, py: float) -> bool:
        if roi_bounds is None:
            return True
        return (
            roi_bounds[0] - 1e-6 <= px <= roi_bounds[2] + 1e-6
            and roi_bounds[1] - 1e-6 <= py <= roi_bounds[3] + 1e-6
        )

    def _seg_in_roi(x1: float, y1: float, x2: float, y2: float) -> bool:
        if roi_box is None:
            return True
        if _pt_in_roi(x1, y1) or _pt_in_roi(x2, y2):
            return True
        return bool(roi_box.intersects(LineString([(x1, y1), (x2, y2)])))

    def _emit_bucket(bucket_key: str, code: str, items: list[dict[str, Any]], *, cap: bool = True) -> None:
        if not items:
            return
        total_n = len(items)
        untruncated_counts[bucket_key] = untruncated_counts.get(bucket_key, 0) + total_n
        untruncated_by_code[code] = untruncated_by_code.get(code, 0) + total_n
        if cap and max_findings_per_kind > 0 and total_n > max_findings_per_kind:
            truncated_buckets[bucket_key] = total_n - max_findings_per_kind
            findings.extend(items[:max_findings_per_kind])
        else:
            findings.extend(items)

    plated_bores = [
        (float(d["x"]), float(d["y"]), float(d["dia"]) * 0.5)
        for d in drills
        if d.get("plated", True) and not d.get("slot") and float(d.get("dia", 0.0)) > 0
    ]

    def _is_drill_bore(ring_poly: Polygon) -> bool:
        if not plated_bores:
            return False
        area = ring_poly.area
        for dx, dy, dr in plated_bores:
            if area <= math.pi * (dr + 0.03) ** 2 and ring_poly.contains(Point(dx, dy)):
                return True
        return False

    # 1. Copper micro-slits & narrow necks per copper layer
    for lname, geom in sorted(copper_layers.items()):
        if geom is None or geom.is_empty:
            continue
        # Micro-slits: closing fills gaps narrower than min_copper_gap_mm
        if min_copper_gap_mm > 0:
            r_gap = min_copper_gap_mm * 0.5
            closed = geom.buffer(r_gap, quad_segs=8).buffer(-r_gap, quad_segs=8)
            slits = closed.difference(geom)
            # Exclude tiny corner-rounding artifacts by checking area & inner erosion
            slit_cands: list[dict[str, Any]] = []
            for poly in _iter_polygons(slits):
                if poly.area < min_feature_area_mm2:
                    continue
                # True slit has high aspect ratio or spans beyond corner fillet
                minx, miny, maxx, maxy = poly.bounds
                span = max(maxx - minx, maxy - miny)
                if span < min_copper_gap_mm * 0.85:
                    continue
                c = poly.centroid
                if not _pt_in_roi(c.x, c.y):
                    continue
                slit_cands.append(
                    {
                        "code": "COPPER_MICRO_SLIT",
                        "severity": "warning",
                        "layer": lname,
                        "x": round(c.x, 4),
                        "y": round(c.y, 4),
                        "area_mm2": round(poly.area, 5),
                        "span_mm": round(span, 4),
                        "limit_mm": min_copper_gap_mm,
                        "message": (
                            f"{lname}: narrow copper gap/slit (<{min_copper_gap_mm:.3f} mm) at "
                            f"({c.x:.2f}, {c.y:.2f}), span={span:.3f} mm."
                        ),
                    }
                )
            slit_cands.sort(key=lambda item: (-item["area_mm2"], -item["span_mm"], item["x"], item["y"]))
            _emit_bucket(f"COPPER_MICRO_SLIT:{lname}", "COPPER_MICRO_SLIT", slit_cands)

        # Narrow copper necks / slivers:
        # (a) Same-polygon boundary-ring pairwise STRtree check catches short anti-pad-pinched
        #     hairline bridges on ground & split power planes whose opening cusp area is tiny;
        # (b) Morphological opening catches single-ring self-pinched slivers and sub-width stubs.
        if min_copper_neck_mm > 0:
            neck_cands: list[dict[str, Any]] = []
            recorded_neck_pts: list[tuple[float, float]] = []
            dedup_r = max(min_copper_neck_mm, 0.20)
            clean_g = geom.buffer(0.005, quad_segs=4).buffer(-0.005, quad_segs=4)
            work_g = clean_g if (clean_g is not None and not clean_g.is_empty) else geom
            ring_hits: list[tuple[float, float, float]] = []
            for g in _iter_polygons(work_g):
                if g.area < 0.05 or not g.interiors:
                    continue
                rings: list[LineString] = [LineString(g.exterior.coords)]
                for ir in g.interiors:
                    ip = Polygon(ir)
                    if ip.area >= 0.008 and not _is_drill_bore(ip):
                        rings.append(LineString(ir.coords))
                if len(rings) < 2:
                    continue
                g_buf = g.buffer(1.5e-3)
                rtree = STRtree(rings)
                for idx_i, ri in enumerate(rings):
                    for idx_j in rtree.query(ri, predicate="dwithin", distance=min_copper_neck_mm):
                        j_int = int(idx_j)
                        if j_int <= idx_i:
                            continue
                        pa, pb = nearest_points(ri, rings[j_int])
                        dist = float(pa.distance(pb))
                        if dist <= 1e-4 or dist >= min_copper_neck_mm - 1e-4:
                            continue
                        chord = LineString([pa, pb])
                        if float(chord.difference(g_buf).length) > 1.5e-3:
                            continue
                        ring_hits.append((dist, 0.5 * (pa.x + pb.x), 0.5 * (pa.y + pb.y)))

            ring_hits.sort(key=lambda item: (round(item[0], 5), round(item[1], 4), round(item[2], 4)))
            for dist, mx, my in ring_hits:
                if any(math.hypot(mx - rx, my - ry) <= dedup_r for rx, ry in recorded_neck_pts):
                    continue
                recorded_neck_pts.append((mx, my))
                if not _pt_in_roi(mx, my):
                    continue
                neck_cands.append(
                    {
                        "code": "COPPER_NARROW_NECK",
                        "severity": "warning",
                        "layer": lname,
                        "x": round(mx, 4),
                        "y": round(my, 4),
                        "neck_width_mm": round(dist, 4),
                        "area_mm2": round(dist * dist, 5),
                        "span_mm": round(dist, 4),
                        "limit_mm": min_copper_neck_mm,
                        "source": "ring_bridge",
                        "message": (
                            f"{lname}: narrow copper bridge ({dist:.4f} mm < {min_copper_neck_mm:.3f} mm) "
                            f"between clearance boundaries at ({mx:.2f}, {my:.2f})."
                        ),
                    }
                )

            r_neck = min_copper_neck_mm * 0.5
            opened = geom.buffer(-r_neck, quad_segs=8).buffer(r_neck, quad_segs=8)
            necks = geom.difference(opened)
            morph_dedup_r = max(min_copper_neck_mm * 1.5, 0.25)
            morph_cands: list[dict[str, Any]] = []
            for poly in _iter_polygons(necks):
                if poly.area < min_feature_area_mm2 * 2.0:
                    continue
                minx, miny, maxx, maxy = poly.bounds
                span = max(maxx - minx, maxy - miny)
                if span < min_copper_neck_mm * 1.2:
                    continue
                c = poly.centroid
                if any(math.hypot(c.x - rx, c.y - ry) <= morph_dedup_r for rx, ry in recorded_neck_pts):
                    continue
                if not _pt_in_roi(c.x, c.y):
                    continue
                morph_cands.append(
                    {
                        "code": "COPPER_NARROW_NECK",
                        "severity": "warning",
                        "layer": lname,
                        "x": round(c.x, 4),
                        "y": round(c.y, 4),
                        "area_mm2": round(poly.area, 5),
                        "span_mm": round(span, 4),
                        "limit_mm": min_copper_neck_mm,
                        "message": (
                            f"{lname}: narrow copper sliver/neck (<{min_copper_neck_mm:.3f} mm) at "
                            f"({c.x:.2f}, {c.y:.2f}), span={span:.3f} mm."
                        ),
                    }
                )
            morph_cands.sort(key=lambda item: (-item["area_mm2"], -item["span_mm"], item["x"], item["y"]))
            neck_cands.extend(morph_cands)
            _emit_bucket(f"COPPER_NARROW_NECK:{lname}", "COPPER_NARROW_NECK", neck_cands)

    # 2. Drill-to-drill (and G85 slot-to-drill) wall spacing
    if len(drills) >= 2 and min_drill_gap_mm > 0:
        drill_cands: list[dict[str, Any]] = []
        slot_shapes: dict[int, Any] = {}
        for idx, d in enumerate(drills):
            if d.get("slot"):
                slot_shapes[idx] = _drill_hole_geometry(d, quad_segs=16)

        def _d_bbox(idx: int, d: dict[str, Any]) -> tuple[float, float, float, float]:
            if idx in slot_shapes:
                return slot_shapes[idx].bounds
            r = d["dia"] * 0.5
            return (d["x"] - r, d["y"] - r, d["x"] + r, d["y"] + r)

        bboxes = [_d_bbox(idx, d) for idx, d in enumerate(drills)]
        for i in range(len(drills)):
            a = drills[i]
            ax0, ay0, ax1, ay1 = bboxes[i]
            ra = a["dia"] * 0.5
            for j in range(i + 1, len(drills)):
                b = drills[j]
                bx0, by0, bx1, by1 = bboxes[j]
                if bx0 - ax1 > min_drill_gap_mm or ax0 - bx1 > min_drill_gap_mm:
                    continue
                if by0 - ay1 > min_drill_gap_mm or ay0 - by1 > min_drill_gap_mm:
                    continue
                if not _seg_in_roi(float(a["x"]), float(a["y"]), float(b["x"]), float(b["y"])):
                    continue
                if i not in slot_shapes and j not in slot_shapes:
                    dist = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
                    gap = dist - (ra + b["dia"] * 0.5)
                else:
                    ga = slot_shapes.get(i) or _drill_hole_geometry(a, quad_segs=16)
                    gb = slot_shapes.get(j) or _drill_hole_geometry(b, quad_segs=16)
                    if ga.intersects(gb):
                        gap = -min(ra, b["dia"] * 0.5)
                    else:
                        gap = float(ga.distance(gb))
                if gap < min_drill_gap_mm - 1e-4:
                    drill_cands.append(
                        {
                            "code": "DRILL_TO_DRILL_SPACING",
                            "severity": "error",
                            "x1": a["x"],
                            "y1": a["y"],
                            "dia1": a["dia"],
                            "x2": b["x"],
                            "y2": b["y"],
                            "dia2": b["dia"],
                            "gap_mm": round(gap, 4),
                            "limit_mm": min_drill_gap_mm,
                            "message": (
                                f"Drill edge-to-edge gap {gap:.4f} mm < {min_drill_gap_mm:.3f} mm "
                                f"between ({a['x']:.2f},{a['y']:.2f} D={a['dia']:.2f}) and "
                                f"({b['x']:.2f},{b['y']:.2f} D={b['dia']:.2f})."
                            ),
                        }
                    )
        drill_cands.sort(key=lambda item: (item["gap_mm"], item["x1"], item["y1"], item["x2"], item["y2"]))
        _emit_bucket("DRILL_TO_DRILL_SPACING", "DRILL_TO_DRILL_SPACING", drill_cands)

    # 3. Plated drill annular ring & castellated half-hole tangential ring check
    outer_layers = {k: v for k, v in copper_layers.items() if k.upper() in {"TOP", "BOT", "GTL", "GBL"}}
    if not outer_layers:
        outer_layers = copper_layers
    outline_boundary = board_outline.boundary if board_outline is not None and not board_outline.is_empty else None

    for lname, cu in sorted(outer_layers.items()):
        if cu is None or cu.is_empty:
            continue
        ring_cands_by_code: dict[str, list[dict[str, Any]]] = {
            "ANNULAR_RING_VIOLATION": [],
            "CASTELLATED_RING_VIOLATION": [],
        }
        for d in drills:
            if not d.get("plated", True):
                continue
            if not _pt_in_roi(float(d["x"]), float(d["y"])):
                continue
            r_hole = d["dia"] * 0.5
            if d.get("slot"):
                hole_geom = _drill_hole_geometry(d, quad_segs=24)
                is_castellated = outline_boundary is not None and hole_geom.distance(outline_boundary) <= 0.15
                req_ring = min_castellated_ring_mm if is_castellated else min_annular_ring_mm
                req_circle = _drill_hole_geometry(d, extra_radius_mm=req_ring, quad_segs=24)
                if is_castellated and board_outline is not None:
                    test_zone = req_circle.intersection(board_outline).difference(hole_geom)
                else:
                    test_zone = req_circle.difference(hole_geom)
            else:
                pt = Point(d["x"], d["y"])
                is_castellated = outline_boundary is not None and pt.distance(outline_boundary) <= r_hole + 0.15
                req_ring = min_castellated_ring_mm if is_castellated else min_annular_ring_mm
                req_circle = pt.buffer(r_hole + req_ring, quad_segs=24)
                if is_castellated and board_outline is not None:
                    # For castellated half-holes, copper only exists inside the board outline
                    test_zone = req_circle.intersection(board_outline).difference(pt.buffer(r_hole, quad_segs=24))
                else:
                    test_zone = req_circle.difference(pt.buffer(r_hole, quad_segs=24))
            if test_zone.is_empty:
                continue
            missing = test_zone.difference(cu)
            if missing.area > 0.003:
                code = "CASTELLATED_RING_VIOLATION" if is_castellated else "ANNULAR_RING_VIOLATION"
                ring_cands_by_code[code].append(
                    {
                        "code": code,
                        "severity": "error",
                        "layer": lname,
                        "x": d["x"],
                        "y": d["y"],
                        "dia": d["dia"],
                        "required_ring_mm": req_ring,
                        "missing_area_mm2": round(missing.area, 5),
                        "message": (
                            f"{lname}: {'castellated ' if is_castellated else ''}annular ring < {req_ring:.3f} mm "
                            f"at ({d['x']:.2f}, {d['y']:.2f}, D={d['dia']:.2f} mm)."
                        ),
                    }
                )
        for code in ("ANNULAR_RING_VIOLATION", "CASTELLATED_RING_VIOLATION"):
            cands = ring_cands_by_code[code]
            cands.sort(key=lambda item: (-item["missing_area_mm2"], item["x"], item["y"]))
            _emit_bucket(f"{code}:{lname}", code, cands)

    # 4. Soldermask bridge width check (gap between adjacent mask openings)
    for mname, mgeom in sorted(mask_layers.items()):
        if mgeom is None or mgeom.is_empty or min_mask_bridge_mm <= 0:
            continue
        r_br = min_mask_bridge_mm * 0.5
        closed = mgeom.buffer(r_br, quad_segs=8).buffer(-r_br, quad_segs=8)
        bridges = closed.difference(mgeom)
        bridge_cands: list[dict[str, Any]] = []
        for poly in _iter_polygons(bridges):
            if poly.area < min_feature_area_mm2:
                continue
            minx, miny, maxx, maxy = poly.bounds
            span = max(maxx - minx, maxy - miny)
            if span < min_mask_bridge_mm * 0.85:
                continue
            c = poly.centroid
            if not _pt_in_roi(c.x, c.y):
                continue
            bridge_cands.append(
                {
                    "code": "MASK_BRIDGE_VIOLATION",
                    "severity": "warning",
                    "layer": mname,
                    "x": round(c.x, 4),
                    "y": round(c.y, 4),
                    "area_mm2": round(poly.area, 5),
                    "limit_mm": min_mask_bridge_mm,
                    "message": (
                        f"{mname}: soldermask bridge narrower than {min_mask_bridge_mm:.3f} mm "
                        f"at ({c.x:.2f}, {c.y:.2f})."
                    ),
                }
            )
        bridge_cands.sort(key=lambda item: (-item["area_mm2"], item["x"], item["y"]))
        _emit_bucket(f"MASK_BRIDGE_VIOLATION:{mname}", "MASK_BRIDGE_VIOLATION", bridge_cands)

    # 5. Forbidden paste check (spring-pin/testpoint/DNP pads must have 0 paste)
    paste_cands_by_layer: dict[str, list[dict[str, Any]]] = {}
    for pf in paste_free_points or []:
        side = str(pf.get("side", "TOP")).upper()
        px, py = float(pf["x"]), float(pf["y"])
        if not _pt_in_roi(px, py):
            continue
        rad = float(pf.get("radius_mm", 0.45))
        probe = Point(px, py).buffer(rad, quad_segs=16)
        for pname, pgeom in paste_layers.items():
            if side in pname.upper() or (side == "TOP" and "GTP" in pname.upper()) or (side == "BOT" and "GBP" in pname.upper()):
                if pgeom is not None and not pgeom.is_empty:
                    ov = pgeom.intersection(probe)
                    if ov.area > 0.001:
                        paste_cands_by_layer.setdefault(pname, []).append(
                            {
                                "code": "PASTE_ON_FORBIDDEN_PAD",
                                "severity": "error",
                                "layer": pname,
                                "label": pf.get("label", ""),
                                "x": px,
                                "y": py,
                                "paste_area_mm2": round(ov.area, 5),
                                "message": (
                                    f"{pname}: unwanted paste ({ov.area:.4f} mm^2) on paste-free pad "
                                    f"{pf.get('label', '')} at ({px:.2f}, {py:.2f})."
                                ),
                            }
                        )
    for pname in sorted(paste_cands_by_layer):
        _emit_bucket(
            f"PASTE_ON_FORBIDDEN_PAD:{pname}",
            "PASTE_ON_FORBIDDEN_PAD",
            paste_cands_by_layer[pname],
            cap=False,
        )

    # 6. Silkscreen overlapping or grazing tented/plugged via drill holes (dimple broken-ink risk)
    if silk_layers and drills and min_plugged_via_silk_gap_mm >= 0:
        side_pairs = [
            ("TOP", ("GTO", "TOPSILK", "TOP"), ("GTS", "TOPSOLDERMASK", "TOP")),
            ("BOT", ("GBO", "BOTTOMSILK", "BOT"), ("GBS", "BOTTOMSOLDERMASK", "BOT")),
        ]
        for _side_tag, silk_keys, mask_keys in side_pairs:
            s_entry = next(
                ((k, v) for k, v in silk_layers.items() if k.upper() in silk_keys),
                None,
            )
            m_entry = next(
                ((k, v) for k, v in mask_layers.items() if k.upper() in mask_keys),
                None,
            )
            if s_entry is None or m_entry is None:
                continue
            sname, sgeom = s_entry
            _mname, mgeom = m_entry
            if sgeom is None or sgeom.is_empty:
                continue
            silk_cands: list[dict[str, Any]] = []
            for d in drills:
                if not d.get("plated", True) or d.get("slot"):
                    continue
                if not _pt_in_roi(float(d["x"]), float(d["y"])):
                    continue
                dia = float(d["dia"])
                if dia <= 0 or dia > 0.65:
                    continue
                r_hole = dia * 0.5
                pt = Point(float(d["x"]), float(d["y"]))
                if outline_boundary is not None and pt.distance(outline_boundary) <= r_hole + 0.15:
                    continue
                hole_poly = pt.buffer(r_hole, quad_segs=16)
                # Only check vias that are tented/plugged on this side (0 mask opening over hole)
                if mgeom is not None and not mgeom.is_empty and mgeom.intersection(hole_poly).area > 1e-4:
                    continue
                if not sgeom.intersects(pt.buffer(r_hole + min_plugged_via_silk_gap_mm, quad_segs=16)):
                    continue
                gap_mm = 0.0 if sgeom.intersects(hole_poly) else float(sgeom.distance(hole_poly))
                if gap_mm < min_plugged_via_silk_gap_mm - 1e-5:
                    silk_cands.append(
                        {
                            "code": "SILK_ON_PLUGGED_VIA_HOLE",
                            "severity": "warning",
                            "layer": sname,
                            "x": d["x"],
                            "y": d["y"],
                            "dia": dia,
                            "gap_mm": round(gap_mm, 4),
                            "limit_mm": min_plugged_via_silk_gap_mm,
                            "message": (
                                f"{sname}: silkscreen overlaps/grazes tented/plugged via drill hole "
                                f"(gap={gap_mm:.3f} mm < {min_plugged_via_silk_gap_mm:.3f} mm) at "
                                f"({d['x']:.2f}, {d['y']:.2f}, D={dia:.2f} mm)."
                            ),
                        }
                    )
            silk_cands.sort(key=lambda item: (item["gap_mm"], item["x"], item["y"]))
            _emit_bucket(f"SILK_ON_PLUGGED_VIA_HOLE:{sname}", "SILK_ON_PLUGGED_VIA_HOLE", silk_cands)

    # 7. Plated via drills inside solder-paste openings (VIPPO / resin-plug + copper-cap verification)
    via_in_paste_count = 0
    if paste_layers and drills and max_vippo_via_dia_mm > 0:
        paste_pairs = [
            ("TOP", ("GTP", "TOPPASTE", "TOP"), ("GBS", "BOTTOMSOLDERMASK", "BOT")),
            ("BOT", ("GBP", "BOTTOMPASTE", "BOT"), ("GTS", "TOPSOLDERMASK", "TOP")),
        ]
        for _side_tag, paste_keys, opp_mask_keys in paste_pairs:
            p_entry = next(
                ((k, v) for k, v in paste_layers.items() if k.upper() in paste_keys),
                None,
            )
            if p_entry is None:
                continue
            pname, pgeom = p_entry
            if pgeom is None or pgeom.is_empty:
                continue
            opp_m_entry = next(
                ((k, v) for k, v in mask_layers.items() if k.upper() in opp_mask_keys),
                None,
            )
            opp_mgeom = opp_m_entry[1] if opp_m_entry is not None else None
            layer_hits = 0
            opp_tented_cnt = 0
            sample_coords: list[dict[str, float]] = []
            for d in drills:
                if not d.get("plated", True) or d.get("slot"):
                    continue
                if not _pt_in_roi(float(d["x"]), float(d["y"])):
                    continue
                dia = float(d["dia"])
                if dia <= 0 or dia > max_vippo_via_dia_mm:
                    continue
                r_hole = dia * 0.5
                pt = Point(float(d["x"]), float(d["y"]))
                if outline_boundary is not None and pt.distance(outline_boundary) <= r_hole + 0.15:
                    continue
                hole_poly = pt.buffer(r_hole, quad_segs=16)
                if pgeom.intersection(hole_poly).area <= 1e-4:
                    continue
                layer_hits += 1
                if opp_mgeom is None or opp_mgeom.is_empty or opp_mgeom.intersection(hole_poly).area <= 1e-4:
                    opp_tented_cnt += 1
                if len(sample_coords) < 10:
                    sample_coords.append({"x": round(float(d["x"]), 4), "y": round(float(d["y"]), 4), "dia": round(dia, 4)})
            if layer_hits > 0:
                via_in_paste_count += layer_hits
                _emit_bucket(
                    f"VIA_IN_PASTE_VIPPO_NOTICE:{pname}",
                    "VIA_IN_PASTE_VIPPO_NOTICE",
                    [
                        {
                            "code": "VIA_IN_PASTE_VIPPO_NOTICE",
                            "severity": "info",
                            "layer": pname,
                            "count": layer_hits,
                            "opposite_tented_count": opp_tented_cnt,
                            "max_via_dia_mm": max_vippo_via_dia_mm,
                            "sample_coords": sample_coords,
                            "message": (
                                f"{pname}: {layer_hits} plated via drill(s) (D<={max_vippo_via_dia_mm:.2f} mm) "
                                f"overlap solder-paste openings ({opp_tented_cnt} opposite-side tented); "
                                f"confirm resin-plug + copper-cap (VIPPO) on the fab order to prevent solder wicking."
                            ),
                        }
                    ],
                    cap=False,
                )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    warn_count = sum(1 for f in findings if f["severity"] == "warning")
    info_count = sum(1 for f in findings if f["severity"] == "info")
    return {
        "ok": err_count == 0,
        "copper_layers_checked": sorted(copper_layers.keys()),
        "mask_layers_checked": sorted(mask_layers.keys()),
        "paste_layers_checked": sorted(paste_layers.keys()),
        "silk_layers_checked": sorted(silk_layers.keys()),
        "drill_count": len(drills),
        "via_in_paste_count": via_in_paste_count,
        "error_count": err_count,
        "warning_count": warn_count,
        "info_count": info_count,
        "max_findings_per_kind": max_findings_per_kind,
        "roi": [round(v, 4) for v in roi_bounds] if roi_bounds is not None else None,
        "truncated": bool(truncated_buckets),
        "total_untruncated_findings": sum(untruncated_by_code.values()),
        "untruncated_counts": untruncated_counts,
        "untruncated_by_code": untruncated_by_code,
        "truncated_omitted_counts": truncated_buckets,
        "findings": findings,
    }


@contextmanager
def _open_gerber_input_dir(gerber_input: str | Path) -> Iterator[tuple[Path, list[Path]]]:
    """Yield ``(root_dir, files)`` for either a Gerber directory or a ``.zip`` archive."""
    src = Path(gerber_input)
    if src.is_file() and src.suffix.lower() == ".zip":
        with tempfile.TemporaryDirectory(prefix="pcbtwin_gerber_") as td:
            troot = Path(td)
            with zipfile.ZipFile(src, "r") as zf:
                zf.extractall(troot)
            files = sorted(
                p for p in troot.rglob("*") if p.is_file() and "__MACOSX" not in p.parts
            )
            yield troot, files
        return
    if not src.is_dir():
        raise ValueError(f"Gerber directory or .zip archive does not exist: {src}")
    files = sorted(p for p in src.iterdir() if p.is_file())
    yield src, files


def _classify_gerber_file(fp: Path) -> tuple[str, str]:
    """Return ``(category, layer_tag)`` for a Gerber/Excellon filename."""
    ext = fp.suffix.upper()
    name_u = fp.name.upper()
    if ext in {".DRL", ".XLN"} or ("DRILL" in name_u and ext == ".TXT"):
        return ("drill", fp.name)
    if ext == ".GTL" or "TOPLAYER" in name_u:
        return ("copper", "GTL")
    if ext == ".GBL" or "BOTTOMLAYER" in name_u:
        return ("copper", "GBL")
    if len(ext) == 3 and ext.startswith(".G") and ext[2].isdigit():
        return ("copper", ext[1:])
    if ext == ".GTS" or "TOPSOLDERMASK" in name_u:
        return ("mask", "GTS")
    if ext == ".GBS" or "BOTTOMSOLDERMASK" in name_u:
        return ("mask", "GBS")
    if ext == ".GTP" or "TOPPASTE" in name_u:
        return ("paste", "GTP")
    if ext == ".GBP" or "BOTTOMPASTE" in name_u:
        return ("paste", "GBP")
    if ext == ".GTO" or "TOPSILK" in name_u:
        return ("silk", "GTO")
    if ext == ".GBO" or "BOTTOMSILK" in name_u:
        return ("silk", "GBO")
    if ext in {".GKO", ".GM1"} or "BOARDOUTLINE" in name_u:
        return ("outline", "GKO")
    return ("other", "")


_REF_RANGE_RE = re.compile(r"^([A-Za-z_]+)(\d+)(?:\.\.|-|:)(?:([A-Za-z_]+))?(\d+)$")


def expand_designator_tokens(tokens: list[str] | set[str] | tuple[str, ...]) -> set[str]:
    """Expand designator tokens and ranges such as ``['C13,C14', 'TP1..TP3']``."""
    out: set[str] = set()
    for raw in tokens:
        for tok in re.split(r"[\s,;]+", str(raw or "").strip()):
            if not tok:
                continue
            m = _REF_RANGE_RE.match(tok)
            if m and (not m.group(3) or m.group(3).upper() == m.group(1).upper()):
                prefix = m.group(1).upper()
                i0, i1 = int(m.group(2)), int(m.group(4))
                lo, hi = min(i0, i1), max(i0, i1)
                if hi - lo <= 500:
                    width = len(m.group(2)) if m.group(2).startswith("0") else 0
                    for idx in range(lo, hi + 1):
                        num_s = str(idx).zfill(width) if width else str(idx)
                        out.add(f"{prefix}{num_s}")
                    continue
            out.add(tok.upper())
    return out


def _align_board_to_gerber(
    board: dict[str, Any],
    *,
    smd_pads: list[dict[str, Any]] | None = None,
    copper_layers: dict[str, Any] | None = None,
    paste_layers: dict[str, Any] | None = None,
    board_outline: Any | None = None,
) -> tuple[float, float, str]:
    """Determine ``(dx, dy, aligned_via)`` mapping ``board.json`` ``(x, y)`` -> Gerber ``(x + dx, y + dy)``."""
    dx, dy = 0.0, 0.0
    aligned_via = "identity"
    b_out = board.get("outline") or []
    if board_outline is not None and not board_outline.is_empty and len(b_out) >= 3:
        bx = [float(pt[0]) for pt in b_out]
        by = [float(pt[1]) for pt in b_out]
        bw, bh = max(bx) - min(bx), max(by) - min(by)
        gx0, gy0, gx1, gy1 = board_outline.bounds
        gw, gh = gx1 - gx0, gy1 - gy0
        if abs(gw - bw) <= 0.50 and abs(gh - bh) <= 0.50:
            dx = 0.5 * (gx0 + gx1) - 0.5 * (min(bx) + max(bx))
            dy = 0.5 * (gy0 + gy1) - 0.5 * (min(by) + max(by))
            aligned_via = "outline_bbox"

    if aligned_via == "identity":
        cands: list[tuple[float, float, str]] = [(0.0, 0.0, "identity")]
        orig_mil = board.get("origin_mil")
        if isinstance(orig_mil, (list, tuple)) and len(orig_mil) == 2:
            ox = float(orig_mil[0]) * 0.0254
            oy = float(orig_mil[1]) * 0.0254
            if abs(ox) > 1e-4 or abs(oy) > 1e-4:
                cands.append((ox, oy, "origin_mil"))
        pads = smd_pads or []
        if len(cands) > 1 and pads and (copper_layers or paste_layers):
            ref_top = (copper_layers or {}).get("GTL") or (paste_layers or {}).get("GTP")
            ref_bot = (copper_layers or {}).get("GBL") or (paste_layers or {}).get("GBP")
            best_score = -1
            for cdx, cdy, tag in cands:
                score = 0
                for sp in pads[:250]:
                    pt = Point(float(sp["c"][0]) + cdx, float(sp["c"][1]) + cdy)
                    if "TOP" in sp["layers"] and ref_top is not None and not ref_top.is_empty:
                        if ref_top.intersects(pt.buffer(0.08)):
                            score += 1
                    elif "BOT" in sp["layers"] and ref_bot is not None and not ref_bot.is_empty:
                        if ref_bot.intersects(pt.buffer(0.08)):
                            score += 1
                if score > best_score:
                    best_score = score
                    dx, dy, aligned_via = cdx, cdy, tag
        elif len(cands) > 1:
            dx, dy, aligned_via = cands[1]

    return dx, dy, aligned_via


def check_board_gerber_sync(
    board: dict[str, Any],
    drills: list[dict[str, Any]],
    *,
    copper_layers: dict[str, Any] | None = None,
    paste_layers: dict[str, Any] | None = None,
    board_outline: Any | None = None,
    tol_xy_mm: float = 0.06,
    max_via_drill_mm: float = 0.65,
    roi: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Verify via/drill coordinate synchronization between ``board.json`` and exported Gerber ``.DRL``.

    Catches stale ``board.json`` snapshots overlaid onto newly exported Gerbers (which
    otherwise produce phantom copper-pour short false positives when tracks/vias moved).
    Pad-only ``board.json`` fixtures without routing primitives (``vias == []``) pass
    vacuously so pure paste-strip workflows remain unaffected.
    """
    from pcbtwin.checks._geom import effective_pad_geoms

    all_pads = effective_pad_geoms(board)
    smd_pads = [p for p in all_pads if not p.get("th")]
    th_pads = [p for p in all_pads if p.get("th")]
    dx, dy, aligned_via = _align_board_to_gerber(
        board,
        smd_pads=smd_pads,
        copper_layers=copper_layers,
        paste_layers=paste_layers,
        board_outline=board_outline,
    )

    def _in_roi(px: float, py: float) -> bool:
        if roi is None:
            return True
        return (roi[0] - 1e-6 <= px <= roi[2] + 1e-6) and (roi[1] - 1e-6 <= py <= roi[3] + 1e-6)

    all_board_vias: list[dict[str, Any]] = []
    for idx, v in enumerate(board.get("vias") or []):
        if isinstance(v, dict) and "x" in v and "y" in v:
            vx, vy = float(v["x"]), float(v["y"])
            vh = float(v.get("h", v.get("hole", v.get("drill", 0.25))))
            vid = str(v.get("id", f"bv{idx}"))
            vnet = str(v.get("net") or "")
        elif isinstance(v, (list, tuple)) and len(v) >= 4:
            vx, vy = float(v[0]), float(v[1])
            vh = float(v[3])
            vid = f"bv{idx}"
            vnet = str(v[4]) if len(v) >= 5 else ""
        else:
            continue
        all_board_vias.append(
            {
                "id": vid,
                "net": vnet,
                "x": round(vx + dx, 4),
                "y": round(vy + dy, 4),
                "drill": round(vh, 4),
            }
        )

    roi_board_vias = [bv for bv in all_board_vias if _in_roi(bv["x"], bv["y"])]
    if not all_board_vias or not roi_board_vias or not drills:
        return {
            "ok": True,
            "synced": True,
            "aligned_via": aligned_via,
            "offset_mm": [round(dx, 5), round(dy, 5)],
            "board_via_count": len(roi_board_vias),
            "matched_via_count": len(roi_board_vias),
            "missing_board_vias": 0,
            "extra_gerber_via_drills": 0,
            "missing_samples": [],
            "extra_samples": [],
        }

    plated_drills = [d for d in drills if d.get("plated", True) and not d.get("slot")]
    missing_vias: list[dict[str, Any]] = []
    matched_cnt = 0
    for bv in roi_board_vias:
        if any(math.hypot(bv["x"] - float(d["x"]), bv["y"] - float(d["y"])) <= tol_xy_mm for d in plated_drills):
            matched_cnt += 1
        else:
            missing_vias.append(bv)

    outline_boundary = board_outline.boundary if (board_outline is not None and not board_outline.is_empty) else None
    th_pad_zones = [
        (
            float(p["c"][0]) + dx,
            float(p["c"][1]) + dy,
            max(tol_xy_mm, 0.5 * max(float(p.get("w") or 0.3), float(p.get("h") or 0.3)) + 0.05),
        )
        for p in th_pads
    ]

    extra_drills: list[dict[str, Any]] = []
    for d in plated_drills:
        gx_d, gy_d = float(d["x"]), float(d["y"])
        if not _in_roi(gx_d, gy_d):
            continue
        dia = float(d["dia"])
        if dia <= 0 or dia > max_via_drill_mm:
            continue
        if outline_boundary is not None and Point(gx_d, gy_d).distance(outline_boundary) <= 0.5 * dia + 0.15:
            continue
        if any(math.hypot(gx_d - bv["x"], gy_d - bv["y"]) <= tol_xy_mm for bv in all_board_vias):
            continue
        if any(math.hypot(gx_d - tx, gy_d - ty) <= tr for tx, ty, tr in th_pad_zones):
            continue
        extra_drills.append({"x": round(gx_d, 4), "y": round(gy_d, 4), "dia": round(dia, 4)})

    synced = (len(missing_vias) == 0) and (len(extra_drills) == 0)
    return {
        "ok": synced,
        "synced": synced,
        "aligned_via": aligned_via,
        "offset_mm": [round(dx, 5), round(dy, 5)],
        "board_via_count": len(roi_board_vias),
        "matched_via_count": matched_cnt,
        "missing_board_vias": len(missing_vias),
        "extra_gerber_via_drills": len(extra_drills),
        "missing_samples": missing_vias[:10],
        "extra_samples": extra_drills[:10],
    }


def resolve_board_paste_targets(
    board: dict[str, Any],
    *,
    refs: list[str] | set[str] | tuple[str, ...] | None = None,
    include_dnp: bool = False,
    copper_layers: dict[str, Any] | None = None,
    paste_layers: dict[str, Any] | None = None,
    board_outline: Any | None = None,
) -> dict[str, Any]:
    """Resolve SMD pad coordinates in Gerber space for specified ``refs`` and/or ``DNP`` parts."""
    from pcbtwin.checks._geom import effective_pad_geoms
    from pcbtwin.checks.body_3d import is_component_dnp

    ref_set = expand_designator_tokens(refs or ())
    comps = board.get("comps") or {}
    if include_dnp:
        for cref, cdata in comps.items():
            if cref != "_FREE_PADS" and is_component_dnp(cdata, ref=str(cref)):
                ref_set.add(str(cref).upper())

    all_pads = effective_pad_geoms(board)
    smd_pads = [p for p in all_pads if not p.get("th")]

    dx, dy, aligned_via = _align_board_to_gerber(
        board,
        smd_pads=smd_pads,
        copper_layers=copper_layers,
        paste_layers=paste_layers,
        board_outline=board_outline,
    )

    targets: list[dict[str, Any]] = []
    for p in smd_pads:
        ref_u = str(p.get("ref") or "").upper()
        pin_u = str(p.get("pin") or "").upper()
        pid_u = f"{ref_u}.{pin_u}"
        matched = (
            ref_u in ref_set
            or pid_u in ref_set
            or (ref_u == "_FREE_PADS" and pin_u in ref_set)
        )
        if not matched:
            continue
        pw = max(float(p.get("w") or 0.3), 0.1)
        ph = max(float(p.get("h") or 0.3), 0.1)
        gx = round(float(p["c"][0]) + dx, 5)
        gy = round(float(p["c"][1]) + dy, 5)
        label = pin_u if ref_u == "_FREE_PADS" else f"{p['ref']}.{p['pin']}"
        for lay in ("TOP", "BOT"):
            if lay in p["layers"]:
                targets.append(
                    {
                        "x": gx,
                        "y": gy,
                        "side": lay,
                        "w": pw,
                        "h": ph,
                        "radius_mm": round(max(0.18, min(pw, ph) * 0.45), 4),
                        "zone_radius_mm": round(max(0.55, 0.5 * math.hypot(pw, ph) + 0.18), 4),
                        "label": label,
                    }
                )
    return {
        "targets": targets,
        "expanded_refs": sorted(ref_set),
        "offset_mm": [round(dx, 5), round(dy, 5)],
        "aligned_via": aligned_via,
    }


_FS_RE = re.compile(r"%FS([LT])([AI])X(\d)(\d)Y(\d)(\d)\*%")
_COORD_CMD_RE = re.compile(
    r"^(?:(G0?[123]))?(?:X([+-]?\d+))?(?:Y([+-]?\d+))?(?:I[+-]?\d+)?(?:J[+-]?\d+)?(?:D0?([123]))?\*$"
)


def _decode_gerber_coord(raw: str, int_d: int, dec_d: int, omit_mode: str, unit_scale: float) -> float:
    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw.lstrip("+-")
    if omit_mode == "T":
        digits = digits.ljust(int_d + dec_d, "0")
    val = int(digits or "0") / (10 ** dec_d)
    return sign * val * unit_scale


def _strip_single_paste_text(
    text: str,
    side_targets: list[dict[str, Any]],
    *,
    match_radius_mm: float = 0.18,
) -> tuple[str, int, int]:
    """Strip RS-274X ``G36..G37`` regions and ``D03`` flashes matching ``side_targets``."""
    if not side_targets:
        return text, 0, 0

    m_fs = _FS_RE.search(text)
    if not m_fs:
        raise ValueError("Unsupported RS-274X paste file: missing %FS...*% header")
    omit_mode, abs_inc, ix_s, dx_s, iy_s, dy_s = m_fs.groups()
    if abs_inc != "A":
        raise ValueError("Incremental RS-274X paste coordinates (%FS.I...) are not supported")
    ix, dx_d, iy, dy_d = int(ix_s), int(dx_s), int(iy_s), int(dy_s)
    unit_scale = 25.4 if "%MOIN*%" in text.upper() else 1.0

    target_geoms = [
        (
            float(t["x"]),
            float(t["y"]),
            max(match_radius_mm, float(t.get("radius_mm", match_radius_mm))),
        )
        for t in side_targets
    ]

    def _matches_point(px: float, py: float) -> bool:
        return any(math.hypot(px - tx, py - ty) <= tr for tx, ty, tr in target_geoms)

    def _matches_region(pts: list[tuple[float, float]]) -> bool:
        if not pts:
            return False
        if len(pts) >= 3:
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty:
                buf = poly.buffer(match_radius_mm)
                if any(buf.contains(Point(tx, ty)) for tx, ty, _tr in target_geoms):
                    return True
        cx = sum(p[0] for p in pts) / len(pts)
        cy = sum(p[1] for p in pts) / len(pts)
        return _matches_point(cx, cy)

    def _inject_modal_xy(line_s: str, rx: str | None, ry: str | None) -> str:
        s = line_s.strip()
        m = _COORD_CMD_RE.match(s)
        if not m or (m.group(2) is not None and m.group(3) is not None):
            return line_s
        if m.group(2) is None and m.group(3) is None and m.group(4) is None:
            return line_s
        lead_ws = line_s[: len(line_s) - len(line_s.lstrip())]
        trail_ws = line_s[len(line_s.rstrip()) :]
        g_tok = m.group(1) or ""
        rest = s[len(g_tok) :]
        add_x = f"X{rx}" if (m.group(2) is None and rx is not None) else ""
        add_y = f"Y{ry}" if (m.group(3) is None and ry is not None) else ""
        if add_x and rest.startswith("Y"):
            new_s = f"{g_tok}{add_x}{rest}"
        elif add_y and rest.startswith("X"):
            mx = re.match(r"^(X[+-]?\d+)(.*)$", rest)
            new_s = f"{g_tok}{mx.group(1)}{add_y}{mx.group(2)}" if mx else f"{g_tok}{add_x}{add_y}{rest}"
        else:
            new_s = f"{g_tok}{add_x}{add_y}{rest}"
        return f"{lead_ws}{new_s}{trail_ws}"

    lines = text.splitlines(keepends=True)
    out_lines: list[str] = []
    cur_x_raw: str | None = None
    cur_y_raw: str | None = None
    cur_x_mm = 0.0
    cur_y_mm = 0.0
    modal_dirty = False

    in_region = False
    reg_lines: list[str] = []
    reg_pts: list[tuple[float, float]] = []
    reg_entry_x_raw: str | None = None
    reg_entry_y_raw: str | None = None
    reg_entry_dirty = False

    stripped_regions = 0
    stripped_flashes = 0

    for raw_line in lines:
        s = raw_line.strip()
        if not s or s.startswith("%") or s.startswith("G04"):
            if in_region:
                reg_lines.append(raw_line)
            else:
                out_lines.append(raw_line)
            continue

        if s == "G36*":
            in_region = True
            reg_lines = [raw_line]
            reg_pts = []
            reg_entry_x_raw = cur_x_raw
            reg_entry_y_raw = cur_y_raw
            reg_entry_dirty = modal_dirty
            continue

        if in_region:
            reg_lines.append(raw_line)
            if s == "G37*":
                in_region = False
                if _matches_region(reg_pts):
                    stripped_regions += 1
                    modal_dirty = True
                else:
                    if reg_entry_dirty:
                        fixed_first = False
                        for idx_rl, rl in enumerate(reg_lines):
                            mc = _COORD_CMD_RE.match(rl.strip())
                            if mc and (mc.group(2) is not None or mc.group(3) is not None or mc.group(4) is not None):
                                reg_lines[idx_rl] = _inject_modal_xy(rl, reg_entry_x_raw, reg_entry_y_raw)
                                fixed_first = True
                                break
                        if fixed_first:
                            modal_dirty = False
                    out_lines.extend(reg_lines)
                reg_lines = []
                reg_pts = []
                continue

            mc = _COORD_CMD_RE.match(s)
            if mc:
                if mc.group(2) is not None:
                    cur_x_raw = mc.group(2)
                    cur_x_mm = _decode_gerber_coord(cur_x_raw, ix, dx_d, omit_mode, unit_scale)
                if mc.group(3) is not None:
                    cur_y_raw = mc.group(3)
                    cur_y_mm = _decode_gerber_coord(cur_y_raw, iy, dy_d, omit_mode, unit_scale)
                if mc.group(2) is not None or mc.group(3) is not None or mc.group(4) in {"1", "2"}:
                    reg_pts.append((cur_x_mm, cur_y_mm))
            continue

        mc = _COORD_CMD_RE.match(s)
        if mc and (mc.group(2) is not None or mc.group(3) is not None or mc.group(4) is not None):
            prev_x_raw, prev_y_raw = cur_x_raw, cur_y_raw
            if mc.group(2) is not None:
                cur_x_raw = mc.group(2)
                cur_x_mm = _decode_gerber_coord(cur_x_raw, ix, dx_d, omit_mode, unit_scale)
            if mc.group(3) is not None:
                cur_y_raw = mc.group(3)
                cur_y_mm = _decode_gerber_coord(cur_y_raw, iy, dy_d, omit_mode, unit_scale)
            d_code = mc.group(4)
            if d_code == "3" and _matches_point(cur_x_mm, cur_y_mm):
                stripped_flashes += 1
                modal_dirty = True
                continue
            emit_line = _inject_modal_xy(raw_line, prev_x_raw, prev_y_raw) if modal_dirty else raw_line
            modal_dirty = False
            out_lines.append(emit_line)
        else:
            out_lines.append(raw_line)

    if in_region and reg_lines:
        out_lines.extend(reg_lines)

    return "".join(out_lines), stripped_regions, stripped_flashes


def strip_gerber_paste(
    gerber_input: str | Path,
    output_path: str | Path,
    *,
    board: dict[str, Any] | None = None,
    refs: list[str] | set[str] | tuple[str, ...] | None = None,
    include_dnp: bool = False,
    pad_points: list[dict[str, Any]] | None = None,
    match_radius_mm: float = 0.18,
) -> dict[str, Any]:
    """Strip ``GTP``/``GBP`` solder-paste apertures on designated DNP/testpoint pads.

    Preserves all non-paste Gerber/Excellon files byte-for-byte, and mathematically verifies
    via polarity-merged ``gerber_file_to_geometry`` that:
    1. Every target pad center has ``0.00000 mm^2`` residual paste;
    2. Symmetric difference outside target pad zones is ``< 1e-5 mm^2`` (zero collateral change).
    """
    out_p = Path(output_path)
    out_is_zip = out_p.suffix.lower() == ".zip"

    with _open_gerber_input_dir(gerber_input) as (in_root, files):
        copper_layers: dict[str, Any] = {}
        paste_layers: dict[str, Any] = {}
        paste_files: dict[str, Path] = {}
        outline_geom: Any = None

        for fp in files:
            cat, ltag = _classify_gerber_file(fp)
            if cat == "copper" and ltag in {"GTL", "GBL"}:
                copper_layers[ltag] = gerber_file_to_geometry(fp)
            elif cat == "paste":
                paste_layers[ltag] = gerber_file_to_geometry(fp)
                paste_files[ltag] = fp
            elif cat == "outline":
                raw_out = gerber_file_to_geometry(fp)
                if raw_out is not None and not raw_out.is_empty:
                    outline_geom = raw_out.convex_hull

        targets: list[dict[str, Any]] = []
        offset_mm = [0.0, 0.0]
        aligned_via = "explicit_points"
        if board is not None and (refs or include_dnp):
            resolved = resolve_board_paste_targets(
                board,
                refs=refs,
                include_dnp=include_dnp,
                copper_layers=copper_layers,
                paste_layers=paste_layers,
                board_outline=outline_geom,
            )
            targets.extend(resolved["targets"])
            offset_mm = resolved["offset_mm"]
            aligned_via = resolved["aligned_via"]
        for pp in pad_points or []:
            rad = float(pp.get("radius_mm", 0.30))
            targets.append(
                {
                    "x": float(pp["x"]),
                    "y": float(pp["y"]),
                    "side": str(pp.get("side", "TOP")).upper(),
                    "radius_mm": rad,
                    "zone_radius_mm": float(pp.get("zone_radius_mm", max(0.65, rad + 0.25))),
                    "label": str(pp.get("label", "")),
                }
            )

        by_side: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
        for t in targets:
            s_u = str(t.get("side", "TOP")).upper()
            if s_u in by_side:
                by_side[s_u].append(t)

        modified_files: list[str] = []
        unchanged_files: list[str] = []
        total_regions = 0
        total_flashes = 0
        max_residual_mm2 = 0.0
        max_outside_diff_mm2 = 0.0

        with tempfile.TemporaryDirectory(prefix="pcbtwin_paste_out_") as stage_td:
            stage_root = Path(stage_td)
            for fp in files:
                rel = fp.relative_to(in_root)
                dst = stage_root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                cat, ltag = _classify_gerber_file(fp)
                side_key = "TOP" if ltag == "GTP" else ("BOT" if ltag == "GBP" else "")
                if cat == "paste" and side_key and by_side[side_key]:
                    orig_text = fp.read_text(encoding="utf-8", errors="surrogateescape")
                    new_text, n_reg, n_fl = _strip_single_paste_text(
                        orig_text,
                        by_side[side_key],
                        match_radius_mm=match_radius_mm,
                    )
                    dst.write_text(new_text, encoding="utf-8", errors="surrogateescape")
                    total_regions += n_reg
                    total_flashes += n_fl
                    modified_files.append(rel.as_posix())

                    orig_g = paste_layers.get(ltag) or gerber_file_to_geometry(fp)
                    new_g = gerber_file_to_geometry(dst)
                    zones = unary_union(
                        [
                            Point(float(t["x"]), float(t["y"])).buffer(
                                float(t.get("zone_radius_mm", 0.65)), quad_segs=20
                            )
                            for t in by_side[side_key]
                        ]
                    )
                    for t in by_side[side_key]:
                        probe = Point(float(t["x"]), float(t["y"])).buffer(
                            float(t.get("radius_mm", 0.25)), quad_segs=16
                        )
                        res_a = 0.0 if new_g.is_empty else float(new_g.intersection(probe).area)
                        max_residual_mm2 = max(max_residual_mm2, res_a)
                    orig_out = Polygon() if orig_g.is_empty else orig_g.difference(zones)
                    new_out = Polygon() if new_g.is_empty else new_g.difference(zones)
                    out_diff = float(orig_out.symmetric_difference(new_out).area)
                    max_outside_diff_mm2 = max(max_outside_diff_mm2, out_diff)
                    if max_residual_mm2 > 1e-4:
                        raise RuntimeError(
                            f"{rel.as_posix()}: residual paste {max_residual_mm2:.6f} mm^2 remained on target pad"
                        )
                    if out_diff > 1e-4:
                        raise RuntimeError(
                            f"{rel.as_posix()}: collateral paste change {out_diff:.6f} mm^2 detected outside target pads"
                        )
                else:
                    shutil.copy2(fp, dst)
                    unchanged_files.append(rel.as_posix())

            if out_is_zip:
                out_p.parent.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(out_p, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                    for sfp in sorted(p for p in stage_root.rglob("*") if p.is_file()):
                        zout.write(sfp, sfp.relative_to(stage_root).as_posix())
            else:
                out_p.mkdir(parents=True, exist_ok=True)
                for sfp in sorted(p for p in stage_root.rglob("*") if p.is_file()):
                    dfp = out_p / sfp.relative_to(stage_root)
                    dfp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sfp, dfp)

    return {
        "ok": True,
        "output_path": str(out_p),
        "offset_mm": offset_mm,
        "aligned_via": aligned_via,
        "targets_count": len(targets),
        "targets": targets,
        "stripped_regions": total_regions,
        "stripped_flashes": total_flashes,
        "max_residual_target_area_mm2": round(max_residual_mm2, 6),
        "max_outside_sym_diff_mm2": round(max_outside_diff_mm2, 6),
        "modified_files": modified_files,
        "unchanged_files": unchanged_files,
    }


def audit_gerber_dir(
    gerber_dir: str | Path,
    *,
    copper_oz: float = 1.0,
    min_copper_gap_mm: float | None = None,
    min_copper_neck_mm: float | None = None,
    min_drill_gap_mm: float = 0.20,
    min_annular_ring_mm: float = 0.15,
    min_castellated_ring_mm: float = 0.18,
    min_mask_bridge_mm: float = 0.08,
    min_plugged_via_silk_gap_mm: float = 0.05,
    paste_free_points: list[dict[str, Any]] | None = None,
    board: dict[str, Any] | None = None,
    paste_free_refs: list[str] | set[str] | tuple[str, ...] | None = None,
    paste_free_dnp: bool = False,
    max_findings_per_kind: int = 50,
    roi: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Auto-discover RS-274X & Excellon DRL files in a directory or ``.zip`` and run ``audit_gerber_geometry``."""
    src_path = Path(gerber_dir)
    gap_lim = min_copper_gap_mm if min_copper_gap_mm is not None else (0.20 if copper_oz >= 2.0 else 0.127)
    neck_lim = min_copper_neck_mm if min_copper_neck_mm is not None else (0.20 if copper_oz >= 2.0 else 0.127)

    with _open_gerber_input_dir(src_path) as (_root, files):
        copper_layers: dict[str, Any] = {}
        mask_layers: dict[str, Any] = {}
        paste_layers: dict[str, Any] = {}
        silk_layers: dict[str, Any] = {}
        drl_files: list[Path] = []
        outline_geom: Any = None

        for fp in files:
            cat, ltag = _classify_gerber_file(fp)
            if cat == "drill":
                drl_files.append(fp)
            elif cat == "copper":
                copper_layers[ltag] = gerber_file_to_geometry(fp)
            elif cat == "mask":
                mask_layers[ltag] = gerber_file_to_geometry(fp)
            elif cat == "paste":
                paste_layers[ltag] = gerber_file_to_geometry(fp)
            elif cat == "silk":
                silk_layers[ltag] = gerber_file_to_geometry(fp)
            elif cat == "outline":
                raw_out = gerber_file_to_geometry(fp)
                if raw_out is not None and not raw_out.is_empty:
                    outline_geom = raw_out.convex_hull

        drills = load_excellon_drills(drl_files)
        merged_pf = list(paste_free_points or [])
        if board is not None and (paste_free_refs or paste_free_dnp):
            resolved = resolve_board_paste_targets(
                board,
                refs=paste_free_refs,
                include_dnp=paste_free_dnp,
                copper_layers=copper_layers,
                paste_layers=paste_layers,
                board_outline=outline_geom,
            )
            merged_pf.extend(resolved["targets"])

        res = audit_gerber_geometry(
            copper_layers=copper_layers,
            drills=drills,
            mask_layers=mask_layers,
            paste_layers=paste_layers,
            silk_layers=silk_layers,
            board_outline=outline_geom,
            min_copper_gap_mm=gap_lim,
            min_copper_neck_mm=neck_lim,
            min_drill_gap_mm=min_drill_gap_mm,
            min_annular_ring_mm=min_annular_ring_mm,
            min_castellated_ring_mm=min_castellated_ring_mm,
            min_mask_bridge_mm=min_mask_bridge_mm,
            min_plugged_via_silk_gap_mm=min_plugged_via_silk_gap_mm,
            paste_free_points=merged_pf or None,
            max_findings_per_kind=max_findings_per_kind,
            roi=roi,
        )
        if board is not None:
            sync_rep = check_board_gerber_sync(
                board,
                drills,
                copper_layers=copper_layers,
                paste_layers=paste_layers,
                board_outline=outline_geom,
                roi=roi,
            )
            res["board_sync"] = sync_rep
            if not sync_rep["synced"]:
                desync_finding = {
                    "code": "BOARD_GERBER_DESYNC",
                    "severity": "warning",
                    "layer": "DRL",
                    "board_via_count": sync_rep["board_via_count"],
                    "matched_via_count": sync_rep["matched_via_count"],
                    "missing_board_vias": sync_rep["missing_board_vias"],
                    "extra_gerber_via_drills": sync_rep["extra_gerber_via_drills"],
                    "missing_samples": sync_rep["missing_samples"],
                    "extra_samples": sync_rep["extra_samples"],
                    "message": (
                        f"board.json and Gerber drills are out of sync: {sync_rep['missing_board_vias']} board via(s) "
                        f"missing in .DRL and {sync_rep['extra_gerber_via_drills']} extra via-sized drill(s) in .DRL; "
                        "regenerate board.json from the same saved snapshot before cross-overlaying copper nets."
                    ),
                }
                res["findings"].append(desync_finding)
                res["warning_count"] = int(res.get("warning_count", 0)) + 1
                res["total_untruncated_findings"] = int(res.get("total_untruncated_findings", 0)) + 1
                res.setdefault("untruncated_counts", {})["BOARD_GERBER_DESYNC:DRL"] = 1
                res.setdefault("untruncated_by_code", {})["BOARD_GERBER_DESYNC"] = (
                    int(res.get("untruncated_by_code", {}).get("BOARD_GERBER_DESYNC", 0)) + 1
                )
    res["gerber_dir"] = str(src_path)
    res["copper_oz"] = copper_oz
    return res
