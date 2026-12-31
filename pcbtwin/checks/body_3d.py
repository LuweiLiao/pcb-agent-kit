"""True 3D component body polygon loading, board-space transformation, and clearance audit.

Silkscreen outlines and 2D pad bounding boxes frequently under-report overhanging 3D
bodies (power modules, dual MOSFETs, electrolytic capacitors, shrouded connectors, QFN
corners overhanging adjacent 0201/0402 pads). This module projects footprint 3D body
polygons into board coordinates using exact Altium Designer ``mirror`` + ``vrot``
semantics and checks:

1. Same-side 3D body-to-body clearances & overlaps (with optional Z-height interval
   filtering and datasheet maximum-tolerance envelope expansion ``tolerance_expand_mm``).
2. Same-side 3D body-to-neighbor-exposed-pad clearances (``pad_clearance_mm``), catching
   IC plastic housings overhanging within microns of an adjacent passive's solder pad.
3. Automatic ``DNP`` / ``Not Fitted`` component exclusion from fitted SMT statistics.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from shapely.geometry import Polygon
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    effective_pad_geoms,
    resolve_comp_pose,
    transform_local_points,
)

_DNP_TOKENS = frozenset(
    {
        "DNP",
        "DNS",
        "DNI",
        "NF",
        "NM",
        "NOFIT",
        "NOT FITTED",
        "DO NOT POPULATE",
        "DO NOT FIT",
    }
)


_DNP_REF_SUFFIX_RE = re.compile(r"[_-](?:DNP|DNI|DNS|NOFIT)(?:[_-]?\d+)?$", re.IGNORECASE)


def is_component_dnp(comp: dict[str, Any], ref: str | None = None) -> bool:
    """Return True if a component record is marked unpopulated / Do Not Populate."""
    if bool(comp.get("dnp", False)):
        return True
    if "fitted" in comp and comp["fitted"] is False:
        return True
    if "populate" in comp and comp["populate"] is False:
        return True
    for field in ("val", "comment", "part_code", "lcsc", "supplier_part", "mpn"):
        raw = comp.get(field)
        if raw is not None and str(raw).strip().upper() in _DNP_TOKENS:
            return True
    params = comp.get("params")
    if isinstance(params, dict):
        if bool(params.get("dnp", False)) or str(params.get("DNP", "")).strip().upper() in {"YES", "TRUE", "1", "DNP"}:
            return True
        if str(params.get("Fitted", "Yes")).strip().upper() in {"NO", "FALSE", "0", "NOT FITTED"}:
            return True
    ref_candidates = (
        ref,
        comp.get("ref"),
        comp.get("designator"),
        params.get("Designator") if isinstance(params, dict) else None,
    )
    for cand in ref_candidates:
        if cand is not None and _DNP_REF_SUFFIX_RE.search(str(cand).strip()):
            return True
    return False


def _normalize_body_entry(raw: Any) -> dict[str, Any] | None:
    """Normalize a single 3D body specification into ``{pts, z_min, z_max}``."""
    if isinstance(raw, dict):
        pts_raw = raw.get("pts") or raw.get("polygon") or raw.get("outline")
        if pts_raw and len(pts_raw) >= 3:
            pts = [(float(p[0]), float(p[1])) for p in pts_raw]
        elif all(k in raw for k in ("x1", "y1", "x2", "y2")):
            x1, y1 = float(raw["x1"]), float(raw["y1"])
            x2, y2 = float(raw["x2"]), float(raw["y2"])
            if abs(x2 - x1) < 1e-6 or abs(y2 - y1) < 1e-6:
                return None
            pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        else:
            return None

        z_min = raw.get("z_min", raw.get("standoff_height_mm"))
        z_max = raw.get("z_max", raw.get("overall_height_mm", raw.get("height_mm")))
        z_min_f = float(z_min) if z_min is not None else (0.0 if z_max is not None else None)
        z_max_f = float(z_max) if z_max is not None else None
        out: dict[str, Any] = {"pts": pts, "z_min": z_min_f, "z_max": z_max_f}
        if "name" in raw:
            out["name"] = str(raw["name"])
        return out

    if isinstance(raw, (list, tuple)):
        if len(raw) in (4, 5) and all(isinstance(v, (int, float)) for v in raw):
            x1, y1, x2, y2 = (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
            if abs(x2 - x1) < 1e-6 or abs(y2 - y1) < 1e-6:
                return None
            pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            z_max_f = float(raw[4]) if len(raw) == 5 else None
            z_min_f = 0.0 if z_max_f is not None else None
            return {"pts": pts, "z_min": z_min_f, "z_max": z_max_f}
        if len(raw) >= 3 and all(
            isinstance(p, (list, tuple)) and len(p) >= 2 for p in raw
        ):
            pts = [(float(p[0]), float(p[1])) for p in raw]
            return {"pts": pts, "z_min": None, "z_max": None}

    return None


def _parse_body_json(data: Any, default_name: str) -> dict[str, list[dict[str, Any]]]:
    """Parse one JSON payload into ``{footprint_name: [normalized_body, ...]}``."""
    out: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(data, dict):
        return out

    if isinstance(data.get("result"), dict):
        data = data["result"]

    for key in ("body_models", "bodies", "polygons"):
        if isinstance(data.get(key), list):
            pkg = str(data.get("name") or data.get("footprint") or data.get("pkg") or default_name)
            parsed = [b for item in data[key] if (b := _normalize_body_entry(item)) is not None]
            if parsed:
                out[pkg] = parsed
            return out

    for pkg, entries in data.items():
        if isinstance(entries, list):
            parsed = [b for item in entries if (b := _normalize_body_entry(item)) is not None]
            if parsed:
                out[str(pkg)] = parsed
    return out


def load_body_polygons(bodies_dir: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load footprint 3D body polygons from JSON file(s) in ``bodies_dir``."""
    path = Path(bodies_dir)
    out: dict[str, list[dict[str, Any]]] = {}
    if not path.exists():
        return out

    files = [path] if path.is_file() else sorted(path.glob("*.json"))
    for fp in files:
        data = json.loads(fp.read_text(encoding="utf-8"))
        parsed = _parse_body_json(data, default_name=fp.stem)
        for pkg, bodies in parsed.items():
            out.setdefault(pkg, []).extend(bodies)
    return out


def transform_body_to_board(
    comp: dict[str, Any],
    body_local_pts: list[tuple[float, float]],
    *,
    placement: dict[str, Any] | None = None,
) -> list[tuple[float, float]]:
    """Transform footprint-local 3D body vertices into board-space ``(x, y)`` mm."""
    return transform_local_points(comp, body_local_pts, placement=placement)


def _z_intervals_overlap(
    z1_min: float | None,
    z1_max: float | None,
    z2_min: float | None,
    z2_max: float | None,
    clearance_mm: float,
) -> bool:
    """Return True if two bodies overlap (or violate clearance) in Z height."""
    if z1_max is None or z2_max is None:
        return True
    lo1 = 0.0 if z1_min is None else float(z1_min)
    lo2 = 0.0 if z2_min is None else float(z2_min)
    hi1 = float(z1_max)
    hi2 = float(z2_max)
    z_gap = max(lo1 - hi2, lo2 - hi1)
    return z_gap < clearance_mm - 1e-6


def check_body_collisions(
    board: dict[str, Any],
    body_db: dict[str, list[Any]],
    *,
    placements: dict[str, Any] | None = None,
    clearance_mm: float = 0.254,
    pad_clearance_mm: float = 0.0,
    tolerance_expand_mm: float = 0.0,
    skip_dnp: bool = True,
    exclude_refs: set[str] | None = None,
) -> dict[str, Any]:
    """Check same-side 3D component body clearances, tolerance envelopes, and neighbor-pad overhang.

    Parameters
    ----------
    board:
        Board dictionary (``board.json`` schema).
    body_db:
        Mapping ``{package_name: [body_entry, ...]}`` (or refdes fallback).
    placements:
        Optional component placement overrides ``{ref: {x, y, rot, mirror|flip|side}}``.
    clearance_mm:
        Minimum required body-to-body spacing (mm). Defaults to ``0.254`` mm.
    pad_clearance_mm:
        Minimum required spacing (mm) from a 3D component body sitting near the PCB
        surface (``z_min <= 0.25 mm``) to any **neighbor** component's outer-layer
        exposed copper pad on the same board side. Set ``> 0`` (e.g. ``0.15``) to enable.
    tolerance_expand_mm:
        Optional per-body outward expansion (mm) representing half of datasheet maximum
        package dimensional tolerance (mitre join so rectangular packages stay rectangular).
    skip_dnp:
        When True (default), components marked ``DNP`` / ``fitted=False`` are excluded
        from fitted SMT clearance statistics and reported in ``skipped_dnp_refs``.
    exclude_refs:
        Optional set of reference designators to skip explicitly.
    """
    pl = placements or {}
    excluded = set(exclude_refs or set())
    skipped_dnp_refs: list[str] = []

    items: list[dict[str, Any]] = []
    checked_refs: set[str] = set()
    tol_exp = max(0.0, float(tolerance_expand_mm))

    for ref, comp in board.get("comps", {}).items():
        if ref in excluded:
            continue
        if skip_dnp and is_component_dnp(comp, ref=ref):
            skipped_dnp_refs.append(ref)
            continue
        pkg = str(comp.get("pkg", ""))
        raw_bodies = body_db.get(pkg)
        if not raw_bodies:
            raw_bodies = body_db.get(ref)
        if not raw_bodies:
            continue

        ov = pl.get(ref)
        _cx, _cy, _rot, mir, _vrot = resolve_comp_pose(comp, ov)
        side = "BOT" if mir else "TOP"

        added_any = False
        for raw in raw_bodies:
            entry = _normalize_body_entry(raw)
            if entry is None:
                continue
            world_pts = transform_body_to_board(comp, entry["pts"], placement=ov)
            poly = Polygon(world_pts).buffer(0)
            if poly.is_empty or poly.area <= 1e-8:
                continue
            if tol_exp > 1e-7:
                poly = poly.buffer(tol_exp, join_style=2)
            items.append(
                {
                    "ref": ref,
                    "pkg": pkg,
                    "side": side,
                    "g": poly,
                    "z_min": entry["z_min"],
                    "z_max": entry["z_max"],
                }
            )
            added_any = True
        if added_any:
            checked_refs.add(ref)

    collisions: list[dict[str, Any]] = []
    min_body_gap: float | None = None
    if len(items) >= 2:
        tree = STRtree([it["g"] for it in items])
        for i, a in enumerate(items):
            for j_idx in tree.query(a["g"].buffer(max(clearance_mm, 0.5) + 0.05)):
                j = int(j_idx)
                if j <= i:
                    continue
                b = items[j]
                if a["ref"] == b["ref"] or a["side"] != b["side"]:
                    continue
                if not _z_intervals_overlap(
                    a["z_min"], a["z_max"], b["z_min"], b["z_max"], clearance_mm
                ):
                    continue
                dist = float(a["g"].distance(b["g"]))
                overlap = float(a["g"].intersection(b["g"]).area)
                eff_gap = -overlap if overlap > 1e-6 else dist
                if min_body_gap is None or eff_gap < min_body_gap:
                    min_body_gap = eff_gap
                if overlap > 1e-6 or dist < clearance_mm - 1e-6:
                    collisions.append(
                        {
                            "ref_a": a["ref"],
                            "ref_b": b["ref"],
                            "pkg_a": a["pkg"],
                            "pkg_b": b["pkg"],
                            "side": a["side"],
                            "overlap_mm2": round(overlap, 4),
                            "distance_mm": round(dist, 4),
                            "clearance_mm": float(clearance_mm),
                            "z_a": [a["z_min"], a["z_max"]],
                            "z_b": [b["z_min"], b["z_max"]],
                        }
                    )

    collisions.sort(
        key=lambda c: (-c["overlap_mm2"], c["distance_mm"], c["ref_a"], c["ref_b"])
    )

    body_pad_violations: list[dict[str, Any]] = []
    pad_clr = float(pad_clearance_mm)
    if pad_clr > 1e-6 and items:
        dnp_set = set(skipped_dnp_refs)
        all_pads = effective_pad_geoms(board, placements=pl)
        outer_pads = [
            p
            for p in all_pads
            if p["ref"] not in excluded
            and (not skip_dnp or p["ref"] not in dnp_set)
            and ("TOP" in p["layers"] or "BOT" in p["layers"])
        ]
        if outer_pads:
            pad_tree = STRtree([p["g"] for p in outer_pads])
            for body_it in items:
                # Elevated bodies well above solder fillet height (>0.25 mm standoff) do not crowd surface pads
                if body_it["z_min"] is not None and float(body_it["z_min"]) > 0.25:
                    continue
                side_layer = body_it["side"]
                for p_idx in pad_tree.query(body_it["g"].buffer(pad_clr + 0.02)):
                    pad = outer_pads[int(p_idx)]
                    if pad["ref"] == body_it["ref"]:
                        continue
                    if side_layer not in pad["layers"]:
                        continue
                    dist = float(body_it["g"].distance(pad["g"]))
                    overlap = float(body_it["g"].intersection(pad["g"]).area)
                    if overlap > 1e-6 or dist < pad_clr - 1e-6:
                        body_pad_violations.append(
                            {
                                "body_ref": body_it["ref"],
                                "body_pkg": body_it["pkg"],
                                "pad_id": pad["id"],
                                "pad_ref": pad["ref"],
                                "pad_pin": pad["pin"],
                                "pad_net": pad["net"],
                                "side": side_layer,
                                "overlap_mm2": round(overlap, 4),
                                "distance_mm": round(dist, 4),
                                "pad_clearance_mm": pad_clr,
                            }
                        )

    body_pad_violations.sort(
        key=lambda v: (-v["overlap_mm2"], v["distance_mm"], v["body_ref"], v["pad_id"])
    )

    return {
        "ok": len(collisions) == 0 and len(body_pad_violations) == 0,
        "checked_comps": len(checked_refs),
        "checked_bodies": len(items),
        "clearance_mm": float(clearance_mm),
        "pad_clearance_mm": pad_clr,
        "tolerance_expand_mm": tol_exp,
        "min_body_gap_mm": round(min_body_gap, 4) if min_body_gap is not None else None,
        "skipped_dnp_refs": sorted(skipped_dnp_refs),
        "collisions": collisions,
        "body_pad_violations": body_pad_violations,
    }
