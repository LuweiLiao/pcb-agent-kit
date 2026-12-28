"""Offline PCB silkscreen designator ownership, double-mirror & collision auditor (``pcbtwin silk-audit``).

Catches six classes of silkscreen defects directly from EasyEDA Pro ``.epro2`` / ``.epcb2``
archives or canonical ``board.json`` files (zero GUI window required):

1. ``SILK_BOTTOM_DOUBLE_MIRROR`` (error): Bottom-layer silkscreen label/string (Layer 4 / ``BOT``)
   with ``mirror == True``. Because EasyEDA Pro Layer 4 already carries an implicit bottom-view
   horizontal mirror, setting ``mirror=true`` double-mirrors the text so it prints backwards on
   the fabricated board.
2. ``SILK_WRONG_SIDE`` (error): Visible designator label placed on the opposite silkscreen side
   from an SMD-only component (e.g. ``TOP`` component with ``BOT`` silkscreen designator).
3. ``SILK_PAD_OVERLAP`` (error): Visible silkscreen text bounding box overlaps or violates
   ``min_pad_clearance_mm`` (default ``0.10 mm``) against same-side exposed copper pads.
4. ``SILK_TEXT_OVERLAP`` (warning): Two visible silkscreen text bounding boxes on the same side
   overlap or violate ``min_text_clearance_mm`` (default ``0.05 mm``).
5. ``SILK_TOO_FAR`` (warning): Visible designator label is farther than ``max_owner_dist_mm``
   (default ``1.0 mm``) from its own component envelope.
6. ``SILK_AMBIGUOUS_OWNER`` (warning): Visible designator label is strictly closer (by more than
   ``ambiguity_tol_mm``, default ``0.05 mm``) to a neighboring fitted same-side component than to
   its own component, creating rework/probing misattribution risk on dense boards.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from shapely.geometry import Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from pcbtwin.checks._geom import board_layers, effective_pad_geoms
from pcbtwin.checks.body_3d import is_component_dnp


def _r4(val: float) -> float:
    return round(float(val), 4)


def _board_comps(board: dict[str, Any]) -> dict[str, dict[str, Any]]:
    comps = board.get("comps")
    if isinstance(comps, dict):
        return comps
    alt = board.get("components")
    if isinstance(alt, dict):
        return alt
    return {}


def silk_text_polygon(
    text: str,
    x: float,
    y: float,
    *,
    rot_deg: float = 0.0,
    font_size_mm: float = 0.8128,
    stroke_width_mm: float = 0.1524,
    origin: str = "CENTER_MIDDLE",
    char_aspect: float = 0.72,
) -> Polygon:
    """Build an oriented rectangular bounding polygon for a PCB silkscreen string."""
    clean = str(text or "").strip()
    n_chars = max(len(clean), 1)
    h = max(float(font_size_mm), 0.20) + max(float(stroke_width_mm), 0.0) * 0.35
    w = n_chars * max(float(font_size_mm), 0.20) * float(char_aspect) + max(float(stroke_width_mm), 0.0) * 0.35

    org = str(origin or "CENTER_MIDDLE").upper()
    if "LEFT" in org:
        x0, x1 = 0.0, w
    elif "RIGHT" in org:
        x0, x1 = -w, 0.0
    else:
        x0, x1 = -w * 0.5, w * 0.5

    if "BOTTOM" in org:
        y0, y1 = 0.0, h
    elif "TOP" in org:
        y0, y1 = -h, 0.0
    else:
        y0, y1 = -h * 0.5, h * 0.5

    rad = math.radians(float(rot_deg) % 360.0)
    ca, sa = math.cos(rad), math.sin(rad)
    corners = []
    for lx, ly in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
        gx = float(x) + lx * ca - ly * sa
        gy = float(y) + lx * sa + ly * ca
        corners.append((gx, gy))
    poly = Polygon(corners)
    if not poly.is_valid:
        poly = poly.buffer(0)
    return poly


def _normalize_side(val: Any, *, default: str = "TOP") -> str:
    s = str(val or "").strip().upper()
    if s in {"BOT", "BOTTOM", "B", "4", "GBO", "F_SILK_B"}:
        return "BOT"
    if s in {"TOP", "T", "3", "GTO", "F_SILK_T"}:
        return "TOP"
    return default


def _build_component_envelopes(
    board: dict[str, Any],
    pads: list[dict[str, Any]],
    *,
    skip_dnp: bool = True,
) -> tuple[dict[str, Polygon], dict[str, str], dict[str, bool]]:
    """Build per-component physical footprint envelopes on the board."""
    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in pads:
        pads_by_ref.setdefault(str(p["ref"]), []).append(p)

    envelopes: dict[str, Polygon] = {}
    comp_sides: dict[str, str] = {}
    comp_has_th: dict[str, bool] = {}

    for ref, comp in _board_comps(board).items():
        sref = str(ref)
        if sref.startswith("_") or bool(comp.get("mechanical")):
            continue
        if skip_dnp and is_component_dnp(comp):
            continue

        c_side = "BOT" if (str(comp.get("side", "TOP")).upper() in {"BOT", "BOTTOM"} or comp.get("mirror")) else "TOP"
        comp_sides[sref] = c_side

        cpads = pads_by_ref.get(sref, [])
        has_th = any(
            p.get("plated") is not False
            and (
                bool(p.get("th"))
                or ("TOP" in p.get("layers", []) and "BOT" in p.get("layers", []))
            )
            for p in cpads
        )
        comp_has_th[sref] = has_th

        geoms: list[Any] = [p["g"] for p in cpads if p.get("g") is not None and not p["g"].is_empty]
        pad_hull: Polygon | None = None
        if geoms:
            merged_pads = unary_union(geoms)
            pad_hull = merged_pads.convex_hull
            if pad_hull.geom_type != "Polygon" or pad_hull.area <= 1e-6:
                pad_hull = merged_pads.buffer(0.10)

        aout = comp.get("aoutline")
        body_poly: Polygon | None = None
        if isinstance(aout, list) and len(aout) >= 3:
            try:
                cand = Polygon([(float(pt[0]), float(pt[1])) for pt in aout])
                if not cand.is_valid:
                    cand = cand.buffer(0)
                if not cand.is_empty and cand.area > 1e-6:
                    if pad_hull is None or cand.area <= max(pad_hull.area * 4.0, pad_hull.area + 6.0):
                        body_poly = cand
            except (TypeError, ValueError):
                body_poly = None

        parts = [g for g in (pad_hull, body_poly) if g is not None and not g.is_empty]
        if parts:
            env = unary_union(parts).convex_hull
            if env.geom_type != "Polygon" or env.area <= 1e-6:
                env = unary_union(parts).buffer(0.10)
        else:
            cx = float(comp.get("x", 0.0))
            cy = float(comp.get("y", 0.0))
            env = Point(cx, cy).buffer(0.25)

        envelopes[sref] = env

    return envelopes, comp_sides, comp_has_th


def load_board_for_silk_audit(source: str | Path, *, pcb_index: int = 0) -> dict[str, Any]:
    """Load ``board.json`` or parse an EasyEDA ``.epro2`` / ``.epcb2`` / ``.eprj3`` source."""
    p = Path(source)
    suf = p.suffix.lower()
    if p.is_dir() or suf in {".epro2", ".epcb2", ".epcb"}:
        from pcbtwin.core.easyeda import build as load_easyeda_board

        return load_easyeda_board(p, pcb_index=pcb_index)
    return json.loads(p.read_text(encoding="utf-8"))


def audit_silkscreen(
    board_or_path: dict[str, Any] | str | Path,
    *,
    pcb_index: int = 0,
    max_owner_dist_mm: float = 1.0,
    min_pad_clearance_mm: float = 0.10,
    min_text_clearance_mm: float = 0.05,
    ambiguity_tol_mm: float = 0.05,
    skip_dnp: bool = True,
) -> dict[str, Any]:
    """Audit visible PCB silkscreen designator labels and free strings."""
    if isinstance(board_or_path, (str, Path)):
        board = load_board_for_silk_audit(board_or_path, pcb_index=pcb_index)
    else:
        board = board_or_path

    all_layers = board_layers(board)
    top_layer = all_layers[0] if all_layers else "TOP"
    bot_layer = all_layers[-1] if len(all_layers) >= 2 else "BOT"

    pads = effective_pad_geoms(board, None)
    envelopes, comp_sides, comp_has_th = _build_component_envelopes(board, pads, skip_dnp=skip_dnp)

    outer_pads: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
    for p in pads:
        if p.get("plated") is False:
            continue
        p_layers = set(p.get("layers") or [])
        if p.get("th") or top_layer in p_layers or "TOP" in p_layers:
            outer_pads["TOP"].append(p)
        if p.get("th") or bot_layer in p_layers or "BOT" in p_layers:
            outer_pads["BOT"].append(p)

    pad_trees: dict[str, tuple[STRtree | None, list[dict[str, Any]]]] = {}
    for side_k in ("TOP", "BOT"):
        plist = outer_pads[side_k]
        pad_trees[side_k] = (STRtree([p["g"] for p in plist]) if plist else None, plist)

    # Scope SILK_AMBIGUOUS_OWNER envelopes to components mounted on side S (or whose own
    # visible designator label sits on side S), preventing opposite-side TH bodies from
    # stealing ownership of SMD labels while keeping TH pad overlap checks on both sides.
    envs_by_side: dict[str, list[tuple[str, Polygon]]] = {"TOP": [], "BOT": []}
    comps_map = _board_comps(board)
    for ref, env in envelopes.items():
        c_side = comp_sides.get(ref, "TOP")
        envs_by_side[c_side].append((ref, env))
        if comp_has_th.get(ref, False):
            lbl = (comps_map.get(ref) or {}).get("designator_label")
            if isinstance(lbl, dict) and bool(lbl.get("visible", True)):
                l_s = _normalize_side(lbl.get("side") or lbl.get("layer_id"), default=c_side)
                if l_s != c_side:
                    envs_by_side[l_s].append((ref, env))

    findings: list[dict[str, Any]] = []
    visible_items: list[dict[str, Any]] = []
    total_designators = 0
    visible_designators = 0
    hidden_designators = 0

    for ref, comp in sorted(_board_comps(board).items()):
        sref = str(ref)
        if sref.startswith("_") or bool(comp.get("mechanical")):
            continue
        if skip_dnp and is_component_dnp(comp):
            continue

        lbl = comp.get("designator_label")
        if not isinstance(lbl, dict):
            continue
        total_designators += 1
        vis = bool(lbl.get("visible", True))
        if not vis:
            hidden_designators += 1
            continue
        visible_designators += 1

        c_side = comp_sides.get(sref, "TOP")
        l_side = _normalize_side(lbl.get("side") or lbl.get("layer_id"), default=c_side)
        text = str(lbl.get("text") or sref).strip() or sref
        x = float(lbl.get("x", comp.get("x", 0.0)))
        y = float(lbl.get("y", comp.get("y", 0.0)))
        rot = float(lbl.get("rot", 0.0))
        fsize = float(lbl.get("font_size_mm", 0.8128))
        stroke = float(lbl.get("stroke_width_mm", 0.1524))
        origin = str(lbl.get("origin") or "CENTER_MIDDLE")
        mirrored = bool(lbl.get("mirror", False))

        poly = silk_text_polygon(
            text,
            x,
            y,
            rot_deg=rot,
            font_size_mm=fsize,
            stroke_width_mm=stroke,
            origin=origin,
        )

        if l_side == "BOT" and mirrored:
            findings.append(
                {
                    "rule": "SILK_BOTTOM_DOUBLE_MIRROR",
                    "severity": "error",
                    "kind": "designator",
                    "ref": sref,
                    "text": text,
                    "side": l_side,
                    "x": _r4(x),
                    "y": _r4(y),
                    "detail": (
                        f"Bottom silkscreen designator {sref!r} has mirror=True (double-mirrored on "
                        "Layer 4, will print reversed on fabricated board)."
                    ),
                }
            )

        if l_side != c_side and not comp_has_th.get(sref, False):
            findings.append(
                {
                    "rule": "SILK_WRONG_SIDE",
                    "severity": "error",
                    "kind": "designator",
                    "ref": sref,
                    "text": text,
                    "side": l_side,
                    "component_side": c_side,
                    "x": _r4(x),
                    "y": _r4(y),
                    "detail": f"Designator {sref!r} is on {l_side} silkscreen while SMD component is on {c_side}.",
                }
            )

        own_env = envelopes.get(sref)
        if own_env is not None:
            own_dist = float(poly.distance(own_env))
            if own_dist > float(max_owner_dist_mm) + 1e-6:
                findings.append(
                    {
                        "rule": "SILK_TOO_FAR",
                        "severity": "warning",
                        "kind": "designator",
                        "ref": sref,
                        "text": text,
                        "side": l_side,
                        "x": _r4(x),
                        "y": _r4(y),
                        "owner_dist_mm": _r4(own_dist),
                        "max_owner_dist_mm": _r4(max_owner_dist_mm),
                        "detail": (
                            f"Designator {sref!r} is {own_dist:.3f} mm from its component "
                            f"(limit {max_owner_dist_mm:.3f} mm)."
                        ),
                    }
                )

            best_other_ref = ""
            best_other_dist = float("inf")
            for oref, oenv in envs_by_side.get(l_side, []):
                if oref == sref:
                    continue
                d_other = float(poly.distance(oenv))
                if d_other < best_other_dist:
                    best_other_dist = d_other
                    best_other_ref = oref
            if best_other_ref and (best_other_dist + float(ambiguity_tol_mm) < own_dist):
                findings.append(
                    {
                        "rule": "SILK_AMBIGUOUS_OWNER",
                        "severity": "warning",
                        "kind": "designator",
                        "ref": sref,
                        "nearest_ref": best_other_ref,
                        "text": text,
                        "side": l_side,
                        "x": _r4(x),
                        "y": _r4(y),
                        "owner_dist_mm": _r4(own_dist),
                        "nearest_dist_mm": _r4(best_other_dist),
                        "detail": (
                            f"Designator {sref!r} is closer to neighbor {best_other_ref!r} "
                            f"({best_other_dist:.3f} mm) than to itself ({own_dist:.3f} mm)."
                        ),
                    }
                )

        visible_items.append(
            {
                "kind": "designator",
                "id": f"des:{sref}",
                "ref": sref,
                "text": text,
                "side": l_side,
                "x": x,
                "y": y,
                "poly": poly,
            }
        )

    free_strings = board.get("silk_texts") or []
    visible_free_count = 0
    for idx, st in enumerate(free_strings):
        if not isinstance(st, dict):
            continue
        if not bool(st.get("visible", True)):
            continue
        text = str(st.get("text") or "").strip()
        if not text:
            continue
        visible_free_count += 1
        l_side = _normalize_side(st.get("side") or st.get("layer_id"), default="TOP")
        x = float(st.get("x", 0.0))
        y = float(st.get("y", 0.0))
        rot = float(st.get("rot", 0.0))
        fsize = float(st.get("font_size_mm", 1.0))
        stroke = float(st.get("stroke_width_mm", 0.1524))
        origin = str(st.get("origin") or "CENTER_MIDDLE")
        mirrored = bool(st.get("mirror", False))
        sid = str(st.get("id") or f"str_{idx + 1}")

        poly = silk_text_polygon(
            text,
            x,
            y,
            rot_deg=rot,
            font_size_mm=fsize,
            stroke_width_mm=stroke,
            origin=origin,
        )

        if l_side == "BOT" and mirrored:
            findings.append(
                {
                    "rule": "SILK_BOTTOM_DOUBLE_MIRROR",
                    "severity": "error",
                    "kind": "string",
                    "id": sid,
                    "text": text,
                    "side": l_side,
                    "x": _r4(x),
                    "y": _r4(y),
                    "detail": (
                        f"Bottom silkscreen string {text!r} ({sid}) has mirror=True (double-mirrored on "
                        "Layer 4, will print reversed on fabricated board)."
                    ),
                }
            )

        visible_items.append(
            {
                "kind": "string",
                "id": f"str:{sid}",
                "ref": "",
                "text": text,
                "side": l_side,
                "x": x,
                "y": y,
                "poly": poly,
            }
        )

    pad_tol = max(float(min_pad_clearance_mm), 0.0)
    for item in visible_items:
        side_k = item["side"]
        tree, plist = pad_trees[side_k]
        if tree is None:
            continue
        qgeom = item["poly"].buffer(pad_tol) if pad_tol > 0 else item["poly"]
        worst_pad: dict[str, Any] | None = None
        worst_gap = float("inf")
        for pidx in tree.query(qgeom):
            pad = plist[int(pidx)]
            gap = float(item["poly"].distance(pad["g"]))
            if gap < pad_tol - 1e-6 or (pad_tol == 0.0 and item["poly"].intersects(pad["g"])):
                if gap < worst_gap:
                    worst_gap = gap
                    worst_pad = pad
        if worst_pad is not None:
            findings.append(
                {
                    "rule": "SILK_PAD_OVERLAP",
                    "severity": "error",
                    "kind": item["kind"],
                    "ref": item["ref"] or item["id"],
                    "text": item["text"],
                    "side": side_k,
                    "pad_id": worst_pad["id"],
                    "gap_mm": _r4(worst_gap),
                    "min_pad_clearance_mm": _r4(min_pad_clearance_mm),
                    "x": _r4(item["x"]),
                    "y": _r4(item["y"]),
                    "detail": (
                        f"Silkscreen {item['text']!r} ({side_k}) is {worst_gap:.3f} mm from pad "
                        f"{worst_pad['id']} (required >= {min_pad_clearance_mm:.3f} mm)."
                    ),
                }
            )

    txt_tol = max(float(min_text_clearance_mm), 0.0)
    for side_k in ("TOP", "BOT"):
        s_items = [it for it in visible_items if it["side"] == side_k]
        if len(s_items) < 2:
            continue
        stree = STRtree([it["poly"] for it in s_items])
        for i, it_a in enumerate(s_items):
            qgeom = it_a["poly"].buffer(txt_tol) if txt_tol > 0 else it_a["poly"]
            for j_raw in stree.query(qgeom):
                j = int(j_raw)
                if j <= i:
                    continue
                it_b = s_items[j]
                gap = float(it_a["poly"].distance(it_b["poly"]))
                if gap < txt_tol - 1e-6 or (txt_tol == 0.0 and it_a["poly"].intersects(it_b["poly"])):
                    findings.append(
                        {
                            "rule": "SILK_TEXT_OVERLAP",
                            "severity": "warning",
                            "side": side_k,
                            "item_a": it_a["ref"] or it_a["id"],
                            "text_a": it_a["text"],
                            "item_b": it_b["ref"] or it_b["id"],
                            "text_b": it_b["text"],
                            "gap_mm": _r4(gap),
                            "x": _r4((it_a["x"] + it_b["x"]) * 0.5),
                            "y": _r4((it_a["y"] + it_b["y"]) * 0.5),
                            "detail": (
                                f"Silkscreen {it_a['text']!r} and {it_b['text']!r} ({side_k}) "
                                f"collide/approach at {gap:.3f} mm."
                            ),
                        }
                    )

    silk_checked = (visible_designators > 0) or (visible_free_count > 0)
    if not silk_checked:
        findings.append(
            {
                "rule": "NO_SILKSCREEN_DATA",
                "severity": "info",
                "detail": (
                    "No visible component designators or free silkscreen strings present "
                    "(silkscreen check is N/A)."
                ),
            }
        )

    by_rule: dict[str, int] = {}
    errors = 0
    warnings = 0
    infos = 0
    for f in findings:
        r = str(f["rule"])
        by_rule[r] = by_rule.get(r, 0) + 1
        sev = f.get("severity")
        if sev == "error":
            errors += 1
        elif sev == "info":
            infos += 1
        else:
            warnings += 1

    return {
        "ok": errors == 0,
        "silk_checked": silk_checked,
        "error_count": errors,
        "warning_count": warnings,
        "info_count": infos,
        "finding_count": len(findings),
        "designators_total": total_designators,
        "designators_visible": visible_designators,
        "designators_hidden": hidden_designators,
        "free_strings_visible": visible_free_count,
        "by_rule": dict(sorted(by_rule.items())),
        "findings": findings,
    }
