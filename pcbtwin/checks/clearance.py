"""Full-layer, all-net (including GND and through-via penetration) copper clearance & short checker.

Scans every copper layer in ``board.json`` (plus optional ``scenario.json`` route)
using exact Shapely Euclidean polygon geometry over:
- ``tracks`` (buffered line segments),
- ``arcs`` (densely discretized circular arc polylines),
- ``regions`` and ``compregions`` (solid copper polygons),
- component ``pads`` (SMD pads on their side layer; through-hole pads on every copper layer),
- ``vias`` (outer annular copper diameter across every traversed copper layer ``l1..l2``).

Detects cross-net shorts (``distance <= 0.0`` mm) and clearance violations
(``distance < min_clearance_mm``), and reports global minimum cross-net copper
clearances both including and excluding ``GND``.
"""
from __future__ import annotations

from typing import Any

from shapely.ops import nearest_points
from shapely.strtree import STRtree

from pcbtwin.checks._geom import apply_drop_ad, board_layers, collect_copper

_SHORT_EPS_MM = 1e-6
_CLEARANCE_EPS_MM = 1e-6


def _is_gnd_net(net: str) -> bool:
    return str(net or "").strip().upper() == "GND"


def _same_fixed_component(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when both objects are fixed footprint primitives belonging to the same component."""
    if a["kind"] not in ("pad", "region") or b["kind"] not in ("pad", "region"):
        return False
    ref_a = a.get("ref") or ""
    ref_b = b.get("ref") or ""
    return bool(ref_a and ref_a == ref_b)


def _should_skip_pair(
    a: dict[str, Any],
    b: dict[str, Any],
    *,
    include_same_comp_pads: bool,
) -> bool:
    net_a = str(a.get("net") or "")
    net_b = str(b.get("net") or "")
    # Same named net -> electrically connected, not a foreign-net conflict.
    if net_a and net_b and net_a == net_b:
        return True
    # Fixed footprint primitives on the same component (e.g., fine-pitch connector pins or
    # component-local copper regions) are governed by library geometry & fab-check.
    if not include_same_comp_pads and _same_fixed_component(a, b):
        return True
    # Two unnetted fixed pads on different components without routed copper are ignored
    # unless same-comp pad checks are explicitly enabled.
    if not net_a and not net_b and a["kind"] == "pad" and b["kind"] == "pad":
        return True
    return False


def _obj_ref(o: dict[str, Any]) -> dict[str, str]:
    return {
        "id": str(o["id"]),
        "kind": str(o["kind"]),
        "net": str(o.get("net") or ""),
    }


def _pair_midpoint(ga: Any, gb: Any) -> tuple[float, float]:
    try:
        pa, pb = nearest_points(ga, gb)
        return (round((pa.x + pb.x) / 2.0, 4), round((pa.y + pb.y) / 2.0, 4))
    except Exception:
        c = ga.centroid
        return (round(float(c.x), 4), round(float(c.y), 4))


def check_clearance(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    *,
    placements: dict[str, Any] | None = None,
    min_clearance_mm: float = 0.10,
    exclude_gnd: bool = False,
    include_same_comp_pads: bool = False,
    arc_steps_per_90: int = 24,
) -> dict[str, Any]:
    """Run full-layer all-net Euclidean copper clearance and short verification.

    Parameters
    ----------
    board:
        Board dictionary loaded from ``board.json``.
    route:
        Optional scenario or route dictionary overlaid onto ``board``.
    placements:
        Optional component placement overrides.
    min_clearance_mm:
        Minimum required foreign-net copper-to-copper spacing in mm (default ``0.10``).
    exclude_gnd:
        When ``True``, pairs involving net ``GND`` are omitted from violation reporting
        (global minimum clearance metrics both with and without ``GND`` are still computed).
    include_same_comp_pads:
        When ``True``, also check fixed pad-to-pad clearance within the same component.
    arc_steps_per_90:
        Angular discretization density per 90-degree arc span (default ``24``).
    """
    board_eff, route_eff = apply_drop_ad(board, route)
    layers = board_layers(board_eff)
    all_objs = collect_copper(
        board_eff,
        route_eff,
        placements=placements,
        arc_steps_per_90=arc_steps_per_90,
    )

    shorts: list[dict[str, Any]] = []
    clearance_violations: list[dict[str, Any]] = []

    best_with_gnd: dict[str, Any] | None = None
    best_no_gnd: dict[str, Any] | None = None
    per_layer_min_with_gnd: dict[str, float | None] = {}
    per_layer_min_no_gnd: dict[str, float | None] = {}

    def _update_best(
        cur: dict[str, Any] | None,
        dist: float,
        layer: str,
        oa: dict[str, Any],
        ob: dict[str, Any],
    ) -> dict[str, Any]:
        if cur is not None and dist >= cur["distance_mm"] - 1e-9:
            return cur
        mx, my = _pair_midpoint(oa["g"], ob["g"])
        return {
            "layer": layer,
            "distance_mm": round(float(dist), 5),
            "x": mx,
            "y": my,
            "a": _obj_ref(oa),
            "b": _obj_ref(ob),
        }

    search_radius = max(float(min_clearance_mm) + 0.50, 1.50)

    for layer in layers:
        l_objs = [o for o in all_objs if layer in o["layers"] and not o["g"].is_empty]
        if len(l_objs) < 2:
            per_layer_min_with_gnd[layer] = None
            per_layer_min_no_gnd[layer] = None
            continue

        geoms = [o["g"] for o in l_objs]
        tree = STRtree(geoms)

        layer_best_with_gnd: float | None = None
        layer_best_no_gnd: float | None = None
        checked_pairs: set[tuple[int, int]] = set()

        for i, oa in enumerate(l_objs):
            ga = geoms[i]
            cand_idxs = tree.query(ga.buffer(search_radius))
            for raw_j in cand_idxs:
                j = int(raw_j)
                if j <= i:
                    continue
                ob = l_objs[j]
                if _should_skip_pair(oa, ob, include_same_comp_pads=include_same_comp_pads):
                    continue
                checked_pairs.add((i, j))
                d = float(ga.distance(geoms[j]))
                involves_gnd = _is_gnd_net(oa.get("net", "")) or _is_gnd_net(ob.get("net", ""))

                if layer_best_with_gnd is None or d < layer_best_with_gnd:
                    layer_best_with_gnd = d
                best_with_gnd = _update_best(best_with_gnd, d, layer, oa, ob)

                if not involves_gnd:
                    if layer_best_no_gnd is None or d < layer_best_no_gnd:
                        layer_best_no_gnd = d
                    best_no_gnd = _update_best(best_no_gnd, d, layer, oa, ob)

                if exclude_gnd and involves_gnd:
                    continue

                if d <= _SHORT_EPS_MM:
                    mx, my = _pair_midpoint(ga, geoms[j])
                    shorts.append(
                        {
                            "kind": "SHORT",
                            "severity": "ERROR",
                            "layer": layer,
                            "distance_mm": 0.0,
                            "required_mm": round(float(min_clearance_mm), 4),
                            "x": mx,
                            "y": my,
                            "a": _obj_ref(oa),
                            "b": _obj_ref(ob),
                            "detail": (
                                f"{layer} copper short between {oa['kind']}:{oa['id']} "
                                f"({oa.get('net') or 'UNNETTED'}) and {ob['kind']}:{ob['id']} "
                                f"({ob.get('net') or 'UNNETTED'}) at ({mx:.4f}, {my:.4f})"
                            ),
                        }
                    )
                elif d < float(min_clearance_mm) - _CLEARANCE_EPS_MM:
                    mx, my = _pair_midpoint(ga, geoms[j])
                    clearance_violations.append(
                        {
                            "kind": "CLEARANCE",
                            "severity": "ERROR",
                            "layer": layer,
                            "distance_mm": round(d, 5),
                            "required_mm": round(float(min_clearance_mm), 4),
                            "x": mx,
                            "y": my,
                            "a": _obj_ref(oa),
                            "b": _obj_ref(ob),
                            "detail": (
                                f"{layer} clearance {d:.4f}mm < {min_clearance_mm:.4f}mm "
                                f"between {oa['kind']}:{oa['id']} ({oa.get('net') or 'UNNETTED'}) "
                                f"and {ob['kind']}:{ob['id']} ({ob.get('net') or 'UNNETTED'}) "
                                f"at ({mx:.4f}, {my:.4f})"
                            ),
                        }
                    )

        # Fallback for sparse layers where all foreign pairs are farther than search_radius:
        # compute exact nearest foreign pair so global_min_clearance is never falsely None.
        if layer_best_with_gnd is None or layer_best_no_gnd is None:
            for i, oa in enumerate(l_objs):
                ga = geoms[i]
                for j in range(i + 1, len(l_objs)):
                    if (i, j) in checked_pairs:
                        continue
                    ob = l_objs[j]
                    if _should_skip_pair(oa, ob, include_same_comp_pads=include_same_comp_pads):
                        continue
                    involves_gnd = _is_gnd_net(oa.get("net", "")) or _is_gnd_net(ob.get("net", ""))
                    if layer_best_with_gnd is not None and involves_gnd:
                        continue
                    d = float(ga.distance(geoms[j]))
                    if layer_best_with_gnd is None or d < layer_best_with_gnd:
                        layer_best_with_gnd = d
                    best_with_gnd = _update_best(best_with_gnd, d, layer, oa, ob)
                    if not involves_gnd:
                        if layer_best_no_gnd is None or d < layer_best_no_gnd:
                            layer_best_no_gnd = d
                        best_no_gnd = _update_best(best_no_gnd, d, layer, oa, ob)

        per_layer_min_with_gnd[layer] = (
            round(layer_best_with_gnd, 5) if layer_best_with_gnd is not None else None
        )
        per_layer_min_no_gnd[layer] = (
            round(layer_best_no_gnd, 5) if layer_best_no_gnd is not None else None
        )

    shorts.sort(key=lambda r: (r["layer"], r["a"]["id"], r["b"]["id"]))
    clearance_violations.sort(key=lambda r: (r["distance_mm"], r["layer"], r["a"]["id"], r["b"]["id"]))
    violations = shorts + clearance_violations

    min_with_gnd = best_with_gnd["distance_mm"] if best_with_gnd is not None else None
    min_no_gnd = best_no_gnd["distance_mm"] if best_no_gnd is not None else None
    active_min = min_no_gnd if exclude_gnd else min_with_gnd

    return {
        "ok": len(violations) == 0,
        "min_clearance_mm": round(float(min_clearance_mm), 4),
        "exclude_gnd": bool(exclude_gnd),
        "short_count": len(shorts),
        "clearance_violation_count": len(clearance_violations),
        "violation_count": len(violations),
        "global_min_clearance_mm": active_min,
        "global_min_clearance_with_gnd_mm": min_with_gnd,
        "global_min_clearance_no_gnd_mm": min_no_gnd,
        "global_min_pair_with_gnd": best_with_gnd,
        "global_min_pair_no_gnd": best_no_gnd,
        "per_layer_min_clearance_mm": (
            per_layer_min_no_gnd if exclude_gnd else per_layer_min_with_gnd
        ),
        "per_layer_min_clearance_with_gnd_mm": per_layer_min_with_gnd,
        "per_layer_min_clearance_no_gnd_mm": per_layer_min_no_gnd,
        "shorts": shorts,
        "clearance_violations": clearance_violations,
        "violations": violations,
        "layers_checked": layers,
        "objects_checked": len(all_objs),
    }
