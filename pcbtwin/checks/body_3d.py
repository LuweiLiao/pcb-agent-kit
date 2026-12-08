"""True 3D component body polygon loading, board-space transformation, and collision audit.

Silkscreen outlines frequently under-report overhanging 3D bodies (power modules,
electrolytic capacitors, shrouded connectors, heat sinks). This module projects
footprint 3D body polygons into board coordinates using exact Altium Designer
``mirror`` + ``vrot`` semantics and checks same-side body clearances with optional
Z-height interval overlap filtering.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shapely.geometry import Polygon
from shapely.strtree import STRtree

from pcbtwin.checks._geom import resolve_comp_pose, transform_local_points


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
        # Tuple format: (x1, y1, x2, y2, height_mm) or (x1, y1, x2, y2)
        if len(raw) in (4, 5) and all(isinstance(v, (int, float)) for v in raw):
            x1, y1, x2, y2 = (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
            if abs(x2 - x1) < 1e-6 or abs(y2 - y1) < 1e-6:
                return None
            pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
            z_max_f = float(raw[4]) if len(raw) == 5 else None
            z_min_f = 0.0 if z_max_f is not None else None
            return {"pts": pts, "z_min": z_min_f, "z_max": z_max_f}
        # Raw polygon vertex sequence: [(x, y), ...]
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

    # Single-footprint payload (e.g. lib_get_footprint_primitives output)
    for key in ("body_models", "bodies", "polygons"):
        if isinstance(data.get(key), list):
            pkg = str(data.get("name") or data.get("footprint") or data.get("pkg") or default_name)
            parsed = [b for item in data[key] if (b := _normalize_body_entry(item)) is not None]
            if parsed:
                out[pkg] = parsed
            return out

    # Multi-footprint mapping file: {pkg_name: [body_entry, ...]}
    for pkg, entries in data.items():
        if isinstance(entries, list):
            parsed = [b for item in entries if (b := _normalize_body_entry(item)) is not None]
            if parsed:
                out[str(pkg)] = parsed
    return out


def load_body_polygons(bodies_dir: str | Path) -> dict[str, list[dict[str, Any]]]:
    """Load footprint 3D body polygons from JSON file(s) in ``bodies_dir``.

    Accepts either a directory containing ``*.json`` files or a single JSON file.
    Supports both Altium ``lib_get_footprint_primitives`` (``body_models``) files
    and generic ``{pkg: [{pts, z_min, z_max}]}`` definitions.
    """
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
    """Transform footprint-local 3D body vertices into board-space ``(x, y)`` mm.

    Applies the exact Altium Designer ``mirror`` + ``vrot`` rigid transform used
    by ``pcbtwin.core.build_board``:
    ``abs = pos + R(vrot) @ (sx * lx, ly)``, where ``sx = -1`` on bottom side
    and ``vrot = (-rot) % 360`` on bottom side (``rot % 360`` on top side).
    """
    return transform_local_points(comp, body_local_pts, placement=placement)


def _z_intervals_overlap(
    z1_min: float | None,
    z1_max: float | None,
    z2_min: float | None,
    z2_max: float | None,
    clearance_mm: float,
) -> bool:
    """Return True if two bodies overlap (or violate clearance) in Z height.

    If either body omits Z bounds, conservatively returns True (2D same-side check).
    """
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
    exclude_refs: set[str] | None = None,
) -> dict[str, Any]:
    """Check same-side 3D component body clearances and overlaps across a board.

    Parameters
    ----------
    board:
        Board dictionary (``board.json`` schema).
    body_db:
        Mapping ``{package_name: [body_entry, ...]}`` (as returned by
        ``load_body_polygons``; also accepts refdes keys as fallback).
    placements:
        Optional component placement overrides ``{ref: {x, y, rot, mirror|flip|side}}``.
    clearance_mm:
        Minimum required body-to-body spacing (mm). Defaults to ``0.254`` mm (10 mil).
    exclude_refs:
        Optional set of reference designators to skip (e.g. mechanical shields/fiducials).

    Returns
    -------
    dict
        ``{"ok": bool, "checked_comps": int, "collisions": [...]}``.
    """
    pl = placements or {}
    excluded = set(exclude_refs or set())

    items: list[dict[str, Any]] = []
    checked_refs: set[str] = set()

    for ref, comp in board.get("comps", {}).items():
        if ref in excluded:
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
    if len(items) >= 2:
        tree = STRtree([it["g"] for it in items])
        for i, a in enumerate(items):
            for j_idx in tree.query(a["g"].buffer(clearance_mm + 0.01)):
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
    return {
        "ok": len(collisions) == 0,
        "checked_comps": len(checked_refs),
        "checked_bodies": len(items),
        "clearance_mm": float(clearance_mm),
        "collisions": collisions,
    }
