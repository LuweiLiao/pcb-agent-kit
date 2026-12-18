"""Offline OpenCascade (OCP) PCBA-to-enclosure 3D B-Rep clearance, tolerance-sweep & laser-DXF auditor (``pcbtwin mech-fit``).

Evaluates true 3D B-Rep geometry completely offline without opening SolidWorks:
1. ``HARD_INTERFERENCE``: exact Boolean intersection volume > ``interference_vol_mm3`` between any
   PCBA solid and any enclosure/shell solid (top lid, bottom cover, light pipe, guard, heatsink).
2. ``TIGHT_CLEARANCE``: exact ``BRepExtrema_DistShapeShape`` minimum distance below
   ``min_clearance_mm`` (default ``0.15 mm``).
3. ``TOLERANCE_BUDGET_BREACH``: nominal clearance minus ``tolerance_budget_mm`` < 0 (stackup of
   CNC window, housing contour, SMT placement, and assembly eccentricity tolerances).
4. ``Z_SWEEP``: evaluates multiple board-thickness Z offsets (e.g. ``-0.16, 0, +0.16 mm`` for a
   ``1.44–1.76 mm`` fab thickness band) to catch worst-case clamping or roof hits.
5. ``LASER_DXF_AUDIT``: validates 1:1 mm laser-marking DXFs (unit header, ``MARK``/``OUTLINE``
   layers, non-empty contours, and bounding-box match against the CNC blank shell).
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any


def _require_ocp() -> None:
    try:
        import OCP.STEPControl  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "OpenCascade Python bindings (OCP / cadquery-ocp) are required for STEP B-Rep mech-fit. "
            "Install `cadquery-ocp` in the active Python environment."
        ) from exc


def _shape_bbox(shape: Any) -> tuple[float, float, float, float, float, float]:
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib

    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, True, False)
    pmin = box.CornerMin()
    pmax = box.CornerMax()
    return (
        float(pmin.X()),
        float(pmin.Y()),
        float(pmin.Z()),
        float(pmax.X()),
        float(pmax.Y()),
        float(pmax.Z()),
    )


def _shape_volume(shape: Any) -> float:
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    return float(props.Mass())


def _aabb_min_dist(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    dx = max(0.0, a[0] - b[3], b[0] - a[3])
    dy = max(0.0, a[1] - b[4], b[1] - a[4])
    dz = max(0.0, a[2] - b[5], b[2] - a[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _translate_shape_z(shape: Any, dz: float) -> Any:
    if abs(dz) < 1e-12:
        return shape
    from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
    from OCP.gp import gp_Trsf, gp_Vec

    trsf = gp_Trsf()
    trsf.SetTranslation(gp_Vec(0.0, 0.0, float(dz)))
    return BRepBuilderAPI_Transform(shape, trsf, True).Shape()


def load_step_solids(step_path: str | Path) -> list[dict[str, Any]]:
    """Load all B-Rep solids from a STEP file with precomputed AABBs and volumes."""
    _require_ocp()
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    p = Path(step_path)
    reader = STEPControl_Reader()
    status = reader.ReadFile(str(p))
    if status != IFSelect_RetDone:
        raise ValueError(f"Failed to read STEP file: {p} (status={status})")
    reader.TransferRoots()
    shape = reader.OneShape()

    solids: list[dict[str, Any]] = []
    exp = TopExp_Explorer(shape, TopAbs_SOLID)
    idx = 0
    while exp.More():
        solid = exp.Current()
        bb = _shape_bbox(solid)
        vol = _shape_volume(solid)
        dx = bb[3] - bb[0]
        dy = bb[4] - bb[1]
        dz = bb[5] - bb[2]
        solids.append(
            {
                "index": idx,
                "name": f"{p.stem}#{idx}",
                "shape": solid,
                "bbox": [round(v, 5) for v in bb],
                "dims_mm": [round(dx, 4), round(dy, 4), round(dz, 4)],
                "area_xy_mm2": round(dx * dy, 3),
                "volume_mm3": round(vol, 5),
            }
        )
        idx += 1
        exp.Next()
    return solids


def _identify_substrate_index(solids: list[dict[str, Any]]) -> int | None:
    """Heuristically identify the PCB substrate solid (largest XY footprint with board-like thickness)."""
    if len(solids) <= 1:
        return None
    best_i: int | None = None
    best_area = 0.0
    for s in solids:
        dx, dy, dz = s["dims_mm"]
        if 0.35 <= dz <= 4.0 and dx * dy > best_area:
            best_area = dx * dy
            best_i = s["index"]
    return best_i


def audit_step_fit(
    pcba_step: str | Path,
    shell_steps: list[str | Path],
    *,
    min_clearance_mm: float = 0.15,
    tolerance_budget_mm: float = 0.0,
    z_offsets_mm: list[float] | tuple[float, ...] = (0.0,),
    skip_substrate: bool = False,
    interference_vol_mm3: float = 1e-4,
    contact_tol_mm: float = 1e-4,
    cull_margin_mm: float = 0.50,
) -> dict[str, Any]:
    """Audit exact 3D B-Rep interference & clearance between a PCBA STEP and one or more shell STEPs."""
    _require_ocp()
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    pcba_solids = load_step_solids(pcba_step)
    substrate_idx = _identify_substrate_index(pcba_solids) if skip_substrate else None

    loaded_shells: list[tuple[str, list[dict[str, Any]]]] = [
        (Path(sp).stem, load_step_solids(sp)) for sp in shell_steps
    ]

    findings: list[dict[str, Any]] = []
    worst_per_shell: dict[str, dict[str, Any]] = {}
    search_cap = max(min_clearance_mm + tolerance_budget_mm + cull_margin_mm, 1.0)

    for dz in z_offsets_mm:
        shifted_pcba = []
        for s in pcba_solids:
            if substrate_idx is not None and s["index"] == substrate_idx:
                continue
            shp = _translate_shape_z(s["shape"], dz)
            bb = list(s["bbox"])
            bb[2] += dz
            bb[5] += dz
            shifted_pcba.append((s, shp, tuple(bb)))

        for shell_name, shell_solids in loaded_shells:
            shell_min = float("inf")
            shell_worst: dict[str, Any] | None = None
            for s_meta, p_shp, p_bb in shifted_pcba:
                for sh_meta in shell_solids:
                    sh_bb = tuple(sh_meta["bbox"])
                    lb = _aabb_min_dist(p_bb, sh_bb)
                    if lb > search_cap and lb > shell_min:
                        continue
                    ext = BRepExtrema_DistShapeShape(p_shp, sh_meta["shape"])
                    ext.Perform()
                    if not ext.IsDone():
                        continue
                    dist = float(ext.Value())
                    vol = 0.0
                    if dist <= contact_tol_mm:
                        common = BRepAlgoAPI_Common(p_shp, sh_meta["shape"])
                        common.Build()
                        if common.IsDone():
                            vol = max(0.0, _shape_volume(common.Shape()))
                    if dist < shell_min:
                        shell_min = dist
                        shell_worst = {
                            "shell": shell_name,
                            "shell_solid": sh_meta["name"],
                            "pcba_solid": s_meta["name"],
                            "z_offset_mm": round(float(dz), 4),
                            "min_clearance_mm": round(dist, 5),
                            "overlap_vol_mm3": round(vol, 5),
                        }
                    if vol > interference_vol_mm3:
                        findings.append(
                            {
                                "code": "HARD_INTERFERENCE",
                                "severity": "error",
                                "shell": shell_name,
                                "shell_solid": sh_meta["name"],
                                "pcba_solid": s_meta["name"],
                                "z_offset_mm": round(float(dz), 4),
                                "min_clearance_mm": 0.0,
                                "overlap_vol_mm3": round(vol, 5),
                                "message": (
                                    f"Hard 3D interference ({vol:.4f} mm^3) between {s_meta['name']} "
                                    f"and {sh_meta['name']} at dZ={dz:+.3f} mm."
                                ),
                            }
                        )
                    elif dist < min_clearance_mm:
                        findings.append(
                            {
                                "code": "TIGHT_CLEARANCE",
                                "severity": "warning",
                                "shell": shell_name,
                                "shell_solid": sh_meta["name"],
                                "pcba_solid": s_meta["name"],
                                "z_offset_mm": round(float(dz), 4),
                                "min_clearance_mm": round(dist, 5),
                                "limit_mm": min_clearance_mm,
                                "message": (
                                    f"Tight clearance {dist:.4f} mm < {min_clearance_mm:.3f} mm between "
                                    f"{s_meta['name']} and {sh_meta['name']} at dZ={dz:+.3f} mm."
                                ),
                            }
                        )
                    elif tolerance_budget_mm > 0 and (dist - tolerance_budget_mm) < 0:
                        findings.append(
                            {
                                "code": "TOLERANCE_BUDGET_BREACH",
                                "severity": "warning",
                                "shell": shell_name,
                                "shell_solid": sh_meta["name"],
                                "pcba_solid": s_meta["name"],
                                "z_offset_mm": round(float(dz), 4),
                                "min_clearance_mm": round(dist, 5),
                                "worst_case_margin_mm": round(dist - tolerance_budget_mm, 5),
                                "message": (
                                    f"Nominal clearance {dist:.4f} mm cannot absorb ±{tolerance_budget_mm:.3f} mm "
                                    f"tolerance budget (worst-case {dist - tolerance_budget_mm:+.4f} mm)."
                                ),
                            }
                        )
            if shell_worst is not None:
                prev = worst_per_shell.get(shell_name)
                if prev is None or shell_worst["min_clearance_mm"] < prev["min_clearance_mm"]:
                    worst_per_shell[shell_name] = shell_worst

    hard_cnt = sum(1 for f in findings if f["code"] == "HARD_INTERFERENCE")
    tight_cnt = sum(1 for f in findings if f["code"] in {"TIGHT_CLEARANCE", "TOLERANCE_BUDGET_BREACH"})
    return {
        "ok": hard_cnt == 0 and tight_cnt == 0,
        "pcba_step": str(pcba_step),
        "pcba_solid_count": len(pcba_solids),
        "substrate_skipped_index": substrate_idx,
        "shell_count": len(loaded_shells),
        "z_offsets_mm": [float(z) for z in z_offsets_mm],
        "hard_interference_count": hard_cnt,
        "tight_clearance_count": tight_cnt,
        "worst_per_shell": worst_per_shell,
        "findings": findings,
    }


def audit_laser_dxf(
    dxf_path: str | Path,
    *,
    required_layers: tuple[str, ...] = ("MARK", "OUTLINE"),
    expected_size_mm: tuple[float, float] | None = None,
    size_tol_mm: float = 0.5,
) -> dict[str, Any]:
    """Audit a 1:1 mm laser-marking or gasket-cut DXF for units, required layers & bounding box."""
    import ezdxf
    from ezdxf import bbox as dxf_bbox

    p = Path(dxf_path)
    doc = ezdxf.readfile(str(p))
    msp = doc.modelspace()
    findings: list[dict[str, Any]] = []

    insunits = int(doc.header.get("$INSUNITS", 0))
    # 4 = Millimeters, 0 = Unitless (warn if not explicitly mm)
    if insunits != 4:
        findings.append(
            {
                "code": "DXF_UNITS_NOT_MM",
                "severity": "warning" if insunits == 0 else "error",
                "insunits": insunits,
                "message": f"DXF $INSUNITS={insunits} (expected 4 = millimeters for 1:1 laser/CNC).",
            }
        )

    layer_counts: dict[str, int] = {}
    for ent in msp:
        lname = str(ent.dxf.layer)
        layer_counts[lname] = layer_counts.get(lname, 0) + 1

    upper_layers = {k.upper(): v for k, v in layer_counts.items()}
    for req in required_layers:
        if upper_layers.get(req.upper(), 0) == 0:
            findings.append(
                {
                    "code": "DXF_MISSING_LAYER_ENTITIES",
                    "severity": "error",
                    "layer": req,
                    "message": f"Required DXF layer {req!r} has 0 entities in modelspace.",
                }
            )

    ext = dxf_bbox.extents(msp, fast=True)
    size_xy = None
    if ext.has_data:
        dx = float(ext.size.x)
        dy = float(ext.size.y)
        size_xy = [round(dx, 4), round(dy, 4)]
        if expected_size_mm is not None:
            ex, ey = sorted([float(expected_size_mm[0]), float(expected_size_mm[1])])
            ax, ay = sorted([dx, dy])
            if abs(ax - ex) > size_tol_mm or abs(ay - ey) > size_tol_mm:
                findings.append(
                    {
                        "code": "DXF_SIZE_MISMATCH",
                        "severity": "error",
                        "actual_mm": size_xy,
                        "expected_mm": [round(expected_size_mm[0], 4), round(expected_size_mm[1], 4)],
                        "tol_mm": size_tol_mm,
                        "message": (
                            f"DXF extents {size_xy} mm do not match expected {list(expected_size_mm)} mm "
                            f"(tol ±{size_tol_mm} mm)."
                        ),
                    }
                )
    else:
        findings.append(
            {
                "code": "DXF_EMPTY_MODELSPACE",
                "severity": "error",
                "message": "DXF modelspace contains no measurable geometry.",
            }
        )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "dxf_path": str(p),
        "insunits": insunits,
        "entity_count": sum(layer_counts.values()),
        "layer_counts": layer_counts,
        "size_xy_mm": size_xy,
        "error_count": err_count,
        "findings": findings,
    }
