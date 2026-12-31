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

import json
import math
import re
import struct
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


_ASCII_STL_VERTEX_RE = re.compile(
    r"^\s*vertex\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s+"
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*$",
    re.IGNORECASE,
)


def _parse_stl_triangles(
    raw: bytes,
) -> tuple[str, list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]]:
    """Parse binary or ASCII STL bytes into a list of 3-vertex triangles."""
    if len(raw) >= 84:
        tri_cnt = struct.unpack_from("<I", raw, 80)[0]
        head_low = raw[:512].lower()
        if 84 + tri_cnt * 50 == len(raw) and not (b"facet" in head_low and b"vertex" in head_low):
            tris: list[
                tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]
            ] = []
            payload = memoryview(raw)[84 : 84 + tri_cnt * 50]
            for rec in struct.iter_unpack("<12fH", payload):
                v0 = (round(float(rec[3]), 5), round(float(rec[4]), 5), round(float(rec[5]), 5))
                v1 = (round(float(rec[6]), 5), round(float(rec[7]), 5), round(float(rec[8]), 5))
                v2 = (round(float(rec[9]), 5), round(float(rec[10]), 5), round(float(rec[11]), 5))
                tris.append((v0, v1, v2))
            return "binary", tris

    text = raw.decode("utf-8", errors="replace")
    verts: list[tuple[float, float, float]] = []
    ascii_tris: list[
        tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]
    ] = []
    for line in text.splitlines():
        m = _ASCII_STL_VERTEX_RE.match(line)
        if m:
            verts.append((round(float(m.group(1)), 5), round(float(m.group(2)), 5), round(float(m.group(3)), 5)))
            if len(verts) == 3:
                ascii_tris.append((verts[0], verts[1], verts[2]))
                verts = []
    return "ascii", ascii_tris


def audit_stl_meshes(stl_paths: list[str | Path]) -> dict[str, Any]:
    """Audit binary or ASCII ``.stl`` meshes for watertightness, non-manifold edges & degenerate triangles."""
    findings: list[dict[str, Any]] = []
    files_checked: list[dict[str, Any]] = []

    for raw_p in stl_paths:
        p = Path(raw_p)
        fmt, tris = _parse_stl_triangles(p.read_bytes())
        if not tris:
            findings.append(
                {
                    "code": "STL_EMPTY_MESH",
                    "severity": "error",
                    "file": str(p),
                    "message": f"{p.name} contains 0 STL triangles.",
                }
            )
            files_checked.append(
                {
                    "file": str(p),
                    "format": fmt,
                    "triangle_count": 0,
                    "watertight": False,
                    "open_boundary_edges": 0,
                    "non_manifold_edges": 0,
                    "degenerate_triangles": 0,
                    "volume_mm3": 0.0,
                    "bbox_mm": None,
                }
            )
            continue

        undirected_counts: dict[tuple[tuple[float, float, float], tuple[float, float, float]], int] = {}
        directed_counts: dict[tuple[tuple[float, float, float], tuple[float, float, float]], int] = {}
        degen_cnt = 0
        signed_vol6 = 0.0
        xmin = ymin = zmin = float("inf")
        xmax = ymax = zmax = float("-inf")

        for v0, v1, v2 in tris:
            for vx, vy, vz in (v0, v1, v2):
                if vx < xmin:
                    xmin = vx
                if vx > xmax:
                    xmax = vx
                if vy < ymin:
                    ymin = vy
                if vy > ymax:
                    ymax = vy
                if vz < zmin:
                    zmin = vz
                if vz > zmax:
                    zmax = vz

            e1x, e1y, e1z = v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2]
            e2x, e2y, e2z = v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2]
            cx = e1y * e2z - e1z * e2y
            cy = e1z * e2x - e1x * e2z
            cz = e1x * e2y - e1y * e2x
            area2 = math.sqrt(cx * cx + cy * cy + cz * cz)
            if len({v0, v1, v2}) < 3 or area2 <= 2e-12:
                degen_cnt += 1
                if len({v0, v1, v2}) < 3:
                    continue

            signed_vol6 += (
                v0[0] * (v1[1] * v2[2] - v1[2] * v2[1])
                - v0[1] * (v1[0] * v2[2] - v1[2] * v2[0])
                + v0[2] * (v1[0] * v2[1] - v1[1] * v2[0])
            )
            for a, b in ((v0, v1), (v1, v2), (v2, v0)):
                directed_counts[(a, b)] = directed_counts.get((a, b), 0) + 1
                ek = (a, b) if a < b else (b, a)
                undirected_counts[ek] = undirected_counts.get(ek, 0) + 1

        open_edges = sum(1 for c in undirected_counts.values() if c == 1)
        non_manifold = sum(
            1
            for ek, c in undirected_counts.items()
            if c > 2 or directed_counts.get(ek, 0) > 1 or directed_counts.get((ek[1], ek[0]), 0) > 1
        )
        watertight = (open_edges == 0) and (non_manifold == 0) and (len(undirected_counts) > 0)
        vol_mm3 = round(abs(signed_vol6) / 6.0, 5)
        bbox_mm = [round(xmin, 5), round(ymin, 5), round(zmin, 5), round(xmax, 5), round(ymax, 5), round(zmax, 5)]

        if open_edges > 0:
            findings.append(
                {
                    "code": "STL_OPEN_BOUNDARY_EDGES",
                    "severity": "error",
                    "file": str(p),
                    "open_boundary_edges": open_edges,
                    "message": f"{p.name} is not watertight ({open_edges} open boundary edge(s)).",
                }
            )
        if non_manifold > 0:
            findings.append(
                {
                    "code": "STL_NON_MANIFOLD_EDGES",
                    "severity": "error",
                    "file": str(p),
                    "non_manifold_edges": non_manifold,
                    "message": f"{p.name} contains {non_manifold} non-manifold or inverted-winding shared edge(s).",
                }
            )
        if degen_cnt > 0:
            findings.append(
                {
                    "code": "STL_DEGENERATE_TRIANGLES",
                    "severity": "error",
                    "file": str(p),
                    "degenerate_triangles": degen_cnt,
                    "message": f"{p.name} contains {degen_cnt} zero-area or collapsed degenerate triangle(s).",
                }
            )

        files_checked.append(
            {
                "file": str(p),
                "format": fmt,
                "triangle_count": len(tris),
                "watertight": watertight,
                "open_boundary_edges": open_edges,
                "non_manifold_edges": non_manifold,
                "degenerate_triangles": degen_cnt,
                "volume_mm3": vol_mm3,
                "bbox_mm": bbox_mm,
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


def _vec3_unit(v: list[float] | tuple[float, float, float]) -> tuple[float, float, float] | None:
    vx, vy, vz = float(v[0]), float(v[1]), float(v[2])
    n = math.sqrt(vx * vx + vy * vy + vz * vz)
    if n <= 1e-12:
        return None
    return (vx / n, vy / n, vz / n)


def _polyline_arc_table(
    pts: list[tuple[float, float, float]],
) -> tuple[list[tuple[float, float, float]], list[float]]:
    clean: list[tuple[float, float, float]] = []
    cum: list[float] = []
    for raw_pt in pts:
        pt = (float(raw_pt[0]), float(raw_pt[1]), float(raw_pt[2]))
        if not clean:
            clean.append(pt)
            cum.append(0.0)
            continue
        prev = clean[-1]
        ds = math.sqrt((pt[0] - prev[0]) ** 2 + (pt[1] - prev[1]) ** 2 + (pt[2] - prev[2]) ** 2)
        if ds <= 1e-7:
            continue
        clean.append(pt)
        cum.append(cum[-1] + ds)
    return clean, cum


def _eval_polyline_at_s(
    pts: list[tuple[float, float, float]],
    cum: list[float],
    s: float,
) -> tuple[float, float, float]:
    if s <= 0.0:
        return pts[0]
    if s >= cum[-1]:
        return pts[-1]
    lo, hi = 0, len(cum) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum[mid] <= s:
            lo = mid
        else:
            hi = mid
    s0, s1 = cum[lo], cum[lo + 1]
    t = (s - s0) / max(s1 - s0, 1e-12)
    p0, p1 = pts[lo], pts[lo + 1]
    return (
        p0[0] + t * (p1[0] - p0[0]),
        p0[1] + t * (p1[1] - p0[1]),
        p0[2] + t * (p1[2] - p0[2]),
    )


def _menger_circumradius(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float:
    abx, aby, abz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    bcx, bcy, bcz = c[0] - b[0], c[1] - b[1], c[2] - b[2]
    acx, acy, acz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
    lab = math.sqrt(abx * abx + aby * aby + abz * abz)
    lbc = math.sqrt(bcx * bcx + bcy * bcy + bcz * bcz)
    lac = math.sqrt(acx * acx + acy * acy + acz * acz)
    cx = aby * acz - abz * acy
    cy = abz * acx - abx * acz
    cz = abx * acy - aby * acx
    twice_area = math.sqrt(cx * cx + cy * cy + cz * cz)
    if twice_area <= 1e-10:
        return float("inf")
    return (lab * lbc * lac) / (2.0 * twice_area)


def _measure_straight_exit(
    pts: list[tuple[float, float, float]],
    mouth_vec: tuple[float, float, float],
    *,
    required_mm: float,
    max_deflection_deg: float,
) -> tuple[float, float]:
    """Return (straight_run_mm, max_deflection_within_required_deg) from pts[0] along mouth_vec."""
    s_acc = 0.0
    straight_mm = 0.0
    still_straight = True
    worst_deg = 0.0
    for i in range(len(pts) - 1):
        p0, p1 = pts[i], pts[i + 1]
        dx, dy, dz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
        seg_len = math.sqrt(dx * dx + dy * dy + dz * dz)
        if seg_len <= 1e-9:
            continue
        dot = max(-1.0, min(1.0, (dx * mouth_vec[0] + dy * mouth_vec[1] + dz * mouth_vec[2]) / seg_len))
        ang = math.degrees(math.acos(dot))
        if s_acc < required_mm - 1e-6:
            worst_deg = max(worst_deg, ang)
        if still_straight:
            if ang <= max_deflection_deg + 1e-6:
                straight_mm += seg_len
            else:
                still_straight = False
        s_acc += seg_len
        if s_acc >= required_mm and not still_straight:
            break
    return straight_mm, worst_deg


_SELF_IGNORE_TOKENS = {
    "OWN_CONNECTOR",
    "SELF_CONNECTOR",
    "OWN_PLUG",
    "SELF_PLUG",
    "OWN_HOUSING",
    "SELF_HOUSING",
}


def audit_harness_routes(
    harness_source: dict[str, Any] | list[dict[str, Any]] | str | Path,
    *,
    min_exit_stub_mm: float = 3.0,
    min_bend_ratio: float = 1.4,
    max_exit_deflection_deg: float = 15.0,
) -> dict[str, Any]:
    """Audit 3D wire-harness centerline specs for self-connector blind ignores, exit stubs & bend radius."""
    if isinstance(harness_source, (str, Path)):
        raw = json.loads(Path(harness_source).read_text(encoding="utf-8"))
    else:
        raw = harness_source

    findings: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        if raw.get("check_harn_vs_plug") is False or raw.get("ignore_own_connector") is True:
            findings.append(
                {
                    "code": "HARNESS_BLIND_SELF_IGNORE",
                    "severity": "error",
                    "segment": "<global>",
                    "message": (
                        "Global harness collision policy disables HARN x PLUG or blindly ignores own_connector "
                        "(hides rear-housing penetrations and plug plunge collisions)."
                    ),
                }
            )
        segs_in = raw.get("segments") or raw.get("harnesses") or raw.get("routes") or []
    elif isinstance(raw, list):
        segs_in = raw
    else:
        segs_in = []

    seg_reports: list[dict[str, Any]] = []
    for idx, seg in enumerate(segs_in):
        if not isinstance(seg, dict):
            continue
        sid = str(seg.get("id") or seg.get("name") or f"seg_{idx + 1}")
        od = float(
            seg.get("od_mm")
            or seg.get("diameter_mm")
            or (2.0 * float(seg["radius_mm"]) if "radius_mm" in seg else 1.5)
        )
        od = max(od, 0.1)

        own_refs = {
            str(seg.get(k) or "").strip().upper()
            for k in (
                "from_connector",
                "to_connector",
                "start_connector",
                "end_connector",
                "from_ref",
                "to_ref",
                "own_connector",
                "plug_id",
                "start_plug",
                "end_plug",
            )
            if str(seg.get(k) or "").strip()
        }
        ig_raw = seg.get("ignore") or seg.get("ignored_solids") or seg.get("ignore_list") or []
        ig_tokens = {str(x).strip().upper() for x in ig_raw if str(x).strip()}
        bad_ig = sorted(tok for tok in ig_tokens if tok in _SELF_IGNORE_TOKENS or tok in own_refs)
        if bad_ig or seg.get("ignore_own_connector") is True or seg.get("check_harn_vs_plug") is False:
            findings.append(
                {
                    "code": "HARNESS_BLIND_SELF_IGNORE",
                    "severity": "error",
                    "segment": sid,
                    "ignored": bad_ig,
                    "message": (
                        f"Harness segment {sid!r} blindly ignores its own connector/plug ({bad_ig or 'policy flag'}); "
                        "keep housing & plug solids active (exempting <=0.5 mm mating plane only)."
                    ),
                }
            )

        raw_pts = seg.get("points") or seg.get("centerline") or seg.get("path") or []
        pts, cum = _polyline_arc_table(raw_pts)
        total_len = cum[-1] if cum else 0.0

        start_mv_raw = seg.get("start_mouth_vec") or seg.get("from_mouth_vec") or seg.get("mouth_vec")
        end_mv_raw = seg.get("end_mouth_vec") or seg.get("to_mouth_vec")
        start_stub_mm: float | None = None
        end_stub_mm: float | None = None

        if len(pts) >= 2 and float(min_exit_stub_mm) > 0.0:
            req_stub = min(float(min_exit_stub_mm), total_len)
            if start_mv_raw is not None:
                u_start = _vec3_unit(start_mv_raw)
                if u_start is not None:
                    st_mm, worst_ang = _measure_straight_exit(
                        pts,
                        u_start,
                        required_mm=float(min_exit_stub_mm),
                        max_deflection_deg=float(max_exit_deflection_deg),
                    )
                    start_stub_mm = round(st_mm, 4)
                    if st_mm + 1e-6 < req_stub or total_len + 1e-6 < float(min_exit_stub_mm):
                        findings.append(
                            {
                                "code": "HARNESS_MISSING_STRAIGHT_EXIT",
                                "severity": "error",
                                "segment": sid,
                                "end": "start",
                                "straight_exit_mm": round(st_mm, 4),
                                "required_mm": round(float(min_exit_stub_mm), 4),
                                "max_deflection_deg": round(worst_ang, 2),
                                "message": (
                                    f"Harness {sid!r} start exit bends at {st_mm:.2f} mm "
                                    f"(deflection {worst_ang:.1f} deg; required >= {min_exit_stub_mm:.2f} mm straight stub)."
                                ),
                            }
                        )
            if end_mv_raw is not None:
                u_end = _vec3_unit(end_mv_raw)
                if u_end is not None:
                    rev_pts = list(reversed(pts))
                    en_mm, worst_ang = _measure_straight_exit(
                        rev_pts,
                        u_end,
                        required_mm=float(min_exit_stub_mm),
                        max_deflection_deg=float(max_exit_deflection_deg),
                    )
                    end_stub_mm = round(en_mm, 4)
                    if en_mm + 1e-6 < req_stub or total_len + 1e-6 < float(min_exit_stub_mm):
                        findings.append(
                            {
                                "code": "HARNESS_MISSING_STRAIGHT_EXIT",
                                "severity": "error",
                                "segment": sid,
                                "end": "end",
                                "straight_exit_mm": round(en_mm, 4),
                                "required_mm": round(float(min_exit_stub_mm), 4),
                                "max_deflection_deg": round(worst_ang, 2),
                                "message": (
                                    f"Harness {sid!r} end exit bends at {en_mm:.2f} mm "
                                    f"(deflection {worst_ang:.1f} deg; required >= {min_exit_stub_mm:.2f} mm straight stub)."
                                ),
                            }
                        )

        min_r = float("inf")
        if len(pts) >= 3 and total_len > 0.0:
            window = max(0.6 * od, 0.80)
            stations = set(cum[1:-1])
            step = max(0.5 * window, 0.50)
            k = 1
            while k * step < total_len:
                stations.add(k * step)
                k += 1
            min_arm = min(0.35 * od, 0.40)
            for s_mid in sorted(stations):
                arm = min(window, s_mid, total_len - s_mid)
                if arm < min_arm:
                    continue
                pa = _eval_polyline_at_s(pts, cum, s_mid - arm)
                pb = _eval_polyline_at_s(pts, cum, s_mid)
                pc = _eval_polyline_at_s(pts, cum, s_mid + arm)
                r_cur = _menger_circumradius(pa, pb, pc)
                if r_cur < min_r:
                    min_r = r_cur

        bend_ratio = (min_r / od) if math.isfinite(min_r) else None
        if bend_ratio is not None and float(min_bend_ratio) > 0.0 and bend_ratio + 1e-6 < float(min_bend_ratio):
            findings.append(
                {
                    "code": "HARNESS_TIGHT_BEND_RADIUS",
                    "severity": "warning",
                    "segment": sid,
                    "od_mm": round(od, 4),
                    "min_bend_radius_mm": round(min_r, 4),
                    "bend_ratio": round(bend_ratio, 4),
                    "min_bend_ratio": round(float(min_bend_ratio), 4),
                    "message": (
                        f"Harness {sid!r} minimum bend radius {min_r:.3f} mm (R/OD={bend_ratio:.2f}) "
                        f"is below limit {min_bend_ratio:.2f}x for OD={od:.2f} mm."
                    ),
                }
            )

        seg_reports.append(
            {
                "id": sid,
                "od_mm": round(od, 4),
                "length_mm": round(total_len, 4),
                "start_straight_exit_mm": start_stub_mm,
                "end_straight_exit_mm": end_stub_mm,
                "min_bend_radius_mm": round(min_r, 4) if math.isfinite(min_r) else None,
                "bend_ratio": round(bend_ratio, 4) if bend_ratio is not None else None,
            }
        )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    warn_count = sum(1 for f in findings if f["severity"] == "warning")
    return {
        "ok": err_count == 0 and warn_count == 0,
        "segment_count": len(seg_reports),
        "min_exit_stub_mm": float(min_exit_stub_mm),
        "min_bend_ratio": float(min_bend_ratio),
        "error_count": err_count,
        "warning_count": warn_count,
        "segments": seg_reports,
        "findings": findings,
    }


_COARSE_METRIC_PITCH_MM: dict[float, float] = {
    1.0: 0.25,
    1.2: 0.25,
    1.4: 0.30,
    1.6: 0.35,
    2.0: 0.40,
    2.5: 0.45,
    3.0: 0.50,
    3.5: 0.60,
    4.0: 0.70,
    5.0: 0.80,
    6.0: 1.00,
    8.0: 1.25,
    10.0: 1.50,
}

_METRIC_THREAD_RE = re.compile(r"\bM(\d+(?:\.\d+)?)(?:\s*[xX×]\s*(\d+(?:\.\d+)?))?\b", re.IGNORECASE)
_AUX_CATEGORY_TOKENS = frozenset(
    {
        "AUX",
        "AUXILIARY",
        "CONSUMABLE",
        "ADHESIVE",
        "FOAM",
        "WASHER",
        "STRAP",
        "TAPE",
        "HARDWARE_AUX",
    }
)
_CONSUMABLE_OR_WASHER_RE = re.compile(
    r"(?:\bvhb\b|adhesive|double[-_ ]?sided[-_ ]?tape|\bporon\b|\beva\b|\bfoam\b|\bvelcro\b|"
    r"\bstrap\b|zip[-_ ]?tie|\bloctite\b|\brtv\b|threadlocker|\bwasher\b|"
    r"双面胶|泡棉|魔术贴|扎带|螺纹胶|垫圈|垫片|齿垫)",
    re.IGNORECASE,
)
_UNMODELED_BOSS_TOKENS = frozenset(
    {
        "UNMODELED",
        "MISSING",
        "NONE",
        "TBD",
        "BOSS_OR_VHB",
        "BOSSES_OR_VHB",
        "VHB_FALLBACK",
    }
)


def _infer_metric_pitch_mm(item: dict[str, Any]) -> float | None:
    if item.get("pitch_mm") is not None:
        p = float(item["pitch_mm"])
        return p if p > 0 else None
    for key in ("thread", "spec", "size", "name", "id"):
        raw_s = str(item.get(key) or "").strip()
        if not raw_s:
            continue
        m = _METRIC_THREAD_RE.search(raw_s)
        if not m:
            continue
        dia = float(m.group(1))
        if m.group(2) is not None:
            second = float(m.group(2))
            # Distinguish fine pitch (e.g. M6x0.75) from screw length (e.g. M2x5)
            if 0.15 <= second <= 1.75 and second < 0.45 * dia:
                return second
        for ref_dia, pitch in _COARSE_METRIC_PITCH_MM.items():
            if abs(dia - ref_dia) <= 1e-3:
                return pitch
    return None


def audit_fastener_manifest(
    fastener_source: dict[str, Any] | list[dict[str, Any]] | str | Path,
    *,
    min_engagement_turns: float = 1.5,
    min_nyloc_protrusion_mm: float = 1.0,
) -> dict[str, Any]:
    """Audit whole-product fastener ledgers for total drift, consumable mixing, unmodeled bosses & tool envelopes."""
    if isinstance(fastener_source, (str, Path)):
        raw = json.loads(Path(fastener_source).read_text(encoding="utf-8"))
    else:
        raw = fastener_source

    declared_total: int | None = None
    items_in: list[Any] = []
    aux_in: list[Any] = []
    if isinstance(raw, dict):
        for k in ("declared_total", "declared_primary_total", "fastener_count"):
            if raw.get(k) is not None:
                declared_total = int(raw[k])
                break
        items_in = list(raw.get("items") or raw.get("fasteners") or raw.get("primary_fasteners") or [])
        aux_in = list(raw.get("auxiliaries") or raw.get("consumables") or [])
    elif isinstance(raw, list):
        items_in = list(raw)

    findings: list[dict[str, Any]] = []
    primary_total = 0
    auxiliary_total = 0
    item_reports: list[dict[str, Any]] = []

    for extra_aux in aux_in:
        if isinstance(extra_aux, dict):
            auxiliary_total += int(extra_aux.get("qty", extra_aux.get("count", 1)))

    for idx, it in enumerate(items_in):
        if not isinstance(it, dict):
            continue
        fid = str(it.get("id") or it.get("name") or f"fastener_{idx + 1}")
        qty = int(it.get("qty", it.get("count", 1)))
        cat_u = str(it.get("category") or it.get("role") or "PRIMARY").strip().upper()
        is_aux = (
            cat_u in _AUX_CATEGORY_TOKENS
            or bool(it.get("is_consumable", False))
            or (it.get("primary") is False)
        )
        if is_aux:
            auxiliary_total += qty
            item_reports.append({"id": fid, "qty": qty, "role": "auxiliary"})
            continue

        primary_total += qty
        desc_blob = " ".join(
            str(it.get(k) or "") for k in ("id", "name", "type", "spec", "description", "notes")
        )
        if _CONSUMABLE_OR_WASHER_RE.search(desc_blob):
            findings.append(
                {
                    "code": "FASTENER_CONSUMABLE_IN_PRIMARY",
                    "severity": "warning",
                    "item": fid,
                    "qty": qty,
                    "message": (
                        f"Primary fastener ledger entry {fid!r} (qty={qty}) appears to be an auxiliary washer, "
                        "adhesive, or foam consumable; move it to auxiliaries/consumables."
                    ),
                }
            )

        mating_feat = str(it.get("mating_feature") or "").strip().upper()
        if (
            it.get("boss_modeled") is False
            or it.get("boss_verified") is False
            or it.get("mating_boss_exists") is False
            or mating_feat in _UNMODELED_BOSS_TOKENS
        ):
            findings.append(
                {
                    "code": "FASTENER_UNMODELED_BOSS",
                    "severity": "error",
                    "item": fid,
                    "qty": qty,
                    "mating_feature": it.get("mating_feature"),
                    "message": (
                        f"Fastener group {fid!r} (qty={qty}) references an unmodeled or unresolved mating boss "
                        "('ghost mounting ear'); model and B-Rep-verify the shell boss before release."
                    ),
                }
            )

        pitch_mm = _infer_metric_pitch_mm(it)
        eng_mm: float | None = None
        if it.get("engagement_mm") is not None:
            eng_mm = float(it["engagement_mm"])
        elif it.get("screw_length_mm") is not None and it.get("clamped_thickness_mm") is not None:
            eng_mm = float(it["screw_length_mm"]) - float(it["clamped_thickness_mm"])

        eng_turns: float | None = None
        if it.get("engagement_turns") is not None:
            eng_turns = float(it["engagement_turns"])
        elif eng_mm is not None and pitch_mm is not None and pitch_mm > 0:
            eng_turns = eng_mm / pitch_mm

        req_turns = float(it.get("min_engagement_turns", min_engagement_turns))
        if (eng_mm is not None and eng_mm <= 1e-6) or (
            eng_turns is not None and req_turns > 0 and eng_turns + 1e-6 < req_turns
        ):
            findings.append(
                {
                    "code": "FASTENER_INSUFFICIENT_ENGAGEMENT",
                    "severity": "error",
                    "item": fid,
                    "engagement_mm": round(eng_mm, 4) if eng_mm is not None else None,
                    "pitch_mm": round(pitch_mm, 4) if pitch_mm is not None else None,
                    "engagement_turns": round(eng_turns, 3) if eng_turns is not None else None,
                    "required_turns": round(req_turns, 3),
                    "message": (
                        f"Fastener {fid!r} effective thread engagement "
                        f"({eng_turns:.2f}T / {eng_mm if eng_mm is not None else 0.0:.2f} mm) "
                        f"is below required {req_turns:.2f}T."
                        if eng_turns is not None
                        else f"Fastener {fid!r} has non-positive thread engagement ({eng_mm:.2f} mm)."
                    ),
                }
            )

        locknut_u = str(it.get("locknut_type") or "").strip().upper()
        is_nyloc = bool(it.get("is_nyloc", False)) or locknut_u in {
            "NYLOC",
            "NYLON_INSERT",
            "ISO10511",
            "DIN985",
        }
        if is_nyloc:
            prot_mm: float | None = None
            if it.get("protrusion_past_nut_mm") is not None:
                prot_mm = float(it["protrusion_past_nut_mm"])
            elif eng_mm is not None and it.get("nut_height_mm") is not None:
                prot_mm = eng_mm - float(it["nut_height_mm"])
            req_prot = float(it.get("min_nyloc_protrusion_mm", min_nyloc_protrusion_mm))
            if prot_mm is not None and req_prot > 0 and prot_mm + 1e-6 < req_prot:
                findings.append(
                    {
                        "code": "FASTENER_NYLOC_UNDER_PROTRUSION",
                        "severity": "warning",
                        "item": fid,
                        "protrusion_past_nut_mm": round(prot_mm, 4),
                        "required_mm": round(req_prot, 4),
                        "message": (
                            f"Nyloc nut on {fid!r} has only {prot_mm:.2f} mm thread protrusion past nut face "
                            f"(required >= {req_prot:.2f} mm to engage nylon locking collar)."
                        ),
                    }
                )

        if it.get("tool_od_mm") is not None and it.get("max_tool_od_mm") is not None:
            tool_od = float(it["tool_od_mm"])
            max_od = float(it["max_tool_od_mm"])
            if tool_od > max_od + 1e-6:
                findings.append(
                    {
                        "code": "FASTENER_TOOL_ENVELOPE_COLLISION",
                        "severity": "error",
                        "item": fid,
                        "tool_od_mm": round(tool_od, 4),
                        "max_tool_od_mm": round(max_od, 4),
                        "message": (
                            f"Fastener {fid!r} tool outer diameter {tool_od:.2f} mm exceeds pocket/neighbor "
                            f"clearance envelope {max_od:.2f} mm."
                        ),
                    }
                )
        if it.get("tool_clearance_verified") is False:
            findings.append(
                {
                    "code": "FASTENER_TOOL_CLEARANCE_UNVERIFIED",
                    "severity": "warning",
                    "item": fid,
                    "message": f"Fastener {fid!r} tool entry envelope / sequence has not been B-Rep verified.",
                }
            )

        item_reports.append(
            {
                "id": fid,
                "qty": qty,
                "role": "primary",
                "pitch_mm": round(pitch_mm, 4) if pitch_mm is not None else None,
                "engagement_mm": round(eng_mm, 4) if eng_mm is not None else None,
                "engagement_turns": round(eng_turns, 3) if eng_turns is not None else None,
            }
        )

    if declared_total is not None and declared_total != primary_total:
        findings.insert(
            0,
            {
                "code": "FASTENER_TOTAL_DRIFT",
                "severity": "error",
                "declared_total": declared_total,
                "computed_primary_total": primary_total,
                "delta": primary_total - declared_total,
                "message": (
                    f"Declared fastener total ({declared_total}) drifts from computed primary rigid "
                    f"fastener count ({primary_total}; delta={primary_total - declared_total:+d})."
                ),
            },
        )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    warn_count = sum(1 for f in findings if f["severity"] == "warning")
    return {
        "ok": err_count == 0,
        "declared_total": declared_total,
        "computed_primary_total": primary_total,
        "computed_auxiliary_total": auxiliary_total,
        "item_count": len(item_reports),
        "error_count": err_count,
        "warning_count": warn_count,
        "items": item_reports,
        "findings": findings,
    }
