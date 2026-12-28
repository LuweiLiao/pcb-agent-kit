"""High-voltage clearance and surface creepage verification (IPC-2221B & IEC 60664-1).

Provides:
- ``ipc2221_clearance_mm``: IPC-2221B Table 6-1 conductor spacing (B1 internal, B2 external uncoated, B4 external coated)
- ``iec60664_limits_mm``: IEC 60664-1 Table F.2 air clearance and Table F.4 surface creepage limits
- ``creepage_distance_mm``: exact shortest surface path routing around milled board slots/cutouts via visibility graph + Dijkstra
- ``check_hv_isolation``: full board + route HV-to-LV and inter-HV isolation audit across outer and inner layers
"""
from __future__ import annotations

import heapq
import math
import re
from typing import Any, Sequence

from shapely import covers as _shp_covers
from shapely import distance as _shp_distance
from shapely import shortest_line as _shp_shortest_line
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.polygon import orient
from shapely.ops import nearest_points, unary_union
from shapely.prepared import prep
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    board_layers,
    collect_copper,
    effective_pad_geoms,
    is_power_or_gnd_net,
    iter_merged_primitives,
    region_polygon,
    unwrap_route,
)
from pcbtwin.core.route_check import is_gnd_plane_net

_GND_TOKEN_RE = re.compile(
    r"^(?:[A-Z0-9]+[_-])*(?:GND|PGND|AGND|DGND|HGND|SGND|CGND|VSS|AVSS|DVSS|PVSS)(?:[_-]?[A-Z0-9]*)?$",
    re.IGNORECASE,
)
_EPS0_F_PER_M = 8.854187817e-12
_DEFAULT_FR4_DK = 4.2


def _is_same_component_pair(obj_a: dict[str, Any], obj_b: dict[str, Any]) -> bool:
    """Return True when both copper primitives are fixed pads of the same real component."""
    if obj_a.get("kind") != "pad" or obj_b.get("kind") != "pad":
        return False
    ref_a = str(obj_a.get("ref") or "").strip()
    ref_b = str(obj_b.get("ref") or "").strip()
    return bool(ref_a and ref_a == ref_b and not ref_a.startswith("_FREE_"))


def _is_gnd_net(net: str, hv_set: set[str]) -> bool:
    if not net or net in hv_set:
        return False
    return is_power_or_gnd_net(net) and bool(_GND_TOKEN_RE.match(net))


def _adjacent_dielectrics(
    board: dict[str, Any],
    layers: list[str],
) -> list[dict[str, Any]]:
    """Extract adjacent copper-layer dielectric spacing (mm) and Dk from ``board['stackup']``."""
    stackup = board.get("stackup")
    if not isinstance(stackup, dict) or len(layers) < 2:
        return []
    raw_layers = stackup.get("layers")
    if not isinstance(raw_layers, list) or not raw_layers:
        return []
    cu_positions = [i for i, item in enumerate(raw_layers) if isinstance(item, dict) and str(item.get("kind") or "").lower() == "copper"]
    if len(cu_positions) != len(layers):
        return []

    pairs: list[dict[str, Any]] = []
    for k in range(len(layers) - 1):
        i0, i1 = cu_positions[k], cu_positions[k + 1]
        d_total = 0.0
        dk_vals: list[float] = []
        dk_assumed = False
        for item in raw_layers[i0 + 1 : i1]:
            if not isinstance(item, dict):
                continue
            if str(item.get("kind") or "").lower() != "dielectric":
                continue
            d_raw = item.get("dielectric_mm")
            if d_raw is None:
                d_raw = item.get("thickness_mm")
            try:
                d_val = float(d_raw or 0.0)
            except (TypeError, ValueError):
                d_val = 0.0
            if d_val <= 0.0:
                continue
            d_total += d_val
            try:
                dk_raw = float(item.get("dk") or 0.0)
            except (TypeError, ValueError):
                dk_raw = 0.0
            if dk_raw > 0.0:
                dk_vals.append(dk_raw)
            else:
                dk_assumed = True
        if d_total <= 0.0:
            continue
        if dk_vals:
            dk_eff = sum(dk_vals) / len(dk_vals)
        else:
            dk_eff = _DEFAULT_FR4_DK
            dk_assumed = True
        pairs.append(
            {
                "pair": f"{layers[k]}-{layers[k + 1]}",
                "layer_a": layers[k],
                "layer_b": layers[k + 1],
                "dielectric_mm": round(d_total, 4),
                "dk": round(dk_eff, 3),
                "dk_assumed": dk_assumed,
            }
        )
    return pairs


def _comp_projection_poly(
    comp: dict[str, Any],
    pad_geoms: list[dict[str, Any]],
    *,
    has_override: bool,
) -> Polygon:
    """Return component footprint projection polygon (preferring ``aoutline`` when unmoved)."""
    if not has_override:
        ao = comp.get("aoutline")
        if isinstance(ao, (list, tuple)) and len(ao) >= 3:
            if isinstance(ao[0], (list, tuple)) and len(ao[0]) >= 2:
                try:
                    poly = Polygon([(float(p[0]), float(p[1])) for p in ao]).buffer(0)
                    if not poly.is_empty and poly.area > 1e-6:
                        return poly
                except Exception:
                    pass
    if pad_geoms:
        try:
            env = unary_union([p["g"] for p in pad_geoms]).envelope
            if not env.is_empty and env.area > 1e-6:
                return env
        except Exception:
            pass
    return Polygon()


def _audit_hv_architecture(
    board: dict[str, Any],
    rt: dict[str, Any],
    *,
    layers: list[str],
    outer_layers: set[str],
    hv_set: set[str],
    outline: list[tuple[float, float]] | None,
    placements: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Cross-layer HV flood ratio, LV IC-over-HV projection, and HV-GND plane coupling audit."""
    _tracks, _vias, _arcs, regions = iter_merged_primitives(board, rt)

    board_area_mm2 = 0.0
    if outline and len(outline) >= 3:
        try:
            bpoly = Polygon(outline).buffer(0)
            board_area_mm2 = float(bpoly.area)
        except Exception:
            board_area_mm2 = 0.0

    hv_regs_by_lay: dict[str, list[Polygon]] = {lay: [] for lay in layers}
    gnd_regs_by_lay: dict[str, list[Polygon]] = {lay: [] for lay in layers}
    hv_net_regs_by_lay: dict[str, dict[str, list[Polygon]]] = {lay: {} for lay in layers}
    for reg in regions:
        lay = str(reg.get("layer") or "")
        net = str(reg.get("net") or "")
        if lay not in hv_regs_by_lay or not net:
            continue
        poly = region_polygon(reg)
        if poly.is_empty or poly.area <= 1e-6:
            continue
        if net in hv_set:
            hv_regs_by_lay[lay].append(poly)
            hv_net_regs_by_lay[lay].setdefault(net, []).append(poly)
        elif _is_gnd_net(net, hv_set):
            gnd_regs_by_lay[lay].append(poly)

    hv_union: dict[str, Any] = {
        lay: unary_union(plist).buffer(0) if plist else Polygon()
        for lay, plist in hv_regs_by_lay.items()
    }
    gnd_union: dict[str, Any] = {
        lay: unary_union(plist).buffer(0) if plist else Polygon()
        for lay, plist in gnd_regs_by_lay.items()
    }

    if board_area_mm2 <= 1e-6:
        all_polys = [p for p in (*hv_union.values(), *gnd_union.values()) if not p.is_empty]
        if all_polys:
            board_area_mm2 = float(unary_union(all_polys).envelope.area)

    layer_summary: dict[str, dict[str, Any]] = {}
    outer_hv_flood_ratio: dict[str, float] = {}
    outer_gnd_ratio: dict[str, float] = {}
    for lay in layers:
        hv_a = float(hv_union[lay].area) if not hv_union[lay].is_empty else 0.0
        gnd_a = float(gnd_union[lay].area) if not gnd_union[lay].is_empty else 0.0
        hv_r = (hv_a / board_area_mm2) if board_area_mm2 > 1e-6 else 0.0
        gnd_r = (gnd_a / board_area_mm2) if board_area_mm2 > 1e-6 else 0.0
        layer_summary[lay] = {
            "hv_area_mm2": round(hv_a, 2),
            "gnd_area_mm2": round(gnd_a, 2),
            "hv_ratio": round(hv_r, 4),
            "gnd_ratio": round(gnd_r, 4),
        }
        if lay in outer_layers:
            outer_hv_flood_ratio[lay] = round(hv_r, 4)
            outer_gnd_ratio[lay] = round(gnd_r, 4)

    # LV IC / control component projections over HV planes on non-component layers
    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in effective_pad_geoms(board, placements):
        pads_by_ref.setdefault(str(p.get("ref") or ""), []).append(p)

    comps = board.get("comps") or {}
    pl_map = placements or {}
    comp_side_counts: dict[str, int] = {}
    lv_comp_over_hv: list[dict[str, Any]] = []
    for ref, comp in sorted(comps.items()):
        if not isinstance(comp, dict) or ref.startswith("_"):
            continue
        cpads = pads_by_ref.get(ref, [])
        if not cpads:
            continue
        side = str(cpads[0].get("side") or comp.get("side") or "TOP").upper()
        comp_side_counts[side] = comp_side_counts.get(side, 0) + 1
        comp_nets = {str(p.get("net") or "") for p in cpads if p.get("net")}
        has_hv_pin = bool(comp_nets & hv_set)
        lv_sig_nets = {n for n in comp_nets if n not in hv_set and not _is_gnd_net(n, hv_set)}
        is_pure_lv = not has_hv_pin and bool(lv_sig_nets) and (
            len(cpads) >= 3 or ref.upper().startswith(("U", "IC", "X", "Y"))
        )
        is_mixed_ic = has_hv_pin and len(cpads) >= 4 and len(lv_sig_nets) >= 2
        if not (is_pure_lv or is_mixed_ic):
            continue
        proj = _comp_projection_poly(comp, cpads, has_override=(ref in pl_map))
        if proj.is_empty or proj.area <= 1e-6:
            continue
        proj_area = float(proj.area)
        for lay in layers:
            if lay == side or hv_union[lay].is_empty:
                continue
            ov_hv = float(hv_union[lay].intersection(proj).area)
            ratio = ov_hv / proj_area
            if ratio < 0.25:
                continue
            ov_gnd = float(gnd_union[lay].intersection(proj).area) if not gnd_union[lay].is_empty else 0.0
            nets_hit = sorted(
                net
                for net, nlist in hv_net_regs_by_lay[lay].items()
                if unary_union(nlist).buffer(0).intersection(proj).area >= 0.05 * proj_area
            )
            lv_comp_over_hv.append(
                {
                    "ref": ref,
                    "layer": lay,
                    "comp_side": side,
                    "pure_lv": is_pure_lv,
                    "overlap_ratio": round(ratio, 4),
                    "overlap_area_mm2": round(ov_hv, 2),
                    "bbox_area_mm2": round(proj_area, 2),
                    "gnd_overlap_ratio": round(ov_gnd / proj_area, 4),
                    "hv_nets": nets_hit,
                }
            )
    lv_comp_over_hv.sort(key=lambda r: (not r["pure_lv"], -r["overlap_ratio"], r["ref"], r["layer"]))

    # Per-HV-net planar unions (generic, zero hardcoded net names) for bus-level coupling breakdown
    hv_net_union: dict[str, dict[str, Any]] = {}
    for lay in layers:
        for net, nlist in hv_net_regs_by_lay[lay].items():
            hv_net_union.setdefault(net, {})[lay] = unary_union(nlist).buffer(0)

    # Adjacent-layer HV <-> GND plane-pair dielectric coupling (from stackup)
    adj_pairs = _adjacent_dielectrics(board, layers)
    adj_coupling: list[dict[str, Any]] = []
    total_cap_pf = 0.0
    total_ov_mm2 = 0.0
    per_net_acc: dict[str, dict[str, Any]] = {}
    min_stackup_d_mm: float | None = None
    for ap in adj_pairs:
        la, lb = ap["layer_a"], ap["layer_b"]
        d_mm = float(ap["dielectric_mm"])
        dk = float(ap["dk"])
        if min_stackup_d_mm is None or d_mm < min_stackup_d_mm:
            min_stackup_d_mm = d_mm
        ov_ab = (
            float(hv_union[la].intersection(gnd_union[lb]).area)
            if (not hv_union[la].is_empty and not gnd_union[lb].is_empty)
            else 0.0
        )
        ov_ba = (
            float(hv_union[lb].intersection(gnd_union[la]).area)
            if (not hv_union[lb].is_empty and not gnd_union[la].is_empty)
            else 0.0
        )
        ov_tot = ov_ab + ov_ba
        cap_pf = (_EPS0_F_PER_M * dk * (ov_tot * 1e-6) / (d_mm * 1e-3)) * 1e12
        total_cap_pf += cap_pf
        total_ov_mm2 += ov_tot
        adj_coupling.append(
            {
                "pair": ap["pair"],
                "dielectric_mm": d_mm,
                "dk": dk,
                "dk_assumed": ap["dk_assumed"],
                "overlap_hv_gnd_mm2": round(ov_tot, 2),
                "capacitance_pf": round(cap_pf, 2),
            }
        )
        for net, lmap in hv_net_union.items():
            na_g = lmap.get(la)
            nb_g = lmap.get(lb)
            nov_ab = (
                float(na_g.intersection(gnd_union[lb]).area)
                if (na_g is not None and not na_g.is_empty and not gnd_union[lb].is_empty)
                else 0.0
            )
            nov_ba = (
                float(nb_g.intersection(gnd_union[la]).area)
                if (nb_g is not None and not nb_g.is_empty and not gnd_union[la].is_empty)
                else 0.0
            )
            nov = nov_ab + nov_ba
            if nov > 0.0:
                ncap = (_EPS0_F_PER_M * dk * (nov * 1e-6) / (d_mm * 1e-3)) * 1e12
                rec = per_net_acc.setdefault(net, {"capacitance_pf": 0.0, "overlap_mm2": 0.0, "pairs": []})
                rec["capacitance_pf"] += ncap
                rec["overlap_mm2"] += nov
                rec["pairs"].append((nov, ap["pair"], d_mm, ncap))

    per_net_coupling: dict[str, dict[str, Any]] = {}
    for net, rec in sorted(per_net_acc.items(), key=lambda kv: -kv[1]["overlap_mm2"]):
        if rec["overlap_mm2"] < 1.0:
            continue
        best_ov = max(rec["pairs"], key=lambda t: t[0])
        per_net_coupling[net] = {
            "capacitance_pf": round(rec["capacitance_pf"], 2),
            "overlap_mm2": round(rec["overlap_mm2"], 2),
            "dominant_overlap_pair": best_ov[1],
            "dominant_dielectric_mm": best_ov[2],
            "dominant_pair_capacitance_pf": round(best_ov[3], 2),
        }

    active_pairs = [p for p in adj_coupling if p["overlap_hv_gnd_mm2"] >= 10.0]
    tightest_pair = min(active_pairs, key=lambda p: p["dielectric_mm"]) if active_pairs else None
    dominant_pair = max(active_pairs, key=lambda p: p["capacitance_pf"]) if active_pairs else None
    dominant_overlap_pair = max(active_pairs, key=lambda p: p["overlap_hv_gnd_mm2"]) if active_pairs else None
    cap_density = (total_cap_pf / total_ov_mm2) if total_ov_mm2 > 1e-6 else None

    total_hv_area = sum(layer_summary[lay]["hv_area_mm2"] for lay in layers)
    arch_findings: list[dict[str, Any]] = []
    if len(layers) >= 4 and board_area_mm2 > 1e-6 and total_hv_area > 0.0:
        for lay in sorted(outer_layers):
            hv_r = outer_hv_flood_ratio.get(lay, 0.0)
            gnd_r = outer_gnd_ratio.get(lay, 0.0)
            # Flag heatsink/outer HV flood replacing GND shield (particularly single-sided boards)
            if (hv_r >= 0.45 and gnd_r < 0.25) or (hv_r >= 0.50 and hv_r > gnd_r * 2.0):
                arch_findings.append(
                    {
                        "code": "OUTER_HV_FLOOD",
                        "severity": "warning",
                        "layer": lay,
                        "detail": (
                            f"outer layer {lay} carries {hv_r:.1%} HV copper flood "
                            f"with only {gnd_r:.1%} GND pour; keep heatsink/outer sides "
                            f"GND-shielded and localize HV busbars under power stages"
                        ),
                        "metrics": {
                            "outer_hv_flood_ratio": hv_r,
                            "outer_gnd_ratio": gnd_r,
                            "hv_area_mm2": layer_summary[lay]["hv_area_mm2"],
                            "gnd_area_mm2": layer_summary[lay]["gnd_area_mm2"],
                            "comp_count_on_layer": comp_side_counts.get(lay, 0),
                        },
                    }
                )

    pure_lv_heavy = [r for r in lv_comp_over_hv if r["pure_lv"] and r["overlap_ratio"] >= 0.50]
    if pure_lv_heavy:
        sample_refs = sorted({r["ref"] for r in pure_lv_heavy})[:10]
        layers_hit = sorted({r["layer"] for r in pure_lv_heavy})
        arch_findings.append(
            {
                "code": "LV_COMP_OVER_HV_PLANE",
                "severity": "warning",
                "layer": ",".join(layers_hit),
                "detail": (
                    f"{len({r['ref'] for r in pure_lv_heavy})} pure-LV IC/control component(s) "
                    f"({', '.join(sample_refs)}) have >=50% bbox projection over HV copper planes "
                    f"on {', '.join(layers_hit)}"
                ),
                "metrics": {
                    "component_count": len({r["ref"] for r in pure_lv_heavy}),
                    "layers": layers_hit,
                    "components": sample_refs,
                    "max_overlap_ratio": max(r["overlap_ratio"] for r in pure_lv_heavy),
                },
            }
        )

    if (
        len(layers) >= 4
        and adj_pairs
        and total_hv_area >= 200.0
        and min_stackup_d_mm is not None
        and min_stackup_d_mm <= 0.15
    ):
        if dominant_overlap_pair is None or (
            dominant_overlap_pair["dielectric_mm"] >= 0.30
            and dominant_overlap_pair["dielectric_mm"] >= 2.5 * min_stackup_d_mm
        ):
            dom_d = dominant_overlap_pair["dielectric_mm"] if dominant_overlap_pair else None
            dom_name = dominant_overlap_pair["pair"] if dominant_overlap_pair else None
            dom_ov = dominant_overlap_pair["overlap_hv_gnd_mm2"] if dominant_overlap_pair else 0.0
            dom_share = (dom_ov / total_ov_mm2) if total_ov_mm2 > 1e-6 else 0.0
            arch_findings.append(
                {
                    "code": "HV_GND_WEAK_COUPLING",
                    "severity": "warning",
                    "layer": dom_name or "STACKUP",
                    "detail": (
                        f"primary HV-to-GND plane overlap ({dom_ov:.1f} mm^2, {dom_share:.0%} of total) "
                        f"sits across thick {dom_d if dom_d is not None else 'N/A'} mm dielectric on "
                        f"{dom_name or 'none'} vs thin {min_stackup_d_mm:.4f} mm prepreg available "
                        f"(total={total_cap_pf:.1f} pF, density={cap_density:.3f} pF/mm^2)"
                        if cap_density is not None
                        else f"no adjacent HV-to-GND plane coupling found across stackup"
                    ),
                    "metrics": {
                        "adjacent_hv_gnd_capacitance_pf": round(total_cap_pf, 2),
                        "capacitance_density_pf_per_mm2": round(cap_density, 4) if cap_density is not None else None,
                        "dominant_overlap_pair": dom_name,
                        "dominant_overlap_mm2": round(dom_ov, 2),
                        "dominant_overlap_share": round(dom_share, 4),
                        "dominant_dielectric_mm": dom_d,
                        "min_stackup_dielectric_mm": round(min_stackup_d_mm, 4),
                    },
                }
            )

    hv_arch = {
        "board_area_mm2": round(board_area_mm2, 2),
        "hv_nets_checked": sorted(hv_set),
        "layer_summary": layer_summary,
        "outer_hv_flood_ratio": outer_hv_flood_ratio,
        "outer_gnd_ratio": outer_gnd_ratio,
        "lv_comp_over_hv_plane": lv_comp_over_hv,
        "adjacent_hv_gnd_pairs": adj_coupling,
        "adjacent_hv_gnd_capacitance_pf": round(total_cap_pf, 2) if adj_pairs else None,
        "capacitance_density_pf_per_mm2": round(cap_density, 4) if (adj_pairs and cap_density is not None) else None,
        "per_net_hv_gnd_coupling": per_net_coupling,
        "tightest_hv_gnd_pair": tightest_pair["pair"] if tightest_pair else None,
        "tightest_hv_gnd_dielectric_mm": tightest_pair["dielectric_mm"] if tightest_pair else None,
        "dominant_hv_gnd_pair": dominant_pair["pair"] if dominant_pair else None,
        "dominant_hv_gnd_dielectric_mm": dominant_pair["dielectric_mm"] if dominant_pair else None,
        "dominant_overlap_pair": dominant_overlap_pair["pair"] if dominant_overlap_pair else None,
        "dominant_overlap_dielectric_mm": dominant_overlap_pair["dielectric_mm"] if dominant_overlap_pair else None,
        "min_stackup_dielectric_mm": round(min_stackup_d_mm, 4) if min_stackup_d_mm is not None else None,
        "findings": arch_findings,
    }
    return hv_arch, arch_findings

# ---- IEC 60664-1 Table F.4: Creepage distances (mm) by working voltage (Vrms) ----
# Pollution Degree 2: (Material Group I, Material Group II, Material Group IIIa/IIIb)
_IEC_F4_PD2: tuple[tuple[float, tuple[float, float, float]], ...] = (
    (50.0, (0.60, 0.85, 1.20)),
    (63.0, (0.63, 0.90, 1.25)),
    (100.0, (0.71, 1.00, 1.40)),
    (125.0, (0.75, 1.05, 1.50)),
    (160.0, (0.80, 1.10, 1.60)),
    (200.0, (1.00, 1.40, 2.00)),
    (250.0, (1.25, 1.80, 2.50)),
    (320.0, (1.60, 2.20, 3.20)),
    (400.0, (2.00, 2.80, 4.00)),
    (500.0, (2.50, 3.60, 5.00)),
    (630.0, (3.20, 4.50, 6.30)),
    (800.0, (4.00, 5.60, 8.00)),
    (1000.0, (5.00, 7.10, 10.00)),
    (1250.0, (6.30, 9.00, 12.50)),
    (1600.0, (8.00, 11.00, 16.00)),
)

# Pollution Degree 1: independent of material group
_IEC_F4_PD1: tuple[tuple[float, float], ...] = (
    (50.0, 0.18),
    (63.0, 0.20),
    (100.0, 0.25),
    (125.0, 0.28),
    (160.0, 0.32),
    (200.0, 0.42),
    (250.0, 0.56),
    (320.0, 0.75),
    (400.0, 1.00),
    (500.0, 1.30),
    (630.0, 1.80),
    (800.0, 2.40),
    (1000.0, 3.20),
    (1250.0, 4.20),
    (1600.0, 5.60),
)

# Pollution Degree 3: (Material Group I, Material Group II, Material Group IIIa/IIIb)
_IEC_F4_PD3: tuple[tuple[float, tuple[float, float, float]], ...] = (
    (50.0, (1.50, 1.70, 1.90)),
    (63.0, (1.60, 1.80, 2.00)),
    (100.0, (1.80, 2.00, 2.20)),
    (125.0, (1.90, 2.10, 2.40)),
    (160.0, (2.00, 2.20, 2.50)),
    (200.0, (2.50, 2.80, 3.20)),
    (250.0, (3.20, 3.60, 4.00)),
    (320.0, (4.00, 4.50, 5.00)),
    (400.0, (5.00, 5.60, 6.30)),
    (500.0, (6.30, 7.10, 8.00)),
    (630.0, (8.00, 9.00, 10.00)),
    (800.0, (10.00, 11.00, 12.50)),
    (1000.0, (12.50, 14.00, 16.00)),
    (1250.0, (16.00, 18.00, 20.00)),
    (1600.0, (20.00, 22.00, 25.00)),
)

# ---- IEC 60664-1 Table F.2: Air clearances (mm), Case A inhomogeneous field, OVC II, <= 2000 m ----
_IEC_F2_BASIC: tuple[tuple[float, float], ...] = (
    (50.0, 0.10),
    (100.0, 0.50),
    (150.0, 0.50),
    (300.0, 1.50),
    (600.0, 3.00),
    (1000.0, 5.50),
    (1500.0, 8.00),
)

_IEC_F2_REINFORCED: tuple[tuple[float, float], ...] = (
    (50.0, 0.50),
    (100.0, 1.50),
    (150.0, 1.50),
    (300.0, 3.00),
    (600.0, 5.50),
    (1000.0, 8.00),
    (1500.0, 14.00),
)

_MG_INDEX: dict[str, int] = {
    "I": 0,
    "II": 1,
    "III": 2,
    "IIIA": 2,
    "IIIB": 2,
}

_PD_MIN_SLOT_MM: dict[int, float] = {1: 0.25, 2: 1.0, 3: 1.5}
_PD_MIN_CLR_MM: dict[int, float] = {1: 0.04, 2: 0.20, 3: 0.80}


def _interp_1d(v: float, table: Sequence[tuple[float, float]]) -> float:
    if v <= table[0][0]:
        return table[0][1]
    for (v0, y0), (v1, y1) in zip(table, table[1:]):
        if v <= v1:
            return y0 + (y1 - y0) * (v - v0) / (v1 - v0)
    v0, y0 = table[-2]
    v1, y1 = table[-1]
    return y1 + (y1 - y0) * (v - v1) / (v1 - v0)


def _interp_mg(
    v: float,
    table: Sequence[tuple[float, tuple[float, float, float]]],
    mg_idx: int,
) -> float:
    if v <= table[0][0]:
        return table[0][1][mg_idx]
    for (v0, a), (v1, b) in zip(table, table[1:]):
        if v <= v1:
            return a[mg_idx] + (b[mg_idx] - a[mg_idx]) * (v - v0) / (v1 - v0)
    v0, a = table[-2]
    v1, b = table[-1]
    return b[mg_idx] + (b[mg_idx] - a[mg_idx]) * (v - v1) / (v1 - v0)


def ipc2221_clearance_mm(
    voltage_v: float,
    *,
    internal: bool = False,
    coated: bool = False,
) -> float:
    """Return IPC-2221B Table 6-1 minimum conductor spacing in mm.

    - ``internal=True`` -> Column B1 (Internal Conductors)
    - ``internal=False, coated=False`` -> Column B2 (External, Uncoated, <= 3050 m)
    - ``internal=False, coated=True`` -> Column B4 (External, Permanent Polymer Coating)
    """
    v = abs(float(voltage_v))
    if v <= 0.0:
        return 0.0

    if internal:
        table = (
            (15.0, 0.05),
            (30.0, 0.05),
            (50.0, 0.10),
            (100.0, 0.10),
            (150.0, 0.20),
            (170.0, 0.20),
            (250.0, 0.20),
            (300.0, 0.20),
            (500.0, 0.25),
        )
        base, slope = 0.25, 0.0025
    elif coated:
        table = (
            (15.0, 0.05),
            (30.0, 0.05),
            (50.0, 0.13),
            (100.0, 0.13),
            (150.0, 0.40),
            (170.0, 0.40),
            (250.0, 0.40),
            (300.0, 0.40),
            (500.0, 0.80),
        )
        base, slope = 0.80, 0.00305
    else:
        table = (
            (15.0, 0.10),
            (30.0, 0.10),
            (50.0, 0.60),
            (100.0, 0.60),
            (150.0, 0.60),
            (170.0, 1.25),
            (250.0, 1.25),
            (300.0, 1.25),
            (500.0, 2.50),
        )
        base, slope = 2.50, 0.005

    for lim, dist in table:
        if v <= lim:
            return round(dist, 4)
    return round(base + slope * (v - 500.0), 4)


def iec60664_limits_mm(
    voltage_v: float,
    *,
    grade: str = "basic",
    pollution_degree: int = 2,
    material_group: str = "IIIa",
) -> dict[str, Any]:
    """Compute IEC 60664-1 air clearance and surface creepage limits (mm).

    Parameters
    ----------
    voltage_v:
        Working RMS / DC voltage (V).
    grade:
        Insulation grade: ``"functional"``, ``"basic"``, ``"supplementary"``,
        ``"reinforced"``, or ``"double"``.
    pollution_degree:
        Pollution degree 1, 2, or 3.
    material_group:
        CTI material group: ``"I"``, ``"II"``, ``"III"``, ``"IIIa"``, or ``"IIIb"``.
    """
    v = abs(float(voltage_v))
    g_norm = str(grade).strip().lower()
    if g_norm not in ("functional", "basic", "supplementary", "reinforced", "double"):
        raise ValueError(f"Unsupported insulation grade: {grade!r}")
    pd = int(pollution_degree)
    if pd not in (1, 2, 3):
        raise ValueError(f"pollution_degree must be 1, 2, or 3, got {pollution_degree!r}")
    mg_key = str(material_group).strip().upper()
    if mg_key not in _MG_INDEX:
        raise ValueError(f"Unsupported material_group: {material_group!r}")
    mg_idx = _MG_INDEX[mg_key]

    is_reinforced = g_norm in ("reinforced", "double")
    creep_mult = 2.0 if is_reinforced else 1.0

    if v <= 0.0:
        clr = 0.0
        cpg = 0.0
    else:
        clr_table = _IEC_F2_REINFORCED if is_reinforced else _IEC_F2_BASIC
        clr = max(_interp_1d(v, clr_table), _PD_MIN_CLR_MM[pd])

        if pd == 1:
            base_cpg = _interp_1d(v, _IEC_F4_PD1)
        elif pd == 2:
            base_cpg = _interp_mg(v, _IEC_F4_PD2, mg_idx)
        else:
            base_cpg = _interp_mg(v, _IEC_F4_PD3, mg_idx)

        cpg = max(base_cpg * creep_mult, clr)

    return {
        "voltage_v": v,
        "grade": g_norm,
        "pollution_degree": pd,
        "material_group": material_group,
        "clearance_mm": round(clr, 4),
        "creepage_mm": round(cpg, 4),
        "min_slot_width_mm": _PD_MIN_SLOT_MM[pd],
    }


def _classify_slots(
    raw_slots: Sequence[Any],
    min_slot_width_mm: float = 1.0,
) -> tuple[list[Polygon], list[Polygon]]:
    """Split milled slots into effective (>= min_slot_width_mm) and ignored thin slots."""
    eff: list[Polygon] = []
    thin: list[Polygon] = []
    seen: set[tuple[tuple[float, float], ...]] = set()

    for raw in raw_slots:
        if isinstance(raw, Polygon):
            poly = raw.buffer(0)
        else:
            pts = [(round(float(p[0]), 4), round(float(p[1]), 4)) for p in raw]
            if len(pts) < 3:
                continue
            key = tuple(pts)
            if key in seen:
                continue
            seen.add(key)
            poly = Polygon(pts).buffer(0)
        if poly.is_empty or poly.area <= 1e-8:
            continue
        mrr = poly.minimum_rotated_rectangle
        coords = list(mrr.exterior.coords)
        if len(coords) < 5:
            continue
        edges = sorted(math.dist(coords[i], coords[i + 1]) for i in range(4))
        if edges[0] >= min_slot_width_mm - 1e-6:
            eff.append(poly)
        else:
            thin.append(poly)
    return eff, thin


def _fill_tiny_holes(geom: Any, max_hole_area: float) -> Any:
    """Fill tiny interior pinholes created when closing narrow bent outline slots."""
    if geom is None or geom.is_empty:
        return geom
    polys: list[Any] = []
    for part in getattr(geom, "geoms", [geom]):
        if part.geom_type != "Polygon" or part.is_empty:
            continue
        kept = [r for r in part.interiors if Polygon(r).area > max_hole_area]
        polys.append(Polygon(part.exterior, kept).buffer(0))
    return unary_union(polys).buffer(0) if polys else geom


def _max_inscribed_width_mm(poly: Any, upper_mm: float, iters: int = 18) -> float:
    """Return approximate maximum inscribed circle diameter (mm) inside ``poly``."""
    lo, hi = 0.0, max(0.0, float(upper_mm) * 0.5)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        if mid <= 1e-6 or not poly.buffer(-mid, quad_segs=12).is_empty:
            lo = mid
        else:
            hi = mid
    return 2.0 * lo


def _extract_embedded_slot_record(
    sp: Any,
    closed_boundary: Any,
    min_slot_width_mm: float,
    *,
    effective_for_creepage: bool,
    width_upper_mm: float,
) -> dict[str, Any]:
    """Measure width, unfolded length, depth, and bbox for one embedded outline slot."""
    max_w = _max_inscribed_width_mm(sp, width_upper_mm)
    mouth_geom = sp.boundary.intersection(closed_boundary.buffer(1e-3))
    mouth_parts = [g for g in getattr(mouth_geom, "geoms", [mouth_geom]) if getattr(g, "length", 0.0) > 0.05]
    mouth_len = float(mouth_geom.length)
    mouth_w = 0.0
    if mouth_parts:
        # Chord length between mouth endpoints matches true slot mouth width cleanly
        m_widths = []
        for g in mouth_parts:
            if g.geom_type == "LineString" and len(g.coords) >= 2:
                m_widths.append(math.dist(g.coords[0], g.coords[-1]))
            else:
                m_widths.append(float(g.length))
        mouth_w = min(m_widths)
    if 0.05 < mouth_w <= max_w + 0.02:
        width_mm = mouth_w
    else:
        width_mm = max_w
    max_depth = max(
        (Point(x, y).distance(closed_boundary) for x, y in sp.exterior.coords),
        default=0.0,
    )
    wall_len = max(0.0, float(sp.boundary.length) - mouth_len)
    unfolded_len = max(max_depth, 0.5 * max(0.0, wall_len - width_mm))
    rec: dict[str, Any] = {
        "width_mm": round(width_mm, 4),
        "max_width_mm": round(max_w, 4),
        "length_mm": round(unfolded_len, 4),
        "max_depth_mm": round(max_depth, 4),
        "area_mm2": round(float(sp.area), 4),
        "bbox": [round(float(v), 4) for v in sp.bounds],
        "effective_for_creepage": effective_for_creepage,
    }
    if not effective_for_creepage:
        rec["reason"] = (
            f"embedded slot width {width_mm:.4f} mm < min_slot_width_mm {min_slot_width_mm:.4f} mm"
        )
    return rec


def _detect_embedded_outline_slots(
    board_poly: Any,
    min_slot_width_mm: float = 1.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Any], Any]:
    """Detect milled slots/notches carved directly into the board outline polygon.

    Uses morphological closing at ``r = (min_slot_width_mm - 1e-3) / 2`` so any
    carved groove narrower than ``min_slot_width_mm`` (straight, L-shaped, Z-shaped,
    or angled) is identified and bridged ONLY in the returned ``iec_board_poly``,
    preventing illegal creepage credit across sub-minimum slots without altering
    wider ``>= min_slot_width_mm`` slots or unrelated concave corners.

    Returns ``(all_embedded_slots, sub_min_slots, sub_min_polys, iec_board_poly)``.
    """
    if board_poly is None or board_poly.is_empty or min_slot_width_mm <= 1e-3:
        return [], [], [], board_poly

    r_sub = max(0.0, (float(min_slot_width_mm) - 1e-3) * 0.5)
    if r_sub <= 1e-4:
        return [], [], [], board_poly

    # Use mitre join (join_style=2, mitre_limit=1.5) so flat slot mouths close flush
    # with the board edge instead of leaving a circular dip inside the outline.
    closed = (
        board_poly.buffer(r_sub, quad_segs=16, join_style=2, mitre_limit=1.5)
        .buffer(-r_sub, quad_segs=16, join_style=2, mitre_limit=1.5)
        .buffer(0)
    )
    closed = _fill_tiny_holes(closed, 0.5 * (min_slot_width_mm ** 2))
    closed_b = closed.boundary
    diff = closed.difference(board_poly).buffer(0)

    min_area = 0.25 * (min_slot_width_mm ** 2)
    min_depth = 0.5 * float(min_slot_width_mm)

    sub_min_polys: list[Any] = []
    sub_min_records: list[dict[str, Any]] = []
    all_records: list[dict[str, Any]] = []

    for sp in getattr(diff, "geoms", [diff]):
        if sp.geom_type != "Polygon" or sp.is_empty or sp.area < min_area:
            continue
        max_depth = max(
            (Point(x, y).distance(closed_b) for x, y in sp.exterior.coords),
            default=0.0,
        )
        if max_depth < min_depth:
            continue
        rec = _extract_embedded_slot_record(
            sp,
            closed_b,
            min_slot_width_mm,
            effective_for_creepage=False,
            width_upper_mm=min_slot_width_mm * 1.5,
        )
        # Safety check: if a carved groove somehow exceeds min_slot_width_mm at
        # both mouth and narrowest section, do not illegally bridge it.
        if rec["width_mm"] >= min_slot_width_mm - 1e-4 and rec["max_width_mm"] >= min_slot_width_mm - 1e-4:
            rec["effective_for_creepage"] = True
            rec.pop("reason", None)
            all_records.append(rec)
            continue
        sub_min_polys.append(sp)
        sub_min_records.append(rec)
        all_records.append(rec)

    iec_board_poly = (
        unary_union([board_poly, *sub_min_polys]).buffer(0)
        if sub_min_polys
        else board_poly
    )

    # Probe wider elongated carved slots (>= min_slot_width_mm) for reporting only.
    r_eff = min(2.5, max(float(min_slot_width_mm) * 1.5, 1.5))
    if r_eff > r_sub + 0.05:
        closed_eff = (
            iec_board_poly.buffer(r_eff, quad_segs=16, join_style=2, mitre_limit=1.5)
            .buffer(-r_eff, quad_segs=16, join_style=2, mitre_limit=1.5)
            .buffer(0)
        )
        closed_eff = _fill_tiny_holes(closed_eff, 0.5 * ((2.0 * r_eff) ** 2))
        closed_eff_b = closed_eff.boundary
        diff_eff = closed_eff.difference(iec_board_poly).buffer(0)
        for sp in getattr(diff_eff, "geoms", [diff_eff]):
            if sp.geom_type != "Polygon" or sp.is_empty or sp.area < max(0.5, min_slot_width_mm ** 2):
                continue
            max_depth = max(
                (Point(x, y).distance(closed_eff_b) for x, y in sp.exterior.coords),
                default=0.0,
            )
            if max_depth < max(1.0, 1.2 * min_slot_width_mm):
                continue
            rec = _extract_embedded_slot_record(
                sp,
                closed_eff_b,
                min_slot_width_mm,
                effective_for_creepage=True,
                width_upper_mm=2.0 * r_eff * 1.5,
            )
            if rec["width_mm"] >= min_slot_width_mm - 1e-4 and rec["max_depth_mm"] >= max(1.0, 1.2 * rec["width_mm"]):
                all_records.append(rec)

    all_records.sort(key=lambda r: (r["bbox"][0], r["bbox"][1]))
    sub_min_records.sort(key=lambda r: (r["bbox"][0], r["bbox"][1]))
    return all_records, sub_min_records, sub_min_polys, iec_board_poly


def _extract_reflex_vertices(
    eff_slots: list[Polygon],
    surface: Any,
    obst: Any,
) -> list[tuple[float, float]]:
    """Collect turning-point candidate vertices (reflex outline + convex hole/slot corners)."""
    verts: list[tuple[float, float]] = []
    eps = 0.002

    def _add_ring_reflex(ring_coords: Sequence[tuple[float, float]], *, check_surface: bool) -> None:
        pts = [(float(x), float(y)) for x, y in list(ring_coords)[:-1]]
        n = len(pts)
        if n < 3:
            return
        for i in range(n):
            px, py = pts[(i - 1) % n]
            cx, cy = pts[i]
            nx, ny = pts[(i + 1) % n]
            # Material lies to the LEFT of CCW exterior / CW interior directed edges;
            # negative cross product marks a reflex (taut-string turning) corner.
            cross = (cx - px) * (ny - cy) - (cy - py) * (nx - cx)
            if cross >= -1e-7:
                continue
            pt = Point(cx, cy)
            if check_surface and surface is not None:
                if not surface.contains(pt):
                    continue
            elif obst is not None and obst.contains(pt):
                continue
            verts.append((cx, cy))

    for s in eff_slots:
        expanded = s.buffer(eps, quad_segs=1, join_style=2)
        for part in getattr(expanded, "geoms", [expanded]):
            if part.geom_type != "Polygon" or part.is_empty:
                continue
            # Slot exterior is CW relative to surrounding copper material
            po = orient(part, sign=-1.0)
            _add_ring_reflex(po.exterior.coords, check_surface=(surface is not None))

    if surface is not None and not surface.is_empty:
        inset = surface.buffer(-eps, quad_segs=1, join_style=2)
        for part in getattr(inset, "geoms", [inset]):
            if part.geom_type != "Polygon" or part.is_empty:
                continue
            po = orient(part, sign=1.0)
            _add_ring_reflex(po.exterior.coords, check_surface=True)
            for ring in po.interiors:
                _add_ring_reflex(ring.coords, check_surface=True)

    uniq: list[tuple[float, float]] = []
    for v in verts:
        if all(math.hypot(v[0] - u[0], v[1] - u[1]) > 1e-3 for u in uniq):
            uniq.append(v)
    return uniq


def _build_visibility_context(
    eff_slots: list[Polygon],
    outline: list[tuple[float, float]] | None,
    *,
    board_poly: Any = None,
) -> tuple[Any, Any, list[tuple[float, float]]]:
    """Return ``(obst_union, surface_tol, obstacle_vertices)`` for visibility routing."""
    obst = unary_union(eff_slots) if eff_slots else None
    if board_poly is None and outline and len(outline) >= 3:
        board_poly = Polygon(outline).buffer(0)

    surface = None
    surface_tol = None
    if board_poly is not None and not board_poly.is_empty:
        surface = board_poly.difference(obst) if obst is not None else board_poly
        surface_tol = surface.buffer(1e-3)

    uniq = _extract_reflex_vertices(eff_slots, surface, obst)
    return obst, surface_tol, uniq


class _VisibilityGraph:
    """Cached visibility graph + APSP matrix for fast exact surface creepage."""

    def __init__(
        self,
        eff_slots: list[Polygon],
        board_poly: Any = None,
        outline: list[tuple[float, float]] | None = None,
    ) -> None:
        self.obst = unary_union(eff_slots) if eff_slots else None
        if board_poly is None and outline and len(outline) >= 3:
            board_poly = Polygon(outline).buffer(0)
        self.board_poly = board_poly

        self.surface = None
        self.surface_tol = None
        if board_poly is not None and not board_poly.is_empty:
            self.surface = board_poly.difference(self.obst) if self.obst is not None else board_poly
            self.surface_tol = self.surface.buffer(1e-3)

        self.is_convex = False
        if (
            self.obst is None
            and self.surface is not None
            and self.surface.geom_type == "Polygon"
            and not self.surface.interiors
        ):
            ch_area = float(self.surface.convex_hull.area)
            if ch_area > 0.0 and float(self.surface.area) >= ch_area - 1e-6 * max(1.0, ch_area):
                self.is_convex = True

        self.obst_prep = prep(self.obst) if (self.obst is not None and not self.is_convex) else None
        self.surface_tol_prep = (
            prep(self.surface_tol) if (self.surface_tol is not None and not self.is_convex) else None
        )

        self.verts: list[tuple[float, float]] = (
            [] if self.is_convex else _extract_reflex_vertices(eff_slots, self.surface, self.obst)
        )
        self._apsp_ready = False
        self._adj: list[list[tuple[int, float]]] = []
        self._dist_mat: list[list[float]] = []
        self._next_mat: list[list[int]] = []
        self._pt_vis_cache: dict[tuple[float, float], list[tuple[int, float]]] = {}
        self._geom_vis_cache: dict[Any, list[tuple[int, float, tuple[float, float]]]] = {}
        self._geom_dist_cache: dict[Any, tuple[list[float], list[tuple[int, tuple[float, float]] | None]]] = {}

    def is_visible(self, p: tuple[float, float], q: tuple[float, float]) -> bool:
        if self.is_convex or (self.obst is None and self.surface_tol is None):
            return True
        if math.hypot(p[0] - q[0], p[1] - q[1]) <= 1e-9:
            return True
        ln = LineString([p, q])
        if self.obst_prep is not None and self.obst_prep.intersects(ln):
            if ln.crosses(self.obst) or ln.within(self.obst):
                return False
            if ln.intersection(self.obst).length > 1e-5:
                return False
        if self.surface_tol_prep is not None and not self.surface_tol_prep.covers(ln):
            return False
        return True

    def _ensure_apsp(self) -> None:
        if self._apsp_ready:
            return
        verts = self.verts
        nv = len(verts)
        adj: list[list[tuple[int, float]]] = [[] for _ in range(nv)]
        for i in range(nv):
            pi = verts[i]
            for j in range(i + 1, nv):
                pj = verts[j]
                if self.is_visible(pi, pj):
                    d = math.dist(pi, pj)
                    adj[i].append((j, d))
                    adj[j].append((i, d))

        inf = float("inf")
        dist_mat: list[list[float]] = []
        next_mat: list[list[int]] = []
        for s in range(nv):
            dist = [inf] * nv
            nxt = [-1] * nv
            dist[s] = 0.0
            nxt[s] = s
            pq: list[tuple[float, int]] = [(0.0, s)]
            while pq:
                d, u = heapq.heappop(pq)
                if d > dist[u]:
                    continue
                for v, w in adj[u]:
                    nd = d + w
                    if nd < dist[v]:
                        dist[v] = nd
                        nxt[v] = v if u == s else nxt[u]
                        heapq.heappush(pq, (nd, v))
            dist_mat.append(dist)
            next_mat.append(nxt)

        self._adj = adj
        self._dist_mat = dist_mat
        self._next_mat = next_mat
        self._apsp_ready = True

    def _vis_from_point(self, p: tuple[float, float]) -> list[tuple[int, float]]:
        key = (round(p[0], 6), round(p[1], 6))
        cached = self._pt_vis_cache.get(key)
        if cached is not None:
            return cached
        res: list[tuple[int, float]] = []
        for idx, v in enumerate(self.verts):
            if self.is_visible(p, v):
                res.append((idx, math.dist(p, v)))
        self._pt_vis_cache[key] = res
        return res

    def _vis_for_geom(
        self,
        key: Any,
        geom: Any,
        extra_pt: tuple[float, float],
    ) -> list[tuple[int, float, tuple[float, float]]]:
        if key is not None:
            cached = self._geom_vis_cache.get(key)
            if cached is not None:
                return cached
        best: dict[int, tuple[float, tuple[float, float]]] = {}
        samples = [extra_pt] + _sample_boundary(geom, 24)
        for pt in samples:
            for v_idx, d in self._vis_from_point(pt):
                prev = best.get(v_idx)
                if prev is None or d < prev[0]:
                    best[v_idx] = (d, pt)
        out = [(v_idx, d, pt) for v_idx, (d, pt) in best.items()]
        if key is not None:
            self._geom_vis_cache[key] = out
        return out

    def _source_dists(
        self,
        key: Any,
        geom: Any,
        extra_pt: tuple[float, float],
    ) -> tuple[list[float], list[tuple[int, tuple[float, float]] | None]]:
        if key is not None:
            cached = self._geom_dist_cache.get(key)
            if cached is not None:
                return cached
        self._ensure_apsp()
        nv = len(self.verts)
        inf = float("inf")
        dist_vec = [inf] * nv
        src_vec: list[tuple[int, tuple[float, float]] | None] = [None] * nv
        vis_h = self._vis_for_geom(key, geom, extra_pt)
        dmat = self._dist_mat
        for u, du, p_h in vis_h:
            row = dmat[u]
            for v in range(nv):
                cand = du + row[v]
                if cand < dist_vec[v]:
                    dist_vec[v] = cand
                    src_vec[v] = (u, p_h)
        out = (dist_vec, src_vec)
        if key is not None:
            self._geom_dist_cache[key] = out
        return out

    def _reconstruct_path(
        self,
        p_h: tuple[float, float],
        u: int,
        v: int,
        p_l: tuple[float, float],
    ) -> list[tuple[float, float]]:
        path = [p_h]
        cur = u
        path.append(self.verts[cur])
        nxt_row = self._next_mat
        steps = 0
        limit = len(self.verts) + 2
        while cur != v and steps < limit:
            nxt = nxt_row[cur][v]
            if nxt < 0 or nxt == cur:
                break
            cur = nxt
            path.append(self.verts[cur])
            steps += 1
        path.append(p_l)
        return path

    def point_distance(self, pa: tuple[float, float], pb: tuple[float, float]) -> tuple[float, list[tuple[float, float]]]:
        if math.dist(pa, pb) <= 1e-9:
            return 0.0, [pa, pb]
        if self.is_visible(pa, pb):
            return math.dist(pa, pb), [pa, pb]
        self._ensure_apsp()
        vis_a = self._vis_from_point(pa)
        vis_b = self._vis_from_point(pb)
        best_d = float("inf")
        best_pair: tuple[int, int] | None = None
        dmat = self._dist_mat
        for u, du in vis_a:
            row = dmat[u]
            for v, dv in vis_b:
                cand = du + row[v] + dv
                if cand < best_d:
                    best_d = cand
                    best_pair = (u, v)
        if best_pair is None:
            return float("inf"), []
        return best_d, self._reconstruct_path(pa, best_pair[0], best_pair[1], pb)

    def geom_distance(
        self,
        ga: Any,
        gb: Any,
        *,
        key_a: Any = None,
        key_b: Any = None,
        known_clr: float | None = None,
        need_path: bool = True,
    ) -> tuple[float, list[tuple[float, float]]]:
        if self.is_convex or (self.obst is None and self.surface_tol is None):
            d = float(ga.distance(gb)) if known_clr is None else known_clr
            if not need_path:
                return d, []
            pa, pb = nearest_points(ga, gb)
            return d, [(float(pa.x), float(pa.y)), (float(pb.x), float(pb.y))]

        pa, pb = nearest_points(ga, gb)
        pt_a = (float(pa.x), float(pa.y))
        pt_b = (float(pb.x), float(pb.y))
        straight = math.dist(pt_a, pt_b)
        if straight <= 1e-9:
            return 0.0, [pt_a, pt_b]
        if self.is_visible(pt_a, pt_b):
            return straight, [pt_a, pt_b]

        dist_vec, src_vec = self._source_dists(key_a, ga, pt_a)
        vis_l = self._vis_for_geom(key_b, gb, pt_b)
        best_d = float("inf")
        best_v = -1
        best_pl: tuple[float, float] = pt_b
        for v, dv, p_l in vis_l:
            cand = dist_vec[v] + dv
            if cand < best_d:
                best_d = cand
                best_v = v
                best_pl = p_l
        if best_v < 0 or src_vec[best_v] is None:
            return float("inf"), []
        if not need_path:
            return best_d, []
        u, p_h = src_vec[best_v]
        return best_d, self._reconstruct_path(p_h, u, best_v, best_pl)


def _is_visible(
    p: tuple[float, float],
    q: tuple[float, float],
    obst: Any,
    surface_tol: Any,
) -> bool:
    if math.hypot(p[0] - q[0], p[1] - q[1]) <= 1e-9:
        return True
    ln = LineString([p, q])
    if obst is not None:
        if ln.crosses(obst) or ln.within(obst):
            return False
        if ln.intersection(obst).length > 1e-5:
            return False
    if surface_tol is not None:
        if not surface_tol.covers(ln):
            return False
    return True


def _dijkstra_vis(
    starts: list[tuple[float, float]],
    goals: list[tuple[float, float]],
    verts: list[tuple[float, float]],
    obst: Any,
    surface_tol: Any,
) -> tuple[float, list[tuple[float, float]]]:
    """Multi-source, multi-target shortest visibility-graph path."""
    nodes = starts + verts + goals
    na = len(starts)
    nv = len(verts)
    n_total = len(nodes)

    best: dict[int, tuple[float, int | None]] = {i: (0.0, None) for i in range(na)}
    pq: list[tuple[float, int]] = [(0.0, i) for i in range(na)]
    done: set[int] = set()

    while pq:
        d, i = heapq.heappop(pq)
        if i in done:
            continue
        done.add(i)
        if i >= na + nv:
            path = [nodes[i]]
            cur = i
            while best[cur][1] is not None:
                cur = best[cur][1]
                path.append(nodes[cur])
            return d, path[::-1]
        pi = nodes[i]
        for j in range(na, n_total):
            if j in done:
                continue
            nd = d + math.dist(pi, nodes[j])
            if j in best and nd >= best[j][0]:
                continue
            if _is_visible(pi, nodes[j], obst, surface_tol):
                best[j] = (nd, i)
                heapq.heappush(pq, (nd, j))

    return float("inf"), []


def creepage_distance_mm(
    pt_a: tuple[float, float],
    pt_b: tuple[float, float],
    slots: list[list[tuple[float, float]]],
    *,
    outline: list[tuple[float, float]] | None = None,
    min_slot_width_mm: float = 1.0,
) -> float:
    """Compute shortest surface creepage path length (mm) around milled slots.

    Routes strictly over board surface (staying outside effective slots whose
    narrowest width >= ``min_slot_width_mm`` and inside ``outline`` if provided)
    using a cached visibility graph and Dijkstra shortest paths. Narrow slots
    carved directly into ``outline`` (< ``min_slot_width_mm``) are bridged so
    they do not grant illegal creepage credit.
    """
    pa = (float(pt_a[0]), float(pt_a[1]))
    pb = (float(pt_b[0]), float(pt_b[1]))
    if math.dist(pa, pb) <= 1e-9:
        return 0.0

    eff_slots, _thin = _classify_slots(slots or [], min_slot_width_mm=min_slot_width_mm)
    raw_board_poly = Polygon(outline).buffer(0) if outline and len(outline) >= 3 else None
    if raw_board_poly is not None and not raw_board_poly.is_empty:
        _all_emb, _sub_emb, _sub_polys, iec_board_poly = _detect_embedded_outline_slots(
            raw_board_poly, min_slot_width_mm=min_slot_width_mm
        )
    else:
        iec_board_poly = None

    vg = _VisibilityGraph(eff_slots, board_poly=iec_board_poly)
    dist, _path = vg.point_distance(pa, pb)
    return dist


def _sample_boundary(geom: Any, n_samples: int = 24) -> list[tuple[float, float]]:
    boundary = geom.boundary
    if boundary.is_empty:
        c = geom.centroid
        return [(float(c.x), float(c.y))]
    if boundary.geom_type == "Point":
        return [(float(boundary.x), float(boundary.y))]
    return [
        (float(pt.x), float(pt.y))
        for pt in (
            boundary.interpolate(i / n_samples, normalized=True)
            for i in range(n_samples)
        )
    ]


def _creepage_between_geoms(
    ga: Any,
    gb: Any,
    obst: Any,
    surface_tol: Any,
    verts: list[tuple[float, float]],
) -> tuple[float, list[tuple[float, float]]]:
    """Shortest surface creepage distance and path between two copper geometries."""
    pa, pb = nearest_points(ga, gb)
    pt_a = (float(pa.x), float(pa.y))
    pt_b = (float(pb.x), float(pb.y))
    straight = math.dist(pt_a, pt_b)
    if straight <= 1e-9:
        return 0.0, [pt_a, pt_b]

    if _is_visible(pt_a, pt_b, obst, surface_tol):
        return straight, [pt_a, pt_b]

    starts = [pt_a] + _sample_boundary(ga, 24)
    goals = [pt_b] + _sample_boundary(gb, 24)
    return _dijkstra_vis(starts, goals, verts, obst, surface_tol)


def check_hv_isolation(
    board: dict[str, Any],
    route: dict[str, Any] | None,
    *,
    hv_nets: dict[str, float],
    lv_nets: set[str] | None = None,
    grade: str = "basic",
    slots: list[Any] | None = None,
    placements: dict[str, Any] | None = None,
    pollution_degree: int = 2,
    material_group: str = "IIIa",
    floating_groups: Sequence[Sequence[str]] | None = None,
    dedupe_pairs: bool | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """Audit high-voltage isolation across outer layers (creepage + clearance) and inner layers.

    Parameters
    ----------
    board:
        Board dictionary (``board.json`` schema).
    route:
        Optional route dictionary (``scenario.json`` schema).
    hv_nets:
        Mapping ``{net_name: voltage_v}`` of high-voltage nets and their potentials.
    lv_nets:
        Optional explicit set of low-voltage nets. When ``None``, every named net
        not in ``hv_nets`` is treated as low-voltage.
    grade:
        IEC 60664-1 insulation grade (``"basic"``, ``"reinforced"``, etc.).
    slots:
        Optional additional milled slot polygons to combine with ``board["cutouts"]``
        and ``route["cutouts"]``.
    placements:
        Optional component placement overrides.
    pollution_degree:
        IEC 60664-1 pollution degree (1, 2, or 3; default 2).
    material_group:
        IEC 60664-1 CTI material group (default ``"IIIa"`` for standard FR-4).
    floating_groups:
        Optional groups of nets sharing a local floating reference (e.g. a switching
        node with its own bootstrap and high-side gate-drive rails). Pairs whose nets
        both belong to the same group are exempt from inter-domain checks while all
        other cross-domain pairs remain fully audited.
    dedupe_pairs:
        When ``True``, collapse ``violations`` to the worst deficit per
        ``(sorted(net_a, net_b), layer, kind)`` pair (preserving ``raw_violation_count``).
        When ``None`` (default), auto-deduplicates on unconfigured multi-ground / HV
        fallback runs or when raw violations exceed 250.
    verbose:
        When ``True``, always emit all raw primitive-pair violations without deduplication.

    Returns
    -------
    dict
        ``{"ok": bool, "min_creepage_mm": float | None, "min_clearance_mm": float | None, "violations": [...]}``
        plus diagnostic metadata.
    """
    rt = unwrap_route(route)
    objs = [o for o in collect_copper(board, rt, placements=placements) if o["net"]]

    layers = board_layers(board)
    outer_layers = {"TOP", "BOT"}
    if layers:
        outer_layers = {layers[0], layers[-1]}
    inner_layers = [lay for lay in layers if lay not in outer_layers]

    fg_sets: list[frozenset[str]] = []
    for grp in floating_groups or ():
        cleaned = frozenset(str(n).strip() for n in grp if str(n).strip())
        if len(cleaned) >= 2:
            fg_sets.append(cleaned)
    suppressed_floating_pairs = 0

    def _same_floating_domain(na: str, nb: str) -> bool:
        if not fg_sets or na == nb:
            return False
        return any(na in g and nb in g for g in fg_sets)

    hv_set = set(hv_nets.keys())
    hv_objs = [o for o in objs if o["net"] in hv_set]
    unconfigured_lv_fallback = lv_nets is None
    if lv_nets is not None:
        lv_set = set(lv_nets) - hv_set
        lv_objs = [o for o in objs if o["net"] in lv_set]
    else:
        lv_objs = [o for o in objs if o["net"] not in hv_set]

    all_named_nets = sorted({o["net"] for o in objs if o["net"]})
    gnd_plane_nets = [n for n in all_named_nets if is_gnd_plane_net(n)]
    lv_gnd_nets = [n for n in gnd_plane_nets if n not in hv_set]
    implicit_lv_nets = [n for n in all_named_nets if n not in hv_set]

    max_hv = max((abs(float(v)) for v in hv_nets.values()), default=0.0)
    ref_lim = iec60664_limits_mm(
        max_hv,
        grade=grade,
        pollution_degree=pollution_degree,
        material_group=material_group,
    )
    min_slot_w = ref_lim["min_slot_width_mm"]

    raw_slots = (
        list(board.get("cutouts", []))
        + list(rt.get("cutouts", []))
        + list(slots or [])
    )
    eff_slots, thin_slots = _classify_slots(raw_slots, min_slot_width_mm=min_slot_w)
    outline = [(float(p[0]), float(p[1])) for p in board.get("outline", [])] or None
    raw_board_poly = Polygon(outline).buffer(0) if outline and len(outline) >= 3 else None
    if raw_board_poly is not None and not raw_board_poly.is_empty:
        embedded_slots, sub_min_slots, _sub_polys, iec_board_poly = _detect_embedded_outline_slots(
            raw_board_poly, min_slot_width_mm=min_slot_w
        )
    else:
        embedded_slots, sub_min_slots, iec_board_poly = [], [], None

    vg = _VisibilityGraph(eff_slots, board_poly=iec_board_poly)
    raw_vg = _VisibilityGraph(eff_slots, board_poly=raw_board_poly) if sub_min_slots else None
    has_cpg_barrier = bool(eff_slots) or (not vg.is_convex and vg.surface_tol is not None)

    violations: list[dict[str, Any]] = []
    min_creepage: float | None = None
    min_raw_creepage: float | None = None
    min_clearance: float | None = None
    min_layout_clearance: float | None = None
    min_cpg_pair: tuple[dict[str, Any], dict[str, Any], float] | None = None

    def _upd_clr(val: float, *, same_component: bool = False) -> None:
        nonlocal min_clearance, min_layout_clearance
        if min_clearance is None or val < min_clearance:
            min_clearance = val
        if not same_component and (min_layout_clearance is None or val < min_layout_clearance):
            min_layout_clearance = val

    def _upd_cpg(val: float, ha: dict[str, Any] | None = None, hb: dict[str, Any] | None = None) -> None:
        nonlocal min_creepage, min_cpg_pair
        if min_creepage is None or val < min_creepage:
            min_creepage = val
            if ha is not None and hb is not None:
                min_cpg_pair = (ha, hb, val)

    # Precompute per-net IEC limits once
    hv_net_limits: dict[str, tuple[float, float, float]] = {}
    for hn, vv in hv_nets.items():
        v_h = abs(float(vv))
        v_iso = v_h if v_h > 0.0 else max_hv
        lim = iec60664_limits_mm(
            v_iso,
            grade=grade,
            pollution_degree=pollution_degree,
            material_group=material_group,
        )
        hv_net_limits[hn] = (v_iso, lim["clearance_mm"], lim["creepage_mm"])

    # ---- 1. Outer layers: HV <-> LV (STRtree-pruned air clearance + cached visibility creepage) ----
    for lay in sorted(outer_layers):
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        l_lay = [o for o in lv_objs if lay in o["layers"]]
        if not h_lay or not l_lay:
            continue

        l_geoms = [o["g"] for o in l_lay]
        l_tree = STRtree(l_geoms)
        matched_any = False

        for h in h_lay:
            v_iso, req_clr, req_cpg = hv_net_limits[h["net"]]
            search_d = max(req_clr, req_cpg + 2.0)
            cand_idxs = l_tree.query(h["g"], predicate="dwithin", distance=search_d)
            if len(cand_idxs) == 0:
                continue
            filtered_idxs = []
            for raw_idx in cand_idxs:
                if _same_floating_domain(h["net"], l_lay[int(raw_idx)]["net"]):
                    suppressed_floating_pairs += 1
                    continue
                filtered_idxs.append(int(raw_idx))
            if not filtered_idxs:
                continue
            matched_any = True
            cand_geoms = [l_geoms[idx] for idx in filtered_idxs]
            dists = _shp_distance(h["g"], cand_geoms)
            h_key = ("h", lay, id(h))

            # Batch-test direct visibility in C for concave/slotted surfaces
            cpg_vis_mask: list[bool] | None = None
            cpg_lines: Any = None
            if has_cpg_barrier and vg.obst is None and vg.surface_tol is not None:
                cpg_lines = _shp_shortest_line(h["g"], cand_geoms)
                cpg_vis_mask = _shp_covers(vg.surface_tol, cpg_lines).tolist()

            for k, raw_idx in enumerate(filtered_idxs):
                l_obj = l_lay[raw_idx]
                clr_d = float(dists[k])
                same_comp = _is_same_component_pair(h, l_obj)
                _upd_clr(clr_d, same_component=same_comp)

                if clr_d < req_clr - 1e-6:
                    violations.append(
                        {
                            "kind": "AIR_CLEARANCE",
                            "layer": lay,
                            "net_a": h["net"],
                            "net_b": l_obj["net"],
                            "id_a": h["id"],
                            "id_b": l_obj["id"],
                            "voltage_v": v_iso,
                            "measured_mm": round(clr_d, 4),
                            "required_mm": req_clr,
                            "same_component": same_comp,
                        }
                    )

                if has_cpg_barrier and clr_d < req_cpg + 2.0:
                    if cpg_vis_mask is not None and cpg_vis_mask[k]:
                        cpg_d = clr_d
                        ln = cpg_lines[k]
                        path = [(float(ln.coords[0][0]), float(ln.coords[0][1])), (float(ln.coords[-1][0]), float(ln.coords[-1][1]))] if cpg_d < req_cpg - 1e-6 else []
                    else:
                        l_key = ("l", lay, id(l_obj))
                        cpg_d, path = vg.geom_distance(
                            h["g"],
                            l_obj["g"],
                            key_a=h_key,
                            key_b=l_key,
                            known_clr=clr_d,
                            need_path=True,
                        )
                else:
                    cpg_d, path = clr_d, []

                _upd_cpg(cpg_d, h, l_obj)
                if cpg_d < req_cpg - 1e-6:
                    violations.append(
                        {
                            "kind": "SURFACE_CREEPAGE",
                            "layer": lay,
                            "net_a": h["net"],
                            "net_b": l_obj["net"],
                            "id_a": h["id"],
                            "id_b": l_obj["id"],
                            "voltage_v": v_iso,
                            "measured_mm": round(cpg_d, 4),
                            "required_mm": req_cpg,
                            "same_component": same_comp,
                            "path": [[round(p[0], 3), round(p[1], 3)] for p in path],
                        }
                    )

        # If no pair fell within search_d, still report exact global minimum clearance/creepage.
        if not matched_any:
            for h in h_lay:
                if fg_sets:
                    eff_l = [lo for lo in l_lay if not _same_floating_domain(h["net"], lo["net"])]
                    if not eff_l:
                        continue
                    l_obj = min(eff_l, key=lambda lo: float(h["g"].distance(lo["g"])))
                else:
                    nearest_idx = int(l_tree.nearest(h["g"]))
                    l_obj = l_lay[nearest_idx]
                clr_d = float(h["g"].distance(l_obj["g"]))
                same_comp = _is_same_component_pair(h, l_obj)
                _upd_clr(clr_d, same_component=same_comp)
                _upd_cpg(clr_d, h, l_obj)

        # Ensure min_layout_clearance is populated even when only same-comp pairs were within search_d.
        if min_layout_clearance is None:
            for h in h_lay:
                n_idx = int(l_tree.nearest(h["g"]))
                l_obj = l_lay[n_idx]
                if not _same_floating_domain(h["net"], l_obj["net"]) and not _is_same_component_pair(h, l_obj):
                    _upd_clr(float(h["g"].distance(l_obj["g"])), same_component=False)
            if min_layout_clearance is None:
                for h in h_lay:
                    for l_obj in l_lay:
                        if not _same_floating_domain(h["net"], l_obj["net"]) and not _is_same_component_pair(h, l_obj):
                            _upd_clr(float(h["g"].distance(l_obj["g"])), same_component=False)

    # ---- 2. Outer layers: HV <-> different-potential HV (IPC-2221B functional) ----
    for lay in sorted(outer_layers):
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        if len(h_lay) < 2:
            continue
        h_geoms = [o["g"] for o in h_lay]
        h_tree = STRtree(h_geoms)
        max_v_lay = max(abs(float(hv_nets[o["net"]])) for o in h_lay)
        min_v_lay = min(abs(float(hv_nets[o["net"]])) for o in h_lay)
        max_req_lay = ipc2221_clearance_mm(max_v_lay - min_v_lay, internal=False, coated=False)
        search_d = max_req_lay + 2.0

        for i, h1 in enumerate(h_lay):
            v1 = abs(float(hv_nets[h1["net"]]))
            cand_idxs = h_tree.query(h1["g"], predicate="dwithin", distance=search_d)
            cand_j = [int(idx) for idx in cand_idxs if int(idx) > i and h_lay[int(idx)]["net"] != h1["net"]]
            if not cand_j:
                continue
            dists = _shp_distance(h1["g"], [h_geoms[j] for j in cand_j])
            k1 = ("h", lay, id(h1))
            for k, j in enumerate(cand_j):
                h2 = h_lay[j]
                if _same_floating_domain(h1["net"], h2["net"]):
                    suppressed_floating_pairs += 1
                    continue
                dv = abs(v1 - abs(float(hv_nets[h2["net"]])))
                if dv <= 0.0:
                    continue
                same_comp = _is_same_component_pair(h1, h2)
                req = ipc2221_clearance_mm(dv, internal=False, coated=False)
                clr_d = float(dists[k])
                _upd_clr(clr_d, same_component=same_comp)
                if has_cpg_barrier and clr_d < req + 2.0:
                    cpg_d, path = vg.geom_distance(
                        h1["g"],
                        h2["g"],
                        key_a=k1,
                        key_b=("h", lay, id(h2)),
                        known_clr=clr_d,
                        need_path=True,
                    )
                else:
                    cpg_d, path = clr_d, []
                _upd_cpg(cpg_d, h1, h2)
                if cpg_d < req - 1e-6:
                    violations.append(
                        {
                            "kind": "HV_DOMAIN_CREEPAGE",
                            "layer": lay,
                            "net_a": h1["net"],
                            "net_b": h2["net"],
                            "id_a": h1["id"],
                            "id_b": h2["id"],
                            "voltage_v": dv,
                            "measured_mm": round(cpg_d, 4),
                            "required_mm": req,
                            "same_component": same_comp,
                            "path": [[round(p[0], 3), round(p[1], 3)] for p in path],
                        }
                    )

    # ---- 3. Inner layers: IPC-2221B internal clearance (HV <-> LV and HV <-> HV) ----
    for lay in inner_layers:
        h_lay = [o for o in hv_objs if lay in o["layers"]]
        l_lay = [o for o in lv_objs if lay in o["layers"]]

        if h_lay and l_lay:
            l_geoms = [o["g"] for o in l_lay]
            l_tree = STRtree(l_geoms)
            matched_inner = False
            for h in h_lay:
                v_iso = hv_net_limits[h["net"]][0]
                req_int = ipc2221_clearance_mm(v_iso, internal=True)
                cand_idxs = l_tree.query(h["g"], predicate="dwithin", distance=req_int + 1.0)
                if len(cand_idxs) == 0:
                    continue
                filtered_in = []
                for raw_idx in cand_idxs:
                    if _same_floating_domain(h["net"], l_lay[int(raw_idx)]["net"]):
                        suppressed_floating_pairs += 1
                        continue
                    filtered_in.append(int(raw_idx))
                if not filtered_in:
                    continue
                matched_inner = True
                dists = _shp_distance(h["g"], [l_geoms[idx] for idx in filtered_in])
                for k, raw_idx in enumerate(filtered_in):
                    l_obj = l_lay[raw_idx]
                    same_comp = _is_same_component_pair(h, l_obj)
                    d = float(dists[k])
                    _upd_clr(d, same_component=same_comp)
                    if d < req_int - 1e-6:
                        violations.append(
                            {
                                "kind": "INNER_CLEARANCE",
                                "layer": lay,
                                "net_a": h["net"],
                                "net_b": l_obj["net"],
                                "id_a": h["id"],
                                "id_b": l_obj["id"],
                                "voltage_v": v_iso,
                                "measured_mm": round(d, 4),
                                "required_mm": req_int,
                                "same_component": same_comp,
                            }
                        )
            if not matched_inner:
                for h in h_lay:
                    if fg_sets:
                        eff_l = [lo for lo in l_lay if not _same_floating_domain(h["net"], lo["net"])]
                        if not eff_l:
                            continue
                        l_obj = min(eff_l, key=lambda lo: float(h["g"].distance(lo["g"])))
                    else:
                        l_obj = l_lay[int(l_tree.nearest(h["g"]))]
                    _upd_clr(
                        float(h["g"].distance(l_obj["g"])),
                        same_component=_is_same_component_pair(h, l_obj),
                    )

        if len(h_lay) >= 2:
            h_geoms = [o["g"] for o in h_lay]
            h_tree = STRtree(h_geoms)
            max_v_in = max(abs(float(hv_nets[o["net"]])) for o in h_lay)
            min_v_in = min(abs(float(hv_nets[o["net"]])) for o in h_lay)
            search_in = ipc2221_clearance_mm(max_v_in - min_v_in, internal=True) + 1.0
            for i, h1 in enumerate(h_lay):
                v1 = abs(float(hv_nets[h1["net"]]))
                cand_idxs = h_tree.query(h1["g"], predicate="dwithin", distance=search_in)
                cand_j = [int(idx) for idx in cand_idxs if int(idx) > i and h_lay[int(idx)]["net"] != h1["net"]]
                if not cand_j:
                    continue
                dists = _shp_distance(h1["g"], [h_geoms[j] for j in cand_j])
                for k, j in enumerate(cand_j):
                    h2 = h_lay[j]
                    if _same_floating_domain(h1["net"], h2["net"]):
                        suppressed_floating_pairs += 1
                        continue
                    dv = abs(v1 - abs(float(hv_nets[h2["net"]])))
                    if dv <= 0.0:
                        continue
                    same_comp = _is_same_component_pair(h1, h2)
                    req_int = ipc2221_clearance_mm(dv, internal=True)
                    d = float(dists[k])
                    _upd_clr(d, same_component=same_comp)
                    if d < req_int - 1e-6:
                        violations.append(
                            {
                                "kind": "INNER_HV_CLEARANCE",
                                "layer": lay,
                                "net_a": h1["net"],
                                "net_b": h2["net"],
                                "id_a": h1["id"],
                                "id_b": h2["id"],
                                "voltage_v": dv,
                                "measured_mm": round(d, 4),
                                "required_mm": req_int,
                                "same_component": same_comp,
                            }
                        )

    if raw_vg is not None and min_cpg_pair is not None:
        raw_d, _raw_path = raw_vg.geom_distance(
            min_cpg_pair[0]["g"],
            min_cpg_pair[1]["g"],
            key_a=("raw", id(min_cpg_pair[0])),
            key_b=("raw", id(min_cpg_pair[1])),
            need_path=False,
        )
        min_raw_creepage = raw_d
    else:
        min_raw_creepage = min_creepage

    violations.sort(key=lambda v: (v["measured_mm"] - v["required_mm"], v["layer"], v["net_a"]))
    raw_violation_count = len(violations)
    fixed_same_comp_cnt = sum(1 for v in violations if v.get("same_component"))
    layout_intro_cnt = raw_violation_count - fixed_same_comp_cnt

    hv_arch, arch_findings = _audit_hv_architecture(
        board,
        rt,
        layers=layers,
        outer_layers=outer_layers,
        hv_set=hv_set,
        outline=outline,
        placements=placements,
    )

    emit_lv_warning = unconfigured_lv_fallback and (
        len(gnd_plane_nets) >= 2
        or (bool(hv_set) and bool(lv_gnd_nets) and max_hv >= 150.0)
    )
    if emit_lv_warning:
        arch_findings.append(
            {
                "code": "UNCONFIGURED_LV_NETS_FALLBACK",
                "severity": "warning",
                "detail": (
                    f"lv_nets was not specified; {len(implicit_lv_nets)} non-HV net(s) "
                    f"(including ground/reference net(s) {lv_gnd_nets or gnd_plane_nets}) were "
                    "implicitly treated as SELV LV. Provide explicit --hv-config hv_nets/lv_nets "
                    "(and optional floating_groups for local bootstrap/high-side gate-drive rails) "
                    "for accurate multi-domain isolation checking."
                ),
                "ground_nets": gnd_plane_nets,
                "implicit_lv_net_count": len(implicit_lv_nets),
            }
        )

    if sub_min_slots:
        widths = sorted({s["width_mm"] for s in sub_min_slots})
        arch_findings.append(
            {
                "code": "SUB_MIN_OUTLINE_SLOT",
                "severity": "warning",
                "detail": (
                    f"{len(sub_min_slots)} embedded outline milled slot(s) narrower than "
                    f"IEC 60664-1 PD{pollution_degree} min_slot_width_mm={min_slot_w:.2f} mm "
                    f"(widths={widths} mm); bridged for bare-FR4 effective creepage calculation."
                ),
                "slots": sub_min_slots,
            }
        )

    best_by_pair: dict[tuple[tuple[str, str], str, str], dict[str, Any]] = {}
    count_by_pair: dict[tuple[tuple[str, str], str, str], int] = {}
    for v in violations:
        pk = (tuple(sorted((v["net_a"], v["net_b"]))), v["layer"], v["kind"])
        count_by_pair[pk] = count_by_pair.get(pk, 0) + 1
        if pk not in best_by_pair or (v["measured_mm"] - v["required_mm"]) < (
            best_by_pair[pk]["measured_mm"] - best_by_pair[pk]["required_mm"]
        ):
            best_by_pair[pk] = v
    grouped_violation_count = len(best_by_pair)
    do_dedupe = (not verbose) and (
        dedupe_pairs is True
        or (dedupe_pairs is None and (emit_lv_warning or raw_violation_count > 250))
    )
    if do_dedupe:
        violations_out = [
            {
                **v,
                "pair_violation_count": count_by_pair[
                    (tuple(sorted((v["net_a"], v["net_b"]))), v["layer"], v["kind"])
                ],
            }
            for v in best_by_pair.values()
        ]
        violations_out.sort(key=lambda v: (v["measured_mm"] - v["required_mm"], v["layer"], v["net_a"]))
    else:
        violations_out = violations

    return {
        "ok": raw_violation_count == 0,
        "grade": ref_lim["grade"],
        "pollution_degree": pollution_degree,
        "material_group": material_group,
        "min_slot_width_mm": min_slot_w,
        "effective_slots": len(eff_slots),
        "ignored_thin_slots": len(thin_slots) + len(sub_min_slots),
        "embedded_outline_slots": embedded_slots,
        "sub_min_width_slots": sub_min_slots,
        "min_creepage_mm": (
            None
            if min_creepage is None
            else (float("inf") if math.isinf(min_creepage) else round(min_creepage, 4))
        ),
        "raw_min_creepage_mm": (
            None
            if min_raw_creepage is None
            else (float("inf") if math.isinf(min_raw_creepage) else round(min_raw_creepage, 4))
        ),
        "min_clearance_mm": (
            None if min_clearance is None else round(min_clearance, 4)
        ),
        "min_layout_clearance_mm": (
            None if min_layout_clearance is None else round(min_layout_clearance, 4)
        ),
        "layout_introduced_count": layout_intro_cnt,
        "fixed_same_component_count": fixed_same_comp_cnt,
        "raw_violation_count": raw_violation_count,
        "grouped_violation_count": grouped_violation_count,
        "violations_deduped": do_dedupe,
        "floating_groups_applied": len(fg_sets),
        "suppressed_floating_pair_count": suppressed_floating_pairs,
        "violations": violations_out,
        "hv_architecture": hv_arch,
        "architecture_findings": arch_findings,
    }
