"""Synthetic unit tests for holed regions, arcify diagnostics, thermal EP POFV,
plane stitching dual-via checks, diff-pair tuning trapezoids, and detour exemptions.

Strictly generic geometry — zero board-specific names, coordinates, or local paths.
"""
from __future__ import annotations

import pytest

from pcbtwin.checks.net_audit import scan_craft_defects, scan_detour_audit
from pcbtwin.craft._geom import extract_copper_objects, region_geom
from pcbtwin.craft.arcify import arcify_route
from pcbtwin.craft.padfix import padfix_route


def _base_4l_board(comps: dict | None = None, regions: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-12.0, -12.0], [12.0, -12.0], [12.0, 12.0], [-12.0, 12.0]],
        "comps": comps or {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": regions or [],
    }


# ---------------------------------------------------------------------------
# region_geom preserves holes + arcify sharp_reasons diagnostics
# ---------------------------------------------------------------------------


def test_region_geom_preserves_holes_and_unblocks_arcify_and_padfix() -> None:
    holed_pour = {
        "id": "pour_top",
        "net": "GND",
        "layer": "TOP",
        "pts": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "holes": [
            [[-6.0, -6.0], [6.0, -6.0], [6.0, 6.0], [-6.0, 6.0]],
            # Degenerate (<3 vertices) hole must be ignored safely
            [[0.0, 0.0], [1.0, 1.0]],
        ],
    }
    geom = region_geom(holed_pour)
    assert not geom.is_empty
    # Outer 20x20 = 400 minus inner 12x12 = 144 -> 256 mm^2
    assert geom.area == pytest.approx(256.0, abs=1e-3)

    board = _base_4l_board(
        comps={
            "U_A": {
                "pkg": "SOIC-8",
                "x": -3.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG_A",
                        "ax": -3.0,
                        "ay": 0.0,
                        "w": 0.8,
                        "h": 0.4,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            }
        }
    )
    route = {
        "tracks": [
            # Track runs cleanly inside the GND pour hole with a sharp 90-deg corner
            {
                "id": "t_sig",
                "net": "SIG_A",
                "layer": "TOP",
                "w": 0.18,
                "pts": [[-3.0, 0.0], [0.0, 0.0], [0.0, 3.0]],
            },
            # Locked diff-pair track with one corner
            {
                "id": "t_dp",
                "net": "PAIR_P",
                "layer": "BOT",
                "w": 0.15,
                "pts": [[-4.0, -2.0], [0.0, -2.0], [1.0, -1.0]],
            },
            {
                "id": "t_dn",
                "net": "PAIR_N",
                "layer": "BOT",
                "w": 0.15,
                "pts": [[-4.0, -2.4], [0.2, -2.4], [1.3, -1.3]],
            },
        ],
        "arcs": [],
        "vias": [],
        "regions": [holed_pour],
    }

    objs = extract_copper_objects(board, route)
    reg_objs = [o for o in objs if o[3] == "region" and o[4] == "pour_top"]
    assert len(reg_objs) == 1
    assert reg_objs[0][2].area == pytest.approx(256.0, abs=1e-3)

    r_arc, st = arcify_route(board, route, lock_diff_pairs=True)
    assert st["arcs_created"] >= 1
    assert st["remaining_conflicts"] == 0
    assert sum(st["sharp_reasons"].values()) == st["sharp_kept"]
    assert st["locked_diff_corners"] == 2
    assert st["skipped_reasons"].get("locked_diff") == 2
    assert len(r_arc["arcs"]) == st["arcs_created"]

    # When a track is completely blocked by a solid pour, diagnostics report conflict_shrunk.
    solid_route = {
        "tracks": [
            {
                "id": "t_blk",
                "net": "SIG_BLK",
                "layer": "TOP",
                "w": 0.18,
                "pts": [[2.0, 2.0], [5.0, 2.0], [5.0, 5.0]],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [
            {
                "id": "solid_gnd",
                "net": "GND",
                "layer": "TOP",
                "pts": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
            }
        ],
    }
    _, st_blk = arcify_route(board, solid_route)
    assert st_blk["arcs_created"] == 0
    assert st_blk["sharp_reasons"].get("conflict_shrunk", 0) == 1
    assert st_blk["top_conflict_obstacles"][0]["id"] == "solid_gnd"

    # Oblique pad exit inside the pour hole must be fixable by padfix (not falsely blocked).
    oblique_route = {
        "tracks": [
            {
                "id": "t_ob",
                "net": "SIG_A",
                "layer": "TOP",
                "w": 0.18,
                "pts": [[-3.0, 0.0], [-2.0, 1.0], [1.0, 1.0]],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [holed_pour],
    }
    _, st_pf = padfix_route(board, oblique_route)
    assert st_pf["fixed"] >= 1


# ---------------------------------------------------------------------------
# QFN/DFN/SON/LGA/QFP thermal EP POFV exemption (pin 0 / pin > N)
# ---------------------------------------------------------------------------


def test_pofv_exempts_compact_thermal_ic_ep_but_flags_signal_and_passive_pads() -> None:
    board = _base_4l_board(
        comps={
            "U_QFN": {
                "pkg": "QFN-16",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    # Standard 1.35x1.35 mm EP (area 1.8225 mm^2 < 2.0) pin "0" -> EXEMPT
                    {
                        "pin": "0",
                        "net": "GND",
                        "ax": 0.0,
                        "ay": 0.0,
                        "w": 1.35,
                        "h": 1.35,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    },
                    # Peripheral signal pin "1" -> MUST remain flagged
                    {
                        "pin": "1",
                        "net": "SIG_P1",
                        "ax": -1.4,
                        "ay": 0.0,
                        "w": 0.85,
                        "h": 0.30,
                        "layer": "TOP",
                        "shape": "oval",
                        "th": False,
                        "hole": 0.0,
                    },
                ],
            },
            "U_DFN": {
                "pkg": "DFN-8_EP",
                "x": 5.0,
                "y": 0.0,
                "pads": [
                    # Numbered EP pin "9" > 8 with min dim >= 1.2 -> EXEMPT
                    {
                        "pin": "9",
                        "net": "GND",
                        "ax": 5.0,
                        "ay": 0.0,
                        "w": 1.25,
                        "h": 1.25,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            },
            "C_DEC": {
                "pkg": "C0402",
                "x": -5.0,
                "y": 0.0,
                "pads": [
                    # 2-pin passive even with oversized pad -> MUST remain flagged
                    {
                        "pin": "2",
                        "net": "GND",
                        "ax": -5.0,
                        "ay": 0.0,
                        "w": 1.35,
                        "h": 1.35,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            },
        }
    )
    board["vias"] = [
        {"id": "v_ep0", "net": "GND", "x": -0.35, "y": -0.35, "d": 0.40, "h": 0.20},
        {"id": "v_ep9", "net": "GND", "x": 5.0, "y": 0.0, "d": 0.40, "h": 0.20},
        {"id": "v_sig", "net": "SIG_P1", "x": -1.4, "y": 0.0, "d": 0.30, "h": 0.15},
        {"id": "v_cap", "net": "GND", "x": -5.0, "y": 0.0, "d": 0.40, "h": 0.20},
    ]
    rep = scan_craft_defects(board, None, skip_nets=set())
    vips = sorted(f["ids"][1] for f in rep["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV")
    assert vips == ["C_DEC.2", "U_QFN.1"]


# ---------------------------------------------------------------------------
# ASYMMETRIC_DUAL_VIA Section 4b plane-stitching exemption
# ---------------------------------------------------------------------------


def test_asymmetric_dual_via_exempts_shared_gnd_plane_keeps_signal_and_4a() -> None:
    board = _base_4l_board(
        regions=[
            {
                "id": "gnd_l2",
                "net": "GND",
                "layer": "L2",
                "pts": [[-8.0, -8.0], [8.0, -8.0], [8.0, 8.0], [-8.0, 8.0]],
            },
            {
                "id": "gnd_bot",
                "net": "GND",
                "layer": "BOT",
                "pts": [[-8.0, -8.0], [8.0, -8.0], [8.0, 8.0], [-8.0, 8.0]],
            },
            # Small single-layer power island (10.5 mm^2) -> Section 4b MUST stay active
            {
                "id": "pwr_island",
                "net": "PWR_BUS",
                "layer": "TOP",
                "pts": [[2.0, 2.0], [5.5, 2.0], [5.5, 5.0], [2.0, 5.0]],
            },
        ]
    )
    board["vias"] = [
        # Two independent GND vias (< 0.75 mm apart) inside continuous L2+BOT GND planes
        {"id": "vg1", "net": "GND", "x": -3.0, "y": -3.0, "d": 0.40, "h": 0.20},
        {"id": "vg2", "net": "GND", "x": -3.0, "y": -2.4, "d": 0.40, "h": 0.20},
        # Non-GND power dual-via hang-off on single-layer 10.5 mm^2 island -> FLAGGED
        {"id": "vp1", "net": "PWR_BUS", "x": 3.0, "y": 3.0, "d": 0.40, "h": 0.20},
        {"id": "vp2", "net": "PWR_BUS", "x": 3.0, "y": 3.55, "d": 0.40, "h": 0.20},
        # Signal dual-via hang-off -> FLAGGED
        {"id": "vs1", "net": "SIG_X", "x": -6.0, "y": 4.0, "d": 0.40, "h": 0.20},
        {"id": "vs2", "net": "SIG_X", "x": -6.0, "y": 4.55, "d": 0.40, "h": 0.20},
    ]
    board["tracks"] = [
        {"id": "tg", "net": "GND", "layer": "TOP", "w": 0.20, "pts": [[-5.0, -3.0], [-3.0, -3.0]]},
        {"id": "tp", "net": "PWR_BUS", "layer": "TOP", "w": 0.20, "pts": [[1.0, 3.0], [3.0, 3.0]]},
        {"id": "ts", "net": "SIG_X", "layer": "TOP", "w": 0.18, "pts": [[-8.0, 4.0], [-6.0, 4.0]]},
    ]
    rep = scan_craft_defects(board, None, skip_nets=set())
    asym_nets = sorted(f["net"] for f in rep["findings"] if f["kind"] == "ASYMMETRIC_DUAL_VIA")
    assert asym_nets == ["PWR_BUS", "SIG_X"]

    # Section 4a partial connectivity on GND MUST still fire.
    board_4a = _base_4l_board()
    board_4a["vias"] = [
        {"id": "v_a1", "net": "GND", "x": 0.0, "y": 0.0, "d": 0.40, "h": 0.20},
        {"id": "v_a2", "net": "GND", "x": 0.5, "y": 0.0, "d": 0.40, "h": 0.20},
    ]
    board_4a["tracks"] = [
        {"id": "t_a1", "net": "GND", "layer": "TOP", "w": 0.20, "pts": [[-2.0, 0.0], [0.0, 0.0]]},
    ]
    rep_4a = scan_craft_defects(board_4a, None, skip_nets=set())
    assert any(
        f["kind"] == "ASYMMETRIC_DUAL_VIA" and f["severity"] == "HIGH"
        for f in rep_4a["findings"]
    )


# ---------------------------------------------------------------------------
# symmetric 45-deg diff-pair trapezoid exempts Z_KINK, keeps V_SPIKE
# ---------------------------------------------------------------------------


def test_diff_pair_trapezoid_exempts_z_kink_only_and_keeps_nondiff_and_vspike() -> None:
    board = _base_4l_board()
    board["tracks"] = [
        # Clean symmetric 45-deg tuning trapezoid on diff pair member (flat=1.00 mm, risers=0.311 mm)
        {
            "id": "t_dp",
            "net": "LINK_P",
            "layer": "TOP",
            "w": 0.18,
            "pts": [
                [-4.0, 0.0],
                [-2.0, 0.0],
                [-1.78, 0.22],
                [-0.78, 0.22],
                [-0.56, 0.0],
                [2.0, 0.0],
            ],
        },
        # Partner net so auto_detect_diff_pairs recognizes LINK_P/LINK_N
        {
            "id": "t_dn",
            "net": "LINK_N",
            "layer": "TOP",
            "w": 0.18,
            "pts": [[-4.0, -0.35], [2.0, -0.35]],
        },
        # Identical trapezoid bumping south right after a NE->E bend (0.40 mm) -> same-sign (-45,-45) V_SPIKE!
        {
            "id": "t_vsp",
            "net": "BUS_P",
            "layer": "BOT",
            "w": 0.18,
            "pts": [
                [-4.0, 4.0],
                [-3.0, 5.0],
                [-2.6, 5.0],
                [-2.38, 4.78],
                [-1.38, 4.78],
                [-1.16, 5.0],
                [1.0, 5.0],
            ],
        },
        {
            "id": "t_vsn",
            "net": "BUS_N",
            "layer": "BOT",
            "w": 0.18,
            "pts": [[-4.0, 3.6], [1.0, 3.6]],
        },
        # Non-diff short micro-zigzag (0.08 mm bridge) -> Z_KINK MUST fire!
        {
            "id": "t_nd",
            "net": "SINGLE_SIG",
            "layer": "TOP",
            "w": 0.15,
            "pts": [[0.0, -4.0], [1.0, -4.0], [1.057, -3.943], [2.0, -3.943]],
        },
        # Diff-pair trapezoid with too-short flat bridge (0.40 mm < 0.80 mm) -> Z_KINK MUST fire!
        {
            "id": "t_short",
            "net": "FAST_P",
            "layer": "TOP",
            "w": 0.18,
            "pts": [
                [-4.0, -7.0],
                [-2.0, -7.0],
                [-1.78, -6.78],
                [-1.38, -6.78],
                [-1.16, -7.0],
                [1.0, -7.0],
            ],
        },
        {
            "id": "t_short_n",
            "net": "FAST_N",
            "layer": "TOP",
            "w": 0.18,
            "pts": [[-4.0, -7.4], [1.0, -7.4]],
        },
    ]
    rep = scan_craft_defects(board, None)
    zk_nets = [f["net"] for f in rep["findings"] if f["kind"] == "Z_KINK"]
    vs_nets = [f["net"] for f in rep["findings"] if f["kind"] == "V_SPIKE"]
    assert "LINK_P" not in zk_nets
    assert "BUS_P" not in zk_nets
    assert "BUS_P" in vs_nets
    assert "SINGLE_SIG" in zk_nets
    assert "FAST_P" in zk_nets


# ---------------------------------------------------------------------------
# detour-audit connector pin bridge & local RC hop exemptions
# ---------------------------------------------------------------------------


def test_detour_audit_exempts_connector_pin_bridge_and_local_rc_hop_keeps_wrap() -> None:
    board = _base_4l_board(
        comps={
            "J_CONN": {
                "pkg": "TYPE-C-24P",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "B9",
                        "net": "VBUS",
                        "ax": -1.2,
                        "ay": 0.0,
                        "w": 0.35,
                        "h": 0.70,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": True,
                        "hole": 0.0,
                    },
                    {
                        "pin": "B4",
                        "net": "VBUS",
                        "ax": 1.2,
                        "ay": 0.0,
                        "w": 0.35,
                        "h": 0.70,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": True,
                        "hole": 0.0,
                    },
                ],
            },
            "R_DIV1": {
                "pkg": "R0402",
                "x": 4.0,
                "y": 2.0,
                "pads": [
                    {"pin": "1", "net": "SNS_NODE", "ax": 4.0, "ay": 2.0, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                    {"pin": "2", "net": "GND", "ax": 4.0, "ay": 0.5, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                ],
            },
            "R_PD": {
                "pkg": "R0402",
                "x": 4.0,
                "y": 1.0,
                "pads": [
                    {"pin": "1", "net": "SNS_NODE", "ax": 4.0, "ay": 1.0, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                    {"pin": "2", "net": "GND", "ax": 5.0, "ay": 1.0, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                ],
            },
            "C_FILT": {
                "pkg": "C0402",
                "x": 10.5,
                "y": 2.0,
                "pads": [
                    {"pin": "1", "net": "SNS_NODE", "ax": 10.5, "ay": 2.0, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                    {"pin": "2", "net": "GND", "ax": 10.5, "ay": 3.0, "w": 0.5, "h": 0.5, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                ],
            },
            "U_AMP": {
                "pkg": "SOT23-5",
                "x": 2.5,
                "y": 3.5,
                "pads": [
                    {"pin": "1", "net": "SNS_NODE", "ax": 2.5, "ay": 3.5, "w": 0.6, "h": 0.4, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                    {"pin": "2", "net": "WRAP_3V3", "ax": 0.0, "ay": -8.0, "w": 0.6, "h": 0.4, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                    {"pin": "3", "net": "WRAP_3V3", "ax": 8.0, "ay": -8.0, "w": 0.6, "h": 0.4, "layer": "TOP", "shape": "rect", "th": False, "hole": 0.0},
                ],
            },
        }
    )
    route = {
        "tracks": [
            # Symmetric same-component dual-row connector arch bridge (depth 2.4 mm,
            # chamfer on left, total 7.76 mm -> extra < 6.0 mm so U_TURN + PRETZEL are tested directly)
            {
                "id": "t_conn",
                "net": "VBUS",
                "layer": "L3",
                "w": 0.38,
                "pts": [
                    [-1.2, 0.0],
                    [-1.45, 0.25],
                    [-1.45, 2.5],
                    [-1.2, 2.75],
                    [0.95, 2.75],
                    [1.2, 2.5],
                    [1.2, 0.0],
                ],
            },
            # Low-ratio (<= 1.20) local RC divider hop: long straight passive leg keeps net
            # ratio <= 1.20 while a compact 1-reversal curved elbow trips raw PRETZEL.
            {
                "id": "t_rc1",
                "net": "SNS_NODE",
                "layer": "TOP",
                "w": 0.18,
                "pts": [[4.0, 2.0], [10.5, 2.0]],
            },
            {
                "id": "t_rc_pd",
                "net": "SNS_NODE",
                "layer": "TOP",
                "w": 0.18,
                "pts": [[4.0, 2.0], [4.0, 1.0]],
            },
            {
                "id": "t_rc2",
                "net": "SNS_NODE",
                "layer": "TOP",
                "w": 0.18,
                "pts": [
                    [4.0, 2.0],
                    [4.0, 1.5],
                    [3.5, 1.5],
                    [3.5, 3.0],
                    [3.0, 3.0],
                    [3.0, 3.5],
                    [2.5, 3.5],
                ],
            },
            # Genuine long wrap-around power detour -> MUST stay flagged!
            {
                "id": "t_wrap",
                "net": "WRAP_3V3",
                "layer": "L3",
                "w": 0.30,
                "pts": [
                    [0.0, -8.0],
                    [0.0, -11.0],
                    [10.0, -11.0],
                    [10.0, -5.0],
                    [8.0, -5.0],
                    [8.0, -8.0],
                ],
            },
        ],
        "vias": [],
        "arcs": [],
        "regions": [],
    }
    rep = scan_detour_audit(board, route)
    flagged = {r["net"]: r for r in rep["flagged"]}
    by_net = {r["net"]: r for r in rep["nets"]}
    assert "VBUS" not in flagged
    assert by_net["VBUS"].get("connector_pin_bridge_exempt") is True
    assert "SNS_NODE" not in flagged
    assert by_net["SNS_NODE"].get("local_rc_hop_exempt") is True
    assert "WRAP_3V3" in flagged
    assert "DETOUR_RATIO" in flagged["WRAP_3V3"]["reasons"]
