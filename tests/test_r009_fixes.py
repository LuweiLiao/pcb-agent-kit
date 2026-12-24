"""Synthetic unit tests for dict-via drill parsing, keepout-stranded vias, and thermal rings.

Zero board-specific identifiers, chip names, coordinates, or local paths.
"""
from __future__ import annotations

import pytest

from pcbtwin.checks._geom import iter_merged_primitives
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.craft._geom import extract_copper_objects
from pcbtwin.sync.adsync import _extract_primitives


def _thermal_ep_board(*, include_keepout: bool, ko_layer: str = "MULTI") -> dict:
    board: dict = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "U_DRV": {
                "pkg": "QFN-8_EP",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "9",
                        "net": "GND",
                        "ax": 0.0,
                        "ay": 0.0,
                        "w": 2.4,
                        "h": 2.4,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            }
        },
        "vias": [
            # Upper row reaches L2/L3/BOT solid GND planes
            {"id": "v_ok_1", "net": "GND", "x": -0.4, "y": 0.5, "d": 0.5, "drill": 0.25},
            {"id": "v_ok_2", "net": "GND", "x": 0.4, "y": 0.5, "d": 0.5, "drill": 0.25},
            # Lower row lands inside the keepout slit -> connected on TOP pad ONLY
            {"id": "v_str_1", "net": "GND", "x": -0.4, "y": -0.5, "d": 0.5, "drill": 0.25},
            {"id": "v_str_2", "net": "GND", "x": 0.4, "y": -0.5, "d": 0.5, "drill": 0.25},
        ],
        "regions": [
            {
                "id": "r_l2",
                "net": "GND",
                "layer": "L2",
                "pts": [[-8.0, 0.0], [8.0, 0.0], [8.0, 8.0], [-8.0, 8.0]],
            },
            {
                "id": "r_bot",
                "net": "GND",
                "layer": "BOT",
                "pts": [[-8.0, 0.0], [8.0, 0.0], [8.0, 8.0], [-8.0, 8.0]],
            },
        ],
    }
    if include_keepout:
        board["keepouts"] = [
            {
                "id": "ko_slit",
                "layer": ko_layer,
                "prohibit_types": ["COPPER"],
                "pts": [[-2.0, -1.0], [2.0, -1.0], [2.0, -0.1], [-2.0, -0.1]],
            }
        ]
    return board


# ---------------------------------------------------------------------------
# A6: dict-via "drill" key respected in checks/_geom, craft/_geom, sync/adsync
# ---------------------------------------------------------------------------


def test_a6_drill_key_consistent_across_checks_craft_and_adsync() -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
        "vias": [
            {"id": "vb", "net": "SIG_A", "x": 0.0, "y": 0.0, "d": 0.36, "drill": 0.20},
        ],
    }
    route = {
        "vias": [
            {"id": "vr", "net": "SIG_B", "x": 1.0, "y": 0.0, "d": 0.40, "drill": 0.22},
        ]
    }
    _, merged_vias, _, _ = iter_merged_primitives(board, route)
    holes_by_id = {v["id"]: v["h"] for v in merged_vias}
    assert holes_by_id["vb"] == pytest.approx(0.20, abs=1e-6)
    assert holes_by_id["vr"] == pytest.approx(0.22, abs=1e-6)

    objs = extract_copper_objects(board, route)
    via_holes = {oid: h for _ls, _net, _g, kind, oid, h in objs if kind == "via"}
    assert via_holes["vb"] == pytest.approx(0.20, abs=1e-6)
    assert via_holes["vr"] == pytest.approx(0.22, abs=1e-6)

    canon_b = _extract_primitives(board)
    assert canon_b["vias"][0][1]["h"] == pytest.approx(0.20, abs=1e-6)

    rep = check_fab_dfm(board, route, min_via_drill=0.15, min_annular_ring=0.075)
    assert rep["min_via_drill_measured_mm"] == pytest.approx(0.20, abs=1e-6)
    assert rep["min_annular_ring_measured_mm"] == pytest.approx(0.080, abs=1e-6)


# ---------------------------------------------------------------------------
# Keepout-stranded EP/thermal & stitching vias detected on GND
# ---------------------------------------------------------------------------


def test_ar009_1_catches_keepout_stranded_gnd_thermal_vias() -> None:
    board = _thermal_ep_board(include_keepout=True, ko_layer="MULTI")
    rep = scan_craft_defects(board, None, skip_nets=set())
    dead = [f for f in rep["findings"] if f["kind"] == "DEAD_END_VIA"]
    assert sorted(f["ids"][0] for f in dead) == ["v_str_1", "v_str_2"]
    for f in dead:
        assert f["net"] == "GND"
        assert f["severity"] == "MEDIUM"
        assert f["connected_layers"] == ["TOP"]
        assert f["keepout_blocked"] is True
        assert f["keepout_ids"] == ["ko_slit"]
        assert "ko_slit" in f["detail"]
    assert rep["dead_end_via_count"] == 2


def test_ar009_1_preserves_non_keepout_thermal_exemption_and_healthy_gnd_vias() -> None:
    # Without a keepout blocking the un-contacted layers, exposed-pad exemption holds.
    board_no_ko = _thermal_ep_board(include_keepout=False)
    rep_no_ko = scan_craft_defects(board_no_ko, None, skip_nets=set())
    assert "DEAD_END_VIA" not in rep_no_ko["summary"]

    # Healthy 2-layer GND stitching vias remain completely clean with --include-gnd.
    board_healthy = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-8.0, -8.0], [8.0, -8.0], [8.0, 8.0], [-8.0, 8.0]],
        "vias": [
            {"id": "vg1", "net": "GND", "x": 0.0, "y": 0.0, "d": 0.45, "drill": 0.20},
            {"id": "vg2", "net": "GND", "x": 3.0, "y": 0.0, "d": 0.45, "drill": 0.20},
        ],
        "regions": [
            {"id": "r_top", "net": "GND", "layer": "TOP", "pts": [[-5, -5], [5, -5], [5, 5], [-5, 5]]},
            {"id": "r_l2", "net": "GND", "layer": "L2", "pts": [[-5, -5], [5, -5], [5, 5], [-5, 5]]},
        ],
    }
    rep_h = scan_craft_defects(board_healthy, None, skip_nets=set())
    assert "DEAD_END_VIA" not in rep_h["summary"]
    assert rep_h["dead_end_via_count"] == 0


def test_ar009_1_catches_non_thermal_single_layer_gnd_stitching_via() -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-8.0, -8.0], [8.0, -8.0], [8.0, 8.0], [-8.0, 8.0]],
        "vias": [
            {"id": "vg_ok", "net": "GND", "x": -2.0, "y": 0.0, "d": 0.45, "drill": 0.20},
            {"id": "vg_bad", "net": "GND", "x": 2.0, "y": 0.0, "d": 0.45, "drill": 0.20},
        ],
        "tracks": [
            {"id": "t_g", "net": "GND", "layer": "TOP", "w": 0.30, "pts": [[-3.0, 0.0], [3.0, 0.0]]},
        ],
        "regions": [
            {"id": "r_l2", "net": "GND", "layer": "L2", "pts": [[-4.0, -4.0], [0.0, -4.0], [0.0, 4.0], [-4.0, 4.0]]},
        ],
    }
    rep_inc = scan_craft_defects(board, None, skip_nets=set())
    dead = [f for f in rep_inc["findings"] if f["kind"] == "DEAD_END_VIA"]
    assert [f["ids"][0] for f in dead] == ["vg_bad"]
    assert rep_inc["dead_end_via_count"] == 1

    # Default skip_nets={"GND"} keeps GND skipped as documented.
    rep_def = scan_craft_defects(board, None)
    assert rep_def["gnd_included"] is False
    assert "DEAD_END_VIA" not in rep_def["summary"]


# ---------------------------------------------------------------------------
# Thermal via ring under large pad exempted; signal loops still caught
# ---------------------------------------------------------------------------


def test_ar009_2_large_pad_thermal_ring_exempted_while_signal_loops_caught() -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "Q_PWR": {
                "pkg": "DFN-8",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "5",
                        "net": "$1N88001",
                        "ax": 0.0,
                        "ay": 0.0,
                        "w": 2.6,
                        "h": 2.6,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            }
        },
        "vias": [
            {"id": "vq1", "net": "$1N88001", "x": -0.5, "y": -0.5, "d": 0.5, "drill": 0.25},
            {"id": "vq2", "net": "$1N88001", "x": 0.5, "y": -0.5, "d": 0.5, "drill": 0.25},
            {"id": "vq3", "net": "$1N88001", "x": 0.5, "y": 0.5, "d": 0.5, "drill": 0.25},
            {"id": "vq4", "net": "$1N88001", "x": -0.5, "y": 0.5, "d": 0.5, "drill": 0.25},
            # Unloaded inner-layer signal loop anchored to only 1 via
            {"id": "vs1", "net": "SIG_LOOP", "x": 5.0, "y": 5.0, "d": 0.36, "drill": 0.20},
        ],
        "tracks": [
            # Compact closed thermal via stitching ring directly under Q_PWR.5 (6.76 mm^2) on BOT
            {
                "id": "t_ring",
                "net": "$1N88001",
                "layer": "BOT",
                "w": 0.50,
                "pts": [[-0.5, -0.5], [0.5, -0.5], [0.5, 0.5], [-0.5, 0.5], [-0.5, -0.5]],
            },
            # Genuine unloaded signal loop on L3 -> MUST remain caught!
            {
                "id": "t_sig_loop",
                "net": "SIG_LOOP",
                "layer": "L3",
                "w": 0.15,
                "pts": [[5.0, 5.0], [7.0, 5.0], [7.0, 7.0], [5.0, 7.0], [5.0, 5.0]],
            },
        ],
        "regions": [],
    }
    rep = check_fab_dfm(board)
    loops = [v for v in rep["violations"] if v["type"] == "REDUNDANT_TRACE_LOOP"]
    assert [v["net"] for v in loops] == ["SIG_LOOP"]
    assert loops[0]["unloaded"] is True
    assert loops[0]["severity"] == "error"

    # When include_power_loops=True, even the compact thermal ring is reported explicitly.
    rep_all = check_fab_dfm(board, include_power_loops=True)
    nets_all = sorted(v["net"] for v in rep_all["violations"] if v["type"] == "REDUNDANT_TRACE_LOOP")
    assert nets_all == ["$1N88001", "SIG_LOOP"]
