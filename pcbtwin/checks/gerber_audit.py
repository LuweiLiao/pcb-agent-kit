"""Polarity-merged RS-274X Gerber + Excellon DRL pre-fab auditor (``pcbtwin gerber-audit``).

Audits real manufacturing outputs rather than raw EDA internal primitives (eliminating false
positives from unmerged ``FILL`` / ``POURED`` polygons and catching defects hidden from DRC):

1. ``COPPER_MICRO_SLIT``: narrow etched copper air gaps below ``min_copper_gap_mm``
   (e.g. ``0.20 mm`` for 2 oz outer/inner copper, ``0.127 mm`` for 1 oz) via true dark/clear
   polarity merge followed by morphological closing.
2. ``COPPER_NARROW_NECK``: thin copper slivers/necks below ``min_copper_neck_mm`` via
   morphological opening on the merged copper geometry.
3. ``DRILL_TO_DRILL_SPACING``: edge-to-edge wall thickness between any two finished drills
   below ``min_drill_gap_mm`` (default ``0.20 mm``).
4. ``ANNULAR_RING_VIOLATION`` / ``CASTELLATED_RING_VIOLATION``: copper annular ring around
   plated drills (measured on merged copper, including tangential ring width on board-edge
   castellated half-holes where ``min_castellated_ring_mm = 0.18 mm``).
5. ``MASK_BRIDGE_VIOLATION``: narrow soldermask dams between adjacent GTS/GBS openings
   below ``min_mask_bridge_mm`` (default ``0.08 mm``).
6. ``PASTE_ON_FORBIDDEN_PAD``: unwanted solder paste coverage on designated paste-free
   pads (e.g. spring-pin debug/SWD probe pads or DNP pads).
"""
from __future__ import annotations

import math
import warnings
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union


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
    board_outline: Any | None = None,
    min_copper_gap_mm: float = 0.127,
    min_copper_neck_mm: float = 0.127,
    min_drill_gap_mm: float = 0.20,
    min_annular_ring_mm: float = 0.15,
    min_castellated_ring_mm: float = 0.18,
    min_mask_bridge_mm: float = 0.08,
    paste_free_points: list[dict[str, Any]] | None = None,
    min_feature_area_mm2: float = 0.002,
    max_findings_per_kind: int = 50,
) -> dict[str, Any]:
    """Run real-manufacturing morphological & clearance checks on polarity-merged geometries."""
    findings: list[dict[str, Any]] = []
    drills = drills or []
    mask_layers = mask_layers or {}
    paste_layers = paste_layers or {}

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
            cnt = 0
            for poly in _iter_polygons(slits):
                if poly.area < min_feature_area_mm2:
                    continue
                # True slit has high aspect ratio or spans beyond corner fillet
                minx, miny, maxx, maxy = poly.bounds
                span = max(maxx - minx, maxy - miny)
                if span < min_copper_gap_mm * 0.85:
                    continue
                c = poly.centroid
                findings.append(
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
                cnt += 1
                if cnt >= max_findings_per_kind:
                    break

        # Narrow copper necks / slivers
        if min_copper_neck_mm > 0:
            r_neck = min_copper_neck_mm * 0.5
            opened = geom.buffer(-r_neck, quad_segs=8).buffer(r_neck, quad_segs=8)
            necks = geom.difference(opened)
            cnt = 0
            for poly in _iter_polygons(necks):
                if poly.area < min_feature_area_mm2 * 2.0:
                    continue
                minx, miny, maxx, maxy = poly.bounds
                span = max(maxx - minx, maxy - miny)
                if span < min_copper_neck_mm * 1.2:
                    continue
                c = poly.centroid
                findings.append(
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
                cnt += 1
                if cnt >= max_findings_per_kind:
                    break

    # 2. Drill-to-drill (and G85 slot-to-drill) wall spacing
    if len(drills) >= 2 and min_drill_gap_mm > 0:
        d_cnt = 0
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
                    findings.append(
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
                    d_cnt += 1
                    if d_cnt >= max_findings_per_kind:
                        break
            if d_cnt >= max_findings_per_kind:
                break

    # 3. Plated drill annular ring & castellated half-hole tangential ring check
    outer_layers = {k: v for k, v in copper_layers.items() if k.upper() in {"TOP", "BOT", "GTL", "GBL"}}
    if not outer_layers:
        outer_layers = copper_layers
    outline_boundary = board_outline.boundary if board_outline is not None and not board_outline.is_empty else None

    for lname, cu in sorted(outer_layers.items()):
        if cu is None or cu.is_empty:
            continue
        r_cnt = 0
        for d in drills:
            if not d.get("plated", True):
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
                # Estimate minimum actual ring width via distance from hole rim to copper boundary
                code = "CASTELLATED_RING_VIOLATION" if is_castellated else "ANNULAR_RING_VIOLATION"
                findings.append(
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
                r_cnt += 1
                if r_cnt >= max_findings_per_kind:
                    break

    # 4. Soldermask bridge width check (gap between adjacent mask openings)
    for mname, mgeom in sorted(mask_layers.items()):
        if mgeom is None or mgeom.is_empty or min_mask_bridge_mm <= 0:
            continue
        r_br = min_mask_bridge_mm * 0.5
        closed = mgeom.buffer(r_br, quad_segs=8).buffer(-r_br, quad_segs=8)
        bridges = closed.difference(mgeom)
        b_cnt = 0
        for poly in _iter_polygons(bridges):
            if poly.area < min_feature_area_mm2:
                continue
            minx, miny, maxx, maxy = poly.bounds
            span = max(maxx - minx, maxy - miny)
            if span < min_mask_bridge_mm * 0.85:
                continue
            c = poly.centroid
            findings.append(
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
            b_cnt += 1
            if b_cnt >= max_findings_per_kind:
                break

    # 5. Forbidden paste check (spring-pin/testpoint/DNP pads must have 0 paste)
    for pf in paste_free_points or []:
        side = str(pf.get("side", "TOP")).upper()
        px, py = float(pf["x"]), float(pf["y"])
        rad = float(pf.get("radius_mm", 0.45))
        probe = Point(px, py).buffer(rad, quad_segs=16)
        for pname, pgeom in paste_layers.items():
            if side in pname.upper() or (side == "TOP" and "GTP" in pname.upper()) or (side == "BOT" and "GBP" in pname.upper()):
                if pgeom is not None and not pgeom.is_empty:
                    ov = pgeom.intersection(probe)
                    if ov.area > 0.001:
                        findings.append(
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

    err_count = sum(1 for f in findings if f["severity"] == "error")
    warn_count = sum(1 for f in findings if f["severity"] == "warning")
    return {
        "ok": err_count == 0,
        "copper_layers_checked": sorted(copper_layers.keys()),
        "mask_layers_checked": sorted(mask_layers.keys()),
        "paste_layers_checked": sorted(paste_layers.keys()),
        "drill_count": len(drills),
        "error_count": err_count,
        "warning_count": warn_count,
        "findings": findings,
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
    paste_free_points: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Auto-discover RS-274X & Excellon DRL files in ``gerber_dir`` and run ``audit_gerber_geometry``."""
    gdir = Path(gerber_dir)
    if not gdir.is_dir():
        raise ValueError(f"Gerber directory does not exist: {gdir}")

    gap_lim = min_copper_gap_mm if min_copper_gap_mm is not None else (0.20 if copper_oz >= 2.0 else 0.127)
    neck_lim = min_copper_neck_mm if min_copper_neck_mm is not None else (0.20 if copper_oz >= 2.0 else 0.127)

    copper_layers: dict[str, Any] = {}
    mask_layers: dict[str, Any] = {}
    paste_layers: dict[str, Any] = {}
    drl_files: list[Path] = []
    outline_geom: Any = None

    for fp in sorted(gdir.iterdir()):
        if not fp.is_file():
            continue
        ext = fp.suffix.upper()
        name_u = fp.name.upper()
        if ext in {".DRL", ".XLN"} or ("DRILL" in name_u and ext == ".TXT"):
            drl_files.append(fp)
        elif ext == ".GTL" or "TOPLAYER" in name_u:
            copper_layers["GTL"] = gerber_file_to_geometry(fp)
        elif ext == ".GBL" or "BOTTOMLAYER" in name_u:
            copper_layers["GBL"] = gerber_file_to_geometry(fp)
        elif len(ext) == 3 and ext.startswith(".G") and ext[2].isdigit():
            copper_layers[ext[1:]] = gerber_file_to_geometry(fp)
        elif ext == ".GTS" or "TOPSOLDERMASK" in name_u:
            mask_layers["GTS"] = gerber_file_to_geometry(fp)
        elif ext == ".GBS" or "BOTTOMSOLDERMASK" in name_u:
            mask_layers["GBS"] = gerber_file_to_geometry(fp)
        elif ext == ".GTP" or "TOPPASTE" in name_u:
            paste_layers["GTP"] = gerber_file_to_geometry(fp)
        elif ext == ".GBP" or "BOTTOMPASTE" in name_u:
            paste_layers["GBP"] = gerber_file_to_geometry(fp)
        elif ext in {".GKO", ".GM1"} or "BOARDOUTLINE" in name_u:
            raw_out = gerber_file_to_geometry(fp)
            if raw_out is not None and not raw_out.is_empty:
                outline_geom = raw_out.convex_hull

    drills = load_excellon_drills(drl_files)
    res = audit_gerber_geometry(
        copper_layers=copper_layers,
        drills=drills,
        mask_layers=mask_layers,
        paste_layers=paste_layers,
        board_outline=outline_geom,
        min_copper_gap_mm=gap_lim,
        min_copper_neck_mm=neck_lim,
        min_drill_gap_mm=min_drill_gap_mm,
        min_annular_ring_mm=min_annular_ring_mm,
        min_castellated_ring_mm=min_castellated_ring_mm,
        min_mask_bridge_mm=min_mask_bridge_mm,
        paste_free_points=paste_free_points,
    )
    res["gerber_dir"] = str(gdir)
    res["copper_oz"] = copper_oz
    return res
