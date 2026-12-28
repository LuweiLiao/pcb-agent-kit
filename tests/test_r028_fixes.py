"""Synthetic unit and CLI tests for power-rail +/- diff guards, non-parallel dual-via separation, and stackup 90-ohm / asymmetric inner-layer guidance."""
from __future__ import annotations

import json
import math
from pathlib import Path

from pcbtwin.checks.diff_pair import _pair_candidates, auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.checks.stackup import (
    audit_stackup,
    calc_diff_microstrip_zdiff,
    calc_diff_stripline_zdiff,
    calc_stripline_z0,
)
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.6,
    layer: str = "TOP",
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "hole": 0.0,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "rect",
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _rect_4l_board(comps: dict | None = None, tracks: list | None = None, vias: list | None = None, regions: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": dict(comps or {}),
        "tracks": list(tracks or []),
        "arcs": [],
        "vias": list(vias or []),
        "regions": list(regions or []),
    }


def test_power_rail_plus_minus_excluded_and_series_cascade_blocked() -> None:
    power_pairs = [
        ("VIN+", "VIN-"),
        ("VOUT+", "VOUT-"),
        ("VBAT+", "VBAT-"),
        ("VBUS+", "VBUS-"),
        ("VCC+", "VCC-"),
        ("VDD+", "VDD-"),
        ("PWR+", "PWR-"),
        ("AVDD+", "AVDD-"),
    ]
    signal_pairs = [
        ("D+", "D-"),
        ("DP", "DN"),
        ("USB+", "USB-"),
        ("IN+1", "IN-1"),
        ("CAN+", "CAN-"),
        ("D+CH", "D-CH"),
    ]
    # Direct _pair_candidates guard
    for p, _n in power_pairs:
        assert _pair_candidates(p) == [], f"Power rail {p} should yield no candidates"
    # Full board with power rails wired through matched series divider resistors onto anonymous nets
    comps = {
        "R10": {
            "pkg": "R0603",
            "value": "100k",
            "pads": [_pad("1", "VIN+", -5.0, 5.0), _pad("2", "$9N1001", -3.0, 5.0)],
        },
        "R11": {
            "pkg": "R0603",
            "value": "100k",
            "pads": [_pad("1", "VIN-", -5.0, 3.0), _pad("2", "$9N1002", -3.0, 3.0)],
        },
        "R12": {
            "pkg": "R0603",
            "value": "10k",
            "pads": [_pad("1", "VOUT+", 5.0, 5.0), _pad("2", "$9N2001", 7.0, 5.0)],
        },
        "R15": {
            "pkg": "R0603",
            "value": "10k",
            "pads": [_pad("1", "VOUT-", 5.0, 3.0), _pad("2", "$9N2002", 7.0, 3.0)],
        },
        # Matched series resistors on a GENUINE signal pair MUST still cascade
        "R20": {
            "pkg": "R0402",
            "value": "22R",
            "pads": [_pad("1", "USB+", -5.0, -5.0), _pad("2", "$9N3001", -3.0, -5.0)],
        },
        "R21": {
            "pkg": "R0402",
            "value": "22R",
            "pads": [_pad("1", "USB-", -5.0, -6.0), _pad("2", "$9N3002", -3.0, -6.0)],
        },
    }
    all_nets = [n for pair in power_pairs + signal_pairs for n in pair]
    all_nets += ["$9N1001", "$9N1002", "$9N2001", "$9N2002", "$9N3001", "$9N3002"]
    detected = set(auto_detect_diff_pairs(all_nets, comps=comps))
    for p, n in power_pairs:
        assert (p, n) not in detected and (n, p) not in detected
    assert ("$9N1001", "$9N1002") not in detected and ("$9N1002", "$9N1001") not in detected
    assert ("$9N2001", "$9N2002") not in detected and ("$9N2002", "$9N2001") not in detected
    for p, n in signal_pairs:
        assert (p, n) in detected, f"Genuine signal pair ({p}, {n}) should be detected"
    assert ("$9N3001", "$9N3002") in detected

    # End-to-end check_diff_pairs skips VIN+/VIN- and cascaded divider nets
    tracks = [
        {"id": "tp", "layer": "TOP", "net": "VIN+", "w": 0.4, "pts": [[-10.0, 5.0], [-5.0, 5.0]]},
        {"id": "tn", "layer": "TOP", "net": "VIN-", "w": 0.4, "pts": [[-10.0, 3.0], [-5.0, 3.0]]},
        {"id": "tdp", "layer": "TOP", "net": "$9N1001", "w": 0.2, "pts": [[-3.0, 5.0], [0.0, 5.0]]},
        {"id": "tdn", "layer": "TOP", "net": "$9N1002", "w": 0.2, "pts": [[-3.0, 3.0], [0.0, 3.0]]},
        {"id": "ts1", "layer": "TOP", "net": "D+", "w": 0.2, "pts": [[-10.0, -2.0], [5.0, -2.0]]},
        {"id": "ts2", "layer": "TOP", "net": "D-", "w": 0.2, "pts": [[-10.0, -2.4], [5.0, -2.4]]},
    ]
    rep = check_diff_pairs(_rect_4l_board(comps=comps, tracks=tracks), None, auto=True)
    pair_names = {p["pair"] for p in rep["pairs"]}
    assert pair_names == {"D+/D-"}


def test_asymmetric_dual_via_ignores_distinct_bridge_vs_launch_but_catches_parallel_pair() -> None:
    # 1. Dual-face connector bridge via (y=0.55) and separate launch via (y=0.00) on same TOP stub
    #    connecting to TWO DISCONNECTED L3 branches -> NOT a parallel redundant dual-via cluster.
    b_bridge = _rect_4l_board(
        comps={
            "J10": {
                "pkg": "CONN-DUAL",
                "pads": [
                    _pad("A7", "SIG_N", 0.0, 2.5, 0.35, 0.9),
                    _pad("B7", "SIG_N", 1.0, 2.5, 0.35, 0.9),
                ],
            }
        },
        tracks=[
            # TOP stub descends from A7 past bridge via (0.0, 0.55) to launch via (0.0, 0.0)
            {"id": "t_stub_a", "layer": "TOP", "net": "SIG_N", "w": 0.2, "pts": [[0.0, 2.5], [0.0, 0.0]]},
            {"id": "t_stub_b", "layer": "TOP", "net": "SIG_N", "w": 0.2, "pts": [[1.0, 2.5], [1.0, 0.55]]},
            # L3 branch 1: isolated B7 <-> A7 bridge
            {"id": "t_br", "layer": "L3", "net": "SIG_N", "w": 0.2, "pts": [[1.0, 0.55], [0.0, 0.55]]},
            # L3 branch 2: main launch trace (disconnected from bridge on L3)
            {"id": "t_ln", "layer": "L3", "net": "SIG_N", "w": 0.2, "pts": [[0.0, 0.0], [-4.0, 0.0]]},
        ],
        vias=[
            {"id": "v_b", "net": "SIG_N", "x": 1.0, "y": 0.55, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "BOT"},
            {"id": "v_br", "net": "SIG_N", "x": 0.0, "y": 0.55, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "BOT"},
            {"id": "v_ln", "net": "SIG_N", "x": 0.0, "y": 0.0, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "BOT"},
        ],
    )
    res_br = scan_craft_defects(b_bridge, None)
    assert res_br["summary"].get("ASYMMETRIC_DUAL_VIA", 0) == 0

    # 2. Genuine parallel redundant dual-via cluster (connected on BOTH TOP and L3) -> MUST still flag!
    b_parallel = _rect_4l_board(
        tracks=[
            {"id": "t_top", "layer": "TOP", "net": "PWR_NET", "w": 0.4, "pts": [[-4.0, 0.0], [0.0, 0.0], [0.0, 0.50]]},
            {"id": "t_l3", "layer": "L3", "net": "PWR_NET", "w": 0.4, "pts": [[0.0, 0.50], [0.0, 0.0], [4.0, 0.0]]},
        ],
        vias=[
            {"id": "v1", "net": "PWR_NET", "x": 0.0, "y": 0.0, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "BOT"},
            {"id": "v2", "net": "PWR_NET", "x": 0.0, "y": 0.50, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "BOT"},
        ],
    )
    res_par = scan_craft_defects(b_parallel, None)
    assert res_par["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1

    # 3. Same geometry as (1) except with DIFFERENT blind/buried spans -> NOT clustered
    b_diff_span = _rect_4l_board(
        tracks=[
            {"id": "t_top", "layer": "TOP", "net": "SIG_B", "w": 0.2, "pts": [[-4.0, 0.0], [0.0, 0.0], [0.0, 0.50]]},
            {"id": "t_l2", "layer": "L2", "net": "SIG_B", "w": 0.2, "pts": [[0.0, 0.0], [4.0, 0.0]]},
            {"id": "t_l3", "layer": "L3", "net": "SIG_B", "w": 0.2, "pts": [[0.0, 0.50], [4.0, 0.50]]},
        ],
        vias=[
            {"id": "v1", "net": "SIG_B", "x": 0.0, "y": 0.0, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "L2"},
            {"id": "v2", "net": "SIG_B", "x": 0.0, "y": 0.50, "d": 0.4, "h": 0.2, "l1": "TOP", "l2": "L3"},
        ],
    )
    res_span = scan_craft_defects(b_diff_span, None)
    assert not any(f["kind"] == "ASYMMETRIC_DUAL_VIA" and f["severity"] == "MED" for f in res_span["findings"])


def test_stackup_guidance_reports_90ohm_diff_and_asymmetric_inner_notice(tmp_path: Path) -> None:
    asym_4l = {
        "source": "synthetic_asym_4l",
        "format": "json",
        "copper_layer_count": 4,
        "total_thickness_mm": 1.586,
        "impedance_profiles": [],
        "layers": [
            {"index": 1, "name": "TOP", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"index": 2, "name": "PP1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.21, "dk": 4.2},
            {"index": 3, "name": "L2", "kind": "copper", "copper_mm": 0.0152, "dielectric_mm": 0.0, "dk": None},
            {"index": 4, "name": "CORE", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 1.065, "dk": 4.2},
            {"index": 5, "name": "L3", "kind": "copper", "copper_mm": 0.0152, "dielectric_mm": 0.0, "dk": None},
            {"index": 6, "name": "PP2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.21, "dk": 4.2},
            {"index": 7, "name": "BOT", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
        ],
    }
    rep = audit_stackup(asym_4l)
    assert rep["ok"] is True
    assert rep["warning_count"] == 0
    g = rep["reference_impedance_guidance"]
    assert g is not None
    # Existing keys preserved
    assert "estimated_50ohm_width_mm" in g and "z0_at_widths_ohm" in g
    # Outer 90-ohm differential microstrip guidance
    out90 = g["outer_diff_90ohm_microstrip"]
    rec_out = out90["recommended_pair_mm"]
    assert rec_out is not None
    assert math.isclose(
        calc_diff_microstrip_zdiff(rec_out["width_mm"], rec_out["spacing_mm"], 0.21, 0.035, 4.2),
        90.0,
        abs_tol=0.5,
    )
    # Inner asymmetric stripline guidance
    assert g["is_asymmetric_inner_stackup"] is True
    inners = {row["layer"]: row for row in g["inner_layers"]}
    assert "L3" in inners
    l3 = inners["L3"]
    assert l3["is_asymmetric"] is True
    assert l3["asymmetry_ratio"] > 2.5
    assert math.isclose(
        calc_stripline_z0(l3["estimated_50ohm_width_mm"], 1.065, 0.21, 0.0152, 4.2),
        50.0,
        abs_tol=1.0,
    )
    rec_in = l3["diff_90ohm_stripline"]["recommended_pair_mm"]
    assert rec_in is not None
    assert math.isclose(
        calc_diff_stripline_zdiff(rec_in["width_mm"], rec_in["spacing_mm"], 1.065, 0.21, 0.0152, 4.2),
        90.0,
        abs_tol=1.0,
    )
    assert l3["zdiff_without_near_plane_est_ohm"] > rec_in["zdiff_ohm"] + 20.0
    notices = [f for f in rep["findings"] if f["code"] == "ASYMMETRIC_INNER_REFERENCE_NOTICE"]
    assert len(notices) == 1 and notices[0]["severity"] == "info"

    # CLI check exits 0 and emits guidance fields
    sp = tmp_path / "asym4l.json"
    op = tmp_path / "out.json"
    sp.write_text(json.dumps(asym_4l), encoding="utf-8")
    assert cli_main(["stackup-audit", str(sp), "-o", str(op)]) == 0
    cli_rep = json.loads(op.read_text(encoding="utf-8"))
    assert cli_rep["reference_impedance_guidance"]["is_asymmetric_inner_stackup"] is True

    # Negative guard: symmetric 4L stackup (core <= 2.5 * prepreg) MUST NOT emit asymmetric notice
    sym_4l = {
        **asym_4l,
        "total_thickness_mm": 0.92,
        "layers": [
            {"index": 1, "name": "TOP", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"index": 2, "name": "PP1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.20, "dk": 4.2},
            {"index": 3, "name": "L2", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0, "dk": None},
            {"index": 4, "name": "CORE", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.40, "dk": 4.2},
            {"index": 5, "name": "L3", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0, "dk": None},
            {"index": 6, "name": "PP2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.20, "dk": 4.2},
            {"index": 7, "name": "BOT", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
        ],
    }
    rep_sym = audit_stackup(sym_4l)
    assert rep_sym["reference_impedance_guidance"]["is_asymmetric_inner_stackup"] is False
    assert not any(f["code"] == "ASYMMETRIC_INNER_REFERENCE_NOTICE" for f in rep_sym["findings"])
