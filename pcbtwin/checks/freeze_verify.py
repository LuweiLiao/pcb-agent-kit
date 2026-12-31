"""Read-only Phase 1 to Phase 2 placement-freeze invariance verifier.

Verifies that a routed ``board.json`` strictly preserves component poses,
transformed courtyard outlines (``aoutline``), pad geometries/nets/layers,
board ``outline``, ``stackup``, ``npth_holes``, ``cutouts``, and ``keepouts``
from its frozen Phase 1 placed ``board.json`` (with optional explicit
``locked_refs`` validation).
"""
from __future__ import annotations

import math
from typing import Any


def _board_comps(board: dict[str, Any]) -> dict[str, dict[str, Any]]:
    comps = board.get("comps")
    if isinstance(comps, dict):
        return comps
    alt = board.get("components")
    if isinstance(alt, dict):
        return alt
    return {}


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((float(a) - float(b)) % 360.0)
    return min(d, 360.0 - d)


def _num_close(a: Any, b: Any, tol: float) -> tuple[bool, float]:
    if a is None and b is None:
        return True, 0.0
    if a is None or b is None:
        return False, float("inf")
    try:
        fa = float(a)
        fb = float(b)
    except (TypeError, ValueError):
        return (a == b), (0.0 if a == b else float("inf"))
    if not (math.isfinite(fa) and math.isfinite(fb)):
        return False, float("inf")
    diff = abs(fa - fb)
    return diff <= tol, diff


def _deep_equal_tol(a: Any, b: Any, tol: float) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        ok, _ = _num_close(a, b, tol)
        return ok
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_deep_equal_tol(x, y, tol) for x, y in zip(a, b))
    if isinstance(a, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_deep_equal_tol(a[k], b[k], tol) for k in a)
    return a == b


def _compare_poly_ring(
    ring_a: Any,
    ring_b: Any,
    tol: float,
) -> tuple[bool, float, str]:
    ra = ring_a if isinstance(ring_a, list) else []
    rb = ring_b if isinstance(ring_b, list) else []
    if len(ra) != len(rb):
        return False, float("inf"), f"vertex count {len(ra)} != {len(rb)}"
    max_d = 0.0
    for idx, (pa, pb) in enumerate(zip(ra, rb)):
        if not (isinstance(pa, (list, tuple)) and isinstance(pb, (list, tuple)) and len(pa) >= 2 and len(pb) >= 2):
            if pa != pb:
                return False, float("inf"), f"vertex[{idx}] format mismatch"
            continue
        dx_ok, dx = _num_close(pa[0], pb[0], tol)
        dy_ok, dy = _num_close(pa[1], pb[1], tol)
        d = math.hypot(dx, dy) if math.isfinite(dx) and math.isfinite(dy) else float("inf")
        if math.isfinite(d):
            max_d = max(max_d, d)
        if not (dx_ok and dy_ok):
            return False, d, f"vertex[{idx}] drift ({dx:.6g}, {dy:.6g})"
    return True, max_d, ""


_PAD_NUM_FIELDS = ("ax", "ay", "w", "h", "hole", "slot_length", "slot_width", "mask_exp")
_PAD_ANG_FIELDS = ("arot", "slot_rot")
_PAD_EXACT_FIELDS = ("pin", "net", "th", "plated", "shape", "hole_shape")


def _pad_layers_norm(pad: dict[str, Any]) -> tuple[str, ...]:
    raw = pad.get("layers")
    if isinstance(raw, (list, tuple, set)):
        return tuple(sorted(str(x) for x in raw))
    return ()


def _compare_pad(pa: dict[str, Any], pb: dict[str, Any], tol: float) -> tuple[list[str], float]:
    diffs: list[str] = []
    max_xy = 0.0
    for key in _PAD_EXACT_FIELDS:
        va = pa.get(key)
        vb = pb.get(key)
        if va is None and vb is None:
            continue
        if key in ("pin", "net", "shape", "hole_shape"):
            if str(va or "") != str(vb or ""):
                diffs.append(f"{key}: {va!r} != {vb!r}")
        elif key == "plated":
            ba = True if va is None else bool(va)
            bb = True if vb is None else bool(vb)
            if ba != bb:
                diffs.append(f"{key}: {ba!r} != {bb!r}")
        else:
            if bool(va) != bool(vb):
                diffs.append(f"{key}: {va!r} != {vb!r}")
    la, lb = _pad_layers_norm(pa), _pad_layers_norm(pb)
    if la != lb:
        diffs.append(f"layers: {list(la)} != {list(lb)}")
    for key in _PAD_NUM_FIELDS:
        va = pa.get(key)
        vb = pb.get(key)
        if va is None and vb is None:
            continue
        if key in ("hole", "slot_length", "slot_width"):
            va = 0.0 if va is None else va
            vb = 0.0 if vb is None else vb
        ok, d = _num_close(va, vb, tol)
        if key in ("ax", "ay") and math.isfinite(d):
            max_xy = max(max_xy, d)
        if not ok:
            diffs.append(f"{key}: {va!r} != {vb!r}")
    for key in _PAD_ANG_FIELDS:
        va = pa.get(key)
        vb = pb.get(key)
        if va is None and vb is None:
            continue
        va_f = 0.0 if va is None else float(va)
        vb_f = 0.0 if vb is None else float(vb)
        if _angle_diff_deg(va_f, vb_f) > tol:
            diffs.append(f"{key}: {va_f} != {vb_f}")
    if pa.get("poly") is not None or pb.get("poly") is not None:
        p_ok, p_d, p_msg = _compare_poly_ring(pa.get("poly"), pb.get("poly"), tol)
        if math.isfinite(p_d):
            max_xy = max(max_xy, p_d)
        if not p_ok:
            diffs.append(f"poly: {p_msg}")
    return diffs, max_xy


def verify_placement_freeze(
    placed_board: dict[str, Any],
    routed_board: dict[str, Any],
    *,
    locked_refs: list[str] | set[str] | tuple[str, ...] | None = None,
    tol: float = 1e-6,
) -> dict[str, Any]:
    """Verify exact mechanical/pad/outline/stackup/NPTH freeze invariance between Phase 1 and Phase 2."""
    tol_f = max(0.0, float(tol))
    violations: list[dict[str, Any]] = []

    # 1. Board-level geometry & stackup invariance
    outline_ok, outline_drift, outline_msg = _compare_poly_ring(
        placed_board.get("outline"), routed_board.get("outline"), tol_f
    )
    if not outline_ok:
        violations.append({"kind": "OUTLINE_DRIFT", "detail": outline_msg})

    stackup_ok = (
        _deep_equal_tol(placed_board.get("stackup"), routed_board.get("stackup"), tol_f)
        and _deep_equal_tol(placed_board.get("stackup_layers"), routed_board.get("stackup_layers"), tol_f)
        and _deep_equal_tol(placed_board.get("layers"), routed_board.get("layers"), tol_f)
    )
    if not stackup_ok:
        violations.append({"kind": "STACKUP_DRIFT", "detail": "stackup/stackup_layers/layers changed between placed and routed"})

    npth_ok = _deep_equal_tol(placed_board.get("npth_holes") or [], routed_board.get("npth_holes") or [], tol_f)
    if not npth_ok:
        violations.append({"kind": "NPTH_HOLES_DRIFT", "detail": "npth_holes changed between placed and routed"})

    cutouts_ok = _deep_equal_tol(placed_board.get("cutouts") or [], routed_board.get("cutouts") or [], tol_f)
    if not cutouts_ok:
        violations.append({"kind": "CUTOUTS_DRIFT", "detail": "cutouts changed between placed and routed"})

    keepouts_ok = _deep_equal_tol(placed_board.get("keepouts") or [], routed_board.get("keepouts") or [], tol_f)
    if not keepouts_ok:
        violations.append({"kind": "KEEPOUTS_DRIFT", "detail": "keepouts changed between placed and routed"})

    # 2. Component pose, aoutline, and pad invariance
    ca = _board_comps(placed_board)
    cb = _board_comps(routed_board)
    keys_a = set(str(k) for k in ca.keys())
    keys_b = set(str(k) for k in cb.keys())
    missing_refs = sorted(keys_a - keys_b)
    extra_refs = sorted(keys_b - keys_a)
    for r in missing_refs:
        violations.append({"kind": "COMP_MISSING", "ref": r, "detail": f"Component {r} missing in routed board"})
    for r in extra_refs:
        violations.append({"kind": "COMP_ADDED", "ref": r, "detail": f"Component {r} added in routed board"})

    max_pose_drift = 0.0
    max_rot_drift = 0.0
    max_aoutline_drift = 0.0
    max_pad_drift = 0.0
    pads_checked = 0
    drifted_refs: set[str] = set(missing_refs) | set(extra_refs)

    for ref in sorted(keys_a & keys_b):
        comp_a = ca[ref]
        comp_b = cb[ref]
        if not isinstance(comp_a, dict) or not isinstance(comp_b, dict):
            if comp_a != comp_b:
                drifted_refs.add(ref)
                violations.append({"kind": "COMP_MISMATCH", "ref": ref, "detail": "Component record type mismatch"})
            continue

        # Pose coordinates
        dx_ok, dx = _num_close(comp_a.get("x", 0.0), comp_b.get("x", 0.0), tol_f)
        dy_ok, dy = _num_close(comp_a.get("y", 0.0), comp_b.get("y", 0.0), tol_f)
        pos_d = math.hypot(dx, dy) if math.isfinite(dx) and math.isfinite(dy) else float("inf")
        if math.isfinite(pos_d):
            max_pose_drift = max(max_pose_drift, pos_d)
        if not (dx_ok and dy_ok):
            drifted_refs.add(ref)
            violations.append(
                {
                    "kind": "POSE_DRIFT",
                    "ref": ref,
                    "detail": f"xy ({comp_a.get('x')}, {comp_a.get('y')}) != ({comp_b.get('x')}, {comp_b.get('y')})",
                }
            )

        for akey in ("rot", "vrot"):
            if comp_a.get(akey) is None and comp_b.get(akey) is None:
                continue
            try:
                ad = _angle_diff_deg(float(comp_a.get(akey, 0.0)), float(comp_b.get(akey, 0.0)))
            except (TypeError, ValueError):
                ad = float("inf")
            if math.isfinite(ad):
                max_rot_drift = max(max_rot_drift, ad)
            if ad > tol_f:
                drifted_refs.add(ref)
                violations.append(
                    {
                        "kind": "ROT_DRIFT",
                        "ref": ref,
                        "detail": f"{akey}: {comp_a.get(akey)!r} != {comp_b.get(akey)!r}",
                    }
                )

        side_a = str(comp_a.get("side", "TOP")).upper()
        side_b = str(comp_b.get("side", "TOP")).upper()
        mir_a = bool(comp_a.get("mirror", side_a == "BOT"))
        mir_b = bool(comp_b.get("mirror", side_b == "BOT"))
        dnp_a = bool(comp_a.get("dnp", False))
        dnp_b = bool(comp_b.get("dnp", False))
        if side_a != side_b or mir_a != mir_b or dnp_a != dnp_b:
            drifted_refs.add(ref)
            violations.append(
                {
                    "kind": "SIDE_OR_DNP_DRIFT",
                    "ref": ref,
                    "detail": f"(side,mirror,dnp): ({side_a},{mir_a},{dnp_a}) != ({side_b},{mir_b},{dnp_b})",
                }
            )

        ao_ok, ao_d, ao_msg = _compare_poly_ring(comp_a.get("aoutline"), comp_b.get("aoutline"), tol_f)
        if math.isfinite(ao_d):
            max_aoutline_drift = max(max_aoutline_drift, ao_d)
        if not ao_ok:
            drifted_refs.add(ref)
            violations.append({"kind": "AOUTLINE_DRIFT", "ref": ref, "detail": ao_msg})

        pads_a = comp_a.get("pads") or []
        pads_b = comp_b.get("pads") or []
        if len(pads_a) != len(pads_b):
            drifted_refs.add(ref)
            violations.append(
                {
                    "kind": "PAD_COUNT_DRIFT",
                    "ref": ref,
                    "detail": f"pad count {len(pads_a)} != {len(pads_b)}",
                }
            )
            continue

        for p_idx, (pa, pb) in enumerate(zip(pads_a, pads_b)):
            pads_checked += 1
            p_diffs, p_xy = _compare_pad(pa, pb, tol_f)
            if math.isfinite(p_xy):
                max_pad_drift = max(max_pad_drift, p_xy)
            if p_diffs:
                drifted_refs.add(ref)
                violations.append(
                    {
                        "kind": "PAD_DRIFT",
                        "ref": ref,
                        "pad_index": p_idx,
                        "pin": str(pa.get("pin", "")),
                        "detail": "; ".join(p_diffs),
                    }
                )

    # 3. Explicit locked_refs assertion
    locked_checked = sorted({str(r).strip() for r in (locked_refs or []) if str(r).strip()})
    locked_missing: list[str] = []
    locked_drifted: list[str] = []
    for lr in locked_checked:
        if lr not in keys_a or lr not in keys_b:
            locked_missing.append(lr)
            if lr not in missing_refs and lr not in extra_refs:
                violations.append({"kind": "LOCKED_REF_MISSING", "ref": lr, "detail": f"Locked ref {lr} absent in placed and/or routed board"})
        elif lr in drifted_refs:
            locked_drifted.append(lr)
    locked_ok = (len(locked_missing) == 0) and (len(locked_drifted) == 0)

    return {
        "ok": len(violations) == 0,
        "tol": tol_f,
        "comps_checked": len(keys_a & keys_b),
        "pads_checked": pads_checked,
        "max_pose_drift_mm": round(max_pose_drift, 8),
        "max_rot_drift_deg": round(max_rot_drift, 8),
        "max_aoutline_drift_mm": round(max_aoutline_drift, 8),
        "max_pad_drift_mm": round(max_pad_drift, 8),
        "outline_ok": outline_ok,
        "outline_max_drift_mm": round(outline_drift, 8) if math.isfinite(outline_drift) else None,
        "stackup_ok": stackup_ok,
        "npth_holes_ok": npth_ok,
        "cutouts_ok": cutouts_ok,
        "keepouts_ok": keepouts_ok,
        "locked_refs_checked": locked_checked,
        "locked_refs_ok": locked_ok,
        "locked_refs_missing": locked_missing,
        "locked_refs_drifted": locked_drifted,
        "missing_refs": missing_refs,
        "extra_refs": extra_refs,
        "violation_count": len(violations),
        "violations": violations,
    }
