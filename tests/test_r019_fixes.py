"""Synthetic unit tests for small-passive nibbling via guard and HV isolation diagnostics."""
from __future__ import annotations

import math

from pcbtwin.checks.hv_creepage import check_hv_isolation
from pcbtwin.checks.net_audit import scan_craft_defects


def _smd_pad(pin: str, net: str, ax: float, ay: float, w: float, h: float, layer: str = "TOP") -> dict:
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


def test_small_passive_submerged_in_pour_flags_high_nibbling_via() -> None:
    """0402/0603 SMD pads submerged in a same-net copper pour must flag HIGH:NIBBLING_VIA,
    while large power/MOSFET tabs keep INFO:POWER_PAD_EDGE_VIA.
    """
    board = {
        "layers": ["TOP", "L2", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "comps": {
            "C_SMALL": {
                "pkg": "C0402",
                "x": -8.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    _smd_pad("1", "SIG1", -8.5, 0.0, 0.79, 0.54),
                    _smd_pad("2", "GND", -7.5, 0.0, 0.79, 0.54),
                ],
            },
            "R_0603": {
                "pkg": "R0603",
                "x": -2.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    _smd_pad("1", "SIG2", -2.8, 0.0, 0.80, 0.90),
                    _smd_pad("2", "GND", -1.2, 0.0, 0.80, 0.90),
                ],
            },
            "Q_PWR": {
                "pkg": "PWR_TAB",
                "x": 8.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    _smd_pad("1", "GND", 8.0, 0.0, 4.50, 1.75),
                ],
            },
            "Q_STRIP": {
                "pkg": "PWR_STRIP",
                "x": 8.0,
                "y": 8.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    # Narrow (<1.0 mm) yet large-area (>=2.0 mm^2) power strip tab submerged in pour -> INFO
                    _smd_pad("1", "GND", 8.0, 8.0, 3.00, 0.80),
                ],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [
            # Nibbling C_SMALL.2 (0402, 0.79x0.54, dc=0.39 mm) -> MUST be HIGH:NIBBLING_VIA
            {"id": "v_c0402", "net": "GND", "x": -7.11, "y": 0.0, "d": 0.40, "h": 0.20},
            # Nibbling R_0603.2 (0603, 0.80x0.90, dc=0.45 mm) -> MUST be HIGH:NIBBLING_VIA
            {"id": "v_r0603", "net": "GND", "x": -0.75, "y": 0.0, "d": 0.40, "h": 0.20},
            # Edge via on large power tab Q_PWR.1 (4.50x1.75 = 7.875 mm^2) -> MUST be INFO:POWER_PAD_EDGE_VIA
            {"id": "v_pwr", "net": "GND", "x": 10.20, "y": 0.0, "d": 0.50, "h": 0.25},
            # Edge via on narrow-but-large-area strip tab Q_STRIP.1 (3.00x0.80 = 2.40 mm^2) -> INFO:POWER_PAD_EDGE_VIA
            {"id": "v_strip", "net": "GND", "x": 9.45, "y": 8.0, "d": 0.50, "h": 0.25},
        ],
        "regions": [
            ["TOP", "GND", [[-15.0, -12.0], [15.0, -12.0], [15.0, 12.0], [-15.0, 12.0]], []],
            ["L2", "GND", [[-15.0, -12.0], [15.0, -12.0], [15.0, 12.0], [-15.0, 12.0]], []],
        ],
    }

    res = scan_craft_defects(board, None, skip_nets=[])
    nibs = {f["net"]: f for f in res["findings"] if f["kind"] == "NIBBLING_VIA"}
    nib_ids = {tuple(sorted(f["ids"])) for f in res["findings"] if f["kind"] == "NIBBLING_VIA"}
    pow_ids = {tuple(sorted(f["ids"])) for f in res["findings"] if f["kind"] == "POWER_PAD_EDGE_VIA"}

    assert nib_ids == {("C_SMALL.2", "v_c0402"), ("R_0603.2", "v_r0603")}
    assert all(f["severity"] == "HIGH" for f in res["findings"] if f["kind"] == "NIBBLING_VIA")
    assert pow_ids == {("Q_PWR.1", "v_pwr"), ("Q_STRIP.1", "v_strip")}
    assert all(f["severity"] == "INFO" for f in res["findings"] if f["kind"] == "POWER_PAD_EDGE_VIA")
    assert res["defect_summary"].get("NIBBLING_VIA") == 2
    assert "POWER_PAD_EDGE_VIA" not in res["defect_summary"]
    assert res["info_total"] == 2
    assert "GND" in nibs


def test_hv_same_component_tagging_and_cross_layer_architecture_audit() -> None:
    """Verify same-component fixed pin pairs are separated from layout-introduced HV violations,
    and cross-layer HV architecture flags outer HV flood, LV IC overlap, and weak thick-core coupling.
    """
    stackup = {
        "copper_layer_count": 6,
        "layers": [
            {"kind": "copper", "name": "Top", "copper_mm": 0.035},
            {"kind": "dielectric", "name": "D1", "dielectric_mm": 0.10, "dk": 4.2},
            {"kind": "copper", "name": "L2", "copper_mm": 0.015},
            {"kind": "dielectric", "name": "D2", "dielectric_mm": 0.55, "dk": 4.2},
            {"kind": "copper", "name": "L3", "copper_mm": 0.015},
            {"kind": "dielectric", "name": "D3", "dielectric_mm": 0.11, "dk": 4.2},
            {"kind": "copper", "name": "L4", "copper_mm": 0.015},
            {"kind": "dielectric", "name": "D4", "dielectric_mm": 0.55, "dk": 4.2},
            {"kind": "copper", "name": "L5", "copper_mm": 0.015},
            {"kind": "dielectric", "name": "D5", "dielectric_mm": 0.10, "dk": 4.2},
            {"kind": "copper", "name": "Bot", "copper_mm": 0.035},
        ],
    }

    outline = [[-25.0, -25.0], [25.0, -25.0], [25.0, 25.0], [-25.0, 25.0]]  # 2500 mm^2
    board_bad = {
        "layers": ["TOP", "L2", "L3", "L4", "L5", "BOT"],
        "outline": outline,
        "stackup": stackup,
        "comps": {
            # Fixed same-component adjacent pins: HV vs GND at 0.25 mm spacing
            "Q1": {
                "pkg": "PWR_FET",
                "side": "TOP",
                "x": -10.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    _smd_pad("1", "HV_BUS", -10.5, 0.0, 0.75, 1.0),
                    _smd_pad("2", "GND", -9.5, 0.0, 0.75, 1.0),
                ],
            },
            # Pure-LV control IC sitting directly over BOT/L5 HV flood
            "U_CTRL": {
                "pkg": "QFN-16",
                "side": "TOP",
                "x": 5.0,
                "y": 5.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "aoutline": [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]],
                "pads": [
                    _smd_pad("1", "SIG_A", 1.0, 1.0, 0.5, 0.5),
                    _smd_pad("2", "SIG_B", 2.0, 1.0, 0.5, 0.5),
                    _smd_pad("3", "LV_3V3", 3.0, 1.0, 0.5, 0.5),
                    _smd_pad("4", "GND", 4.0, 1.0, 0.5, 0.5),
                ],
            },
            # Free pad bucket must NOT count as same_component
            "_FREE_PADS": {
                "pkg": "FREE_PADS",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    _smd_pad("1", "HV_BUS", -15.0, -15.0, 1.0, 1.0),
                    _smd_pad("2", "GND", -13.6, -15.0, 1.0, 1.0),  # gap = 0.40 mm
                ],
            },
        },
        "tracks": [
            # Layout-introduced HV-to-LV proximity on TOP (gap = 0.20 mm)
            ["TOP", "HV_BUS", -10.5, 1.0, -10.5, 6.0, 0.20],
            ["TOP", "SIG_A", -10.1, 1.0, -10.1, 6.0, 0.20],
        ],
        "arcs": [],
        "vias": [],
        "regions": [
            # L4 GND plane paired against L5 HV flood across 0.55 mm thick core
            ["L4", "GND", [[-24.0, -24.0], [24.0, -24.0], [24.0, 24.0], [-24.0, 24.0]], []],
            # L5 + BOT flooded 78%+ with HV and 0% GND
            ["L5", "HV_BUS", [[-22.0, -22.0], [22.0, -22.0], [22.0, 22.0], [-22.0, 22.0]], []],
            ["BOT", "HV_BUS", [[-22.0, -22.0], [22.0, -22.0], [22.0, 22.0], [-22.0, 22.0]], []],
        ],
    }

    res_bad = check_hv_isolation(board_bad, None, hv_nets={"HV_BUS": 80.0}, grade="basic")
    assert res_bad["ok"] is False
    assert res_bad["fixed_same_component_count"] > 0
    assert res_bad["layout_introduced_count"] > 0
    assert res_bad["fixed_same_component_count"] + res_bad["layout_introduced_count"] == len(res_bad["violations"])
    assert all("same_component" in v for v in res_bad["violations"])
    # Q1.1 <-> Q1.2 must be tagged same_component=True
    q1_vs = [v for v in res_bad["violations"] if {v["id_a"], v["id_b"]} == {"Q1.1", "Q1.2"}]
    assert q1_vs and all(v["same_component"] is True for v in q1_vs)
    # _FREE_PADS.1 <-> _FREE_PADS.2 must be tagged same_component=False
    fp_vs = [v for v in res_bad["violations"] if {v["id_a"], v["id_b"]} == {"_FREE_PADS.1", "_FREE_PADS.2"}]
    assert fp_vs and all(v["same_component"] is False for v in fp_vs)
    # min_layout_clearance_mm tracks the 0.20 mm layout track pair, not fixed pins if pins were tighter
    assert math.isclose(res_bad["min_layout_clearance_mm"], 0.20, abs_tol=0.01)

    arch_bad = res_bad["hv_architecture"]
    assert math.isclose(arch_bad["outer_hv_flood_ratio"]["BOT"], 1936.0 / 2500.0, abs_tol=0.01)
    assert arch_bad["outer_gnd_ratio"]["BOT"] == 0.0
    assert any(r["ref"] == "U_CTRL" and r["layer"] == "BOT" and r["pure_lv"] and r["overlap_ratio"] >= 0.99 for r in arch_bad["lv_comp_over_hv_plane"])
    assert arch_bad["dominant_overlap_pair"] == "L4-L5"
    assert math.isclose(arch_bad["dominant_overlap_dielectric_mm"], 0.55, abs_tol=0.001)
    expected_cap_bad = (8.854187817e-12 * 4.2 * (1936.0 * 1e-6) / (0.55 * 1e-3)) * 1e12
    assert math.isclose(arch_bad["adjacent_hv_gnd_capacitance_pf"], expected_cap_bad, rel_tol=0.02)
    assert math.isclose(arch_bad["per_net_hv_gnd_coupling"]["HV_BUS"]["capacitance_pf"], expected_cap_bad, rel_tol=0.02)
    codes_bad = {f["code"] for f in res_bad["architecture_findings"]}
    assert {"OUTER_HV_FLOOD", "LV_COMP_OVER_HV_PLANE", "HV_GND_WEAK_COUPLING"}.issubset(codes_bad)

    # Good architecture: BOT shielded with GND, L5 is GND, localized HV busbar on BOT far from U_CTRL
    # paired against L5:GND across 0.10 mm thin prepreg!
    board_good = {
        **board_bad,
        "regions": [
            ["L4", "GND", [[-24.0, -24.0], [24.0, -24.0], [24.0, 24.0], [-24.0, 24.0]], []],
            ["L5", "GND", [[-24.0, -24.0], [24.0, -24.0], [24.0, 24.0], [-24.0, 24.0]], []],
            ["BOT", "GND", [[-24.0, -24.0], [24.0, -24.0], [24.0, 24.0], [-24.0, 24.0]], [[[-20.0, -20.0], [-5.0, -20.0], [-5.0, 0.0], [-20.0, 0.0]]]],
            ["BOT", "HV_BUS", [[-19.5, -19.5], [-5.5, -19.5], [-5.5, -0.5], [-19.5, -0.5]], []],
        ],
    }
    res_good = check_hv_isolation(board_good, None, hv_nets={"HV_BUS": 80.0}, grade="basic")
    arch_good = res_good["hv_architecture"]
    assert arch_good["outer_hv_flood_ratio"]["BOT"] < 0.15
    assert arch_good["outer_gnd_ratio"]["BOT"] > 0.70
    assert arch_good["dominant_overlap_pair"] == "L5-BOT"
    assert math.isclose(arch_good["dominant_overlap_dielectric_mm"], 0.10, abs_tol=0.001)
    assert res_good["architecture_findings"] == []
