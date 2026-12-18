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
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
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


_XT_SCH_RE = re.compile(r"\bSCH_(\d{4,9})(?:_\d+)?\b")


def parse_parasolid_schema_token(token: str) -> float | None:
    """Decode a Parasolid ``SCH_<digits>`` token (e.g. ``'3601228' -> 36.1``, ``'3300253' -> 33.0``)."""
    if not token or not token.isdigit() or len(token) < 4:
        return None
    major = int(token[:2])
    # Modern Parasolid tokens use 2-digit minor (e.g. 3601xxx -> 36.1, 3300xxx -> 33.0);
    # older 5-digit tokens (e.g. 13006 -> 13.0) use 1-digit minor.
    if len(token) >= 6:
        minor = int(token[2:4])
    else:
        minor = int(token[2:3])
    return round(major + minor / 10.0, 2)


def audit_parasolid_xt(
    xt_paths: list[str | Path],
    *,
    max_schema_version: float = 34.0,
) -> dict[str, Any]:
    """Audit Parasolid ``.x_t`` headers against a target CAD max schema version (e.g. ``34.0`` for SW 2022)."""
    findings: list[dict[str, Any]] = []
    files_checked: list[dict[str, Any]] = []

    for raw_p in xt_paths:
        p = Path(raw_p)
        head = p.read_bytes()[:8192].decode("latin-1", errors="replace")
        m = _XT_SCH_RE.search(head)
        if not m:
            findings.append(
                {
                    "code": "XT_HEADER_MISSING",
                    "severity": "error",
                    "file": str(p),
                    "message": f"Parasolid header token SCH_<digits> not found in {p.name}.",
                }
            )
            files_checked.append({"file": str(p), "schema_token": None, "schema_version": None})
            continue

        tok = m.group(1)
        ver = parse_parasolid_schema_token(tok)
        files_checked.append({"file": str(p), "schema_token": f"SCH_{tok}", "schema_version": ver})
        if ver is None or ver > max_schema_version + 1e-9:
            findings.append(
                {
                    "code": "XT_SCHEMA_TOO_NEW",
                    "severity": "error",
                    "file": str(p),
                    "schema_token": f"SCH_{tok}",
                    "schema_version": ver,
                    "max_schema_version": max_schema_version,
                    "message": (
                        f"{p.name} uses Parasolid schema v{ver} (SCH_{tok}), exceeding target limit "
                        f"v{max_schema_version} (e.g. SolidWorks 2022 supports <= v34.0; export v33.0)."
                    ),
                }
            )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "file_count": len(files_checked),
        "max_schema_version": max_schema_version,
        "files": files_checked,
        "error_count": err_count,
        "findings": findings,
    }


_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_RGB_OP_RE = re.compile(
    r"(?:^|[\s\[\]])(0?\.\d+|0|1(?:\.0+)?)\s+(0?\.\d+|0|1(?:\.0+)?)\s+(0?\.\d+|0|1(?:\.0+)?)\s+(rg|RG|sc|SC|scn|SCN)\b"
)


def _iter_pdf_decoded_streams(raw_pdf: bytes) -> list[str]:
    texts: list[str] = []
    for m in _PDF_STREAM_RE.finditer(raw_pdf):
        chunk = m.group(1)
        decoded: bytes | None = None
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decoded = zlib.decompress(chunk, wbits)
                break
            except zlib.error:
                continue
        buf = decoded if decoded is not None else chunk
        if any(op in buf for op in (b" rg", b" RG", b" sc", b" SC")):
            texts.append(buf.decode("latin-1", errors="ignore"))
    return texts


def audit_drawing_pdf_dangling(
    pdf_paths: list[str | Path],
    *,
    target_rgb: tuple[float, float, float] = (128.0 / 255.0, 128.0 / 255.0, 0.0),
    color_tol: float = 0.025,
) -> dict[str, Any]:
    """Scan vector engineering-drawing PDFs for SolidWorks olive-yellow (``#808000``) dangling dimensions."""
    findings: list[dict[str, Any]] = []
    files_checked: list[dict[str, Any]] = []
    tr, tg, tb = target_rgb

    for raw_p in pdf_paths:
        p = Path(raw_p)
        streams = _iter_pdf_decoded_streams(p.read_bytes())
        hit_count = 0
        sample_ops: list[str] = []
        for st in streams:
            for m in _PDF_RGB_OP_RE.finditer(st):
                r, g, b = float(m.group(1)), float(m.group(2)), float(m.group(3))
                if abs(r - tr) <= color_tol and abs(g - tg) <= color_tol and abs(b - tb) <= color_tol:
                    hit_count += 1
                    if len(sample_ops) < 5:
                        sample_ops.append(m.group(0).strip())
        files_checked.append({"file": str(p), "stream_count": len(streams), "dangling_color_hits": hit_count})
        if hit_count > 0:
            findings.append(
                {
                    "code": "PDF_DANGLING_ANNOTATION_COLOR",
                    "severity": "error",
                    "file": str(p),
                    "dangling_color_hits": hit_count,
                    "sample_operators": sample_ops,
                    "message": (
                        f"{p.name} contains {hit_count} olive-yellow (#808000) vector color operator(s), "
                        "indicating unresolved SolidWorks dangling dimensions/callouts."
                    ),
                }
            )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "file_count": len(files_checked),
        "files": files_checked,
        "error_count": err_count,
        "findings": findings,
    }


_EXCEL_ERR_VALUES = {"#NAME?", "#REF!", "#VALUE!", "#DIV/0!", "#NUM!", "#NULL!", "#N/A", "#ERR!"}
_QUOTED_STR_RE = re.compile(r'"(?:""|[^"])*"')
_PROSE_NON_FORMULA_RE = re.compile(r"[\u4e00-\u9fff\uff00-\uffef]")


def audit_xlsx_formulas(xlsx_paths: list[str | Path]) -> dict[str, Any]:
    """Audit ``.xlsx`` workbooks for accidental leading-``=`` prose serialized as ``<f>`` formulas or formula errors."""
    findings: list[dict[str, Any]] = []
    files_checked: list[dict[str, Any]] = []

    for raw_p in xlsx_paths:
        p = Path(raw_p)
        formula_cells = 0
        bad_cells = 0
        with zipfile.ZipFile(p, "r") as zf:
            sheet_names = sorted(
                n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
            )
            for sname in sheet_names:
                root = ET.fromstring(zf.read(sname))
                for cell in root.iter():
                    if not cell.tag.endswith("}c") and cell.tag != "c":
                        continue
                    cell_ref = cell.attrib.get("r", "")
                    cell_type = cell.attrib.get("t", "")
                    f_text: str | None = None
                    v_text: str | None = None
                    for child in cell:
                        if child.tag.endswith("}f") or child.tag == "f":
                            f_text = child.text or ""
                        elif child.tag.endswith("}v") or child.tag == "v":
                            v_text = (child.text or "").strip()

                    if f_text is not None:
                        formula_cells += 1
                        stripped_quotes = _QUOTED_STR_RE.sub("", f_text).strip()
                        is_prose = bool(_PROSE_NON_FORMULA_RE.search(stripped_quotes)) or (
                            bool(stripped_quotes)
                            and not re.search(r"[A-Za-z0-9_+\-*/^&<>=()!:]", stripped_quotes)
                        )
                        if is_prose:
                            bad_cells += 1
                            findings.append(
                                {
                                    "code": "XLSX_ACCIDENTAL_PROSE_FORMULA",
                                    "severity": "error",
                                    "file": str(p),
                                    "sheet": Path(sname).stem,
                                    "cell": cell_ref,
                                    "formula": f_text,
                                    "message": (
                                        f"{p.name}:{Path(sname).stem}!{cell_ref} contains prose inside an Excel <f> "
                                        f"formula tag ({f_text!r}); escape leading '=' as plain text."
                                    ),
                                }
                            )
                            continue

                    if cell_type == "e" or (v_text in _EXCEL_ERR_VALUES):
                        bad_cells += 1
                        findings.append(
                            {
                                "code": "XLSX_FORMULA_ERROR_VALUE",
                                "severity": "error",
                                "file": str(p),
                                "sheet": Path(sname).stem,
                                "cell": cell_ref,
                                "formula": f_text,
                                "value": v_text,
                                "message": (
                                    f"{p.name}:{Path(sname).stem}!{cell_ref} evaluates to Excel error {v_text!r}."
                                ),
                            }
                        )

        files_checked.append({"file": str(p), "formula_cells": formula_cells, "bad_cells": bad_cells})

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "file_count": len(files_checked),
        "files": files_checked,
        "error_count": err_count,
        "findings": findings,
    }
