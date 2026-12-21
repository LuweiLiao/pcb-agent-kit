"""Unit tests for raw-geometry pre-fab DFM and redundant signal trace loop checker (``pcbtwin fab-check``)."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks import check_fab_dfm
from pcbtwin.cli import main as cli_main


def _base_board() -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "cutouts": [
            [[4.0, -1.0], [6.0, -1.0], [6.0, 1.0], [4.0, 1.0]],
        ],
        "comps": {
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "side": "BOT",
                "mirror": True,
                "pads": [
                    {"pin": "1", "net": "VIN", "ax": -1.5, "ay": 0.0, "w": 0.6, "h": 0.6, "shape": "rect"},
                    {"pin": "2", "net": "VIN", "ax": -0.5, "ay": 0.0, "w": 0.8, "h": 0.6, "shape": "rect"},
                ],
            },
            "R2": {
                "x": 1.0,
                "y": 0.0,
                "rot": 0.0,
                "side": "BOT",
                "mirror": True,
                "pads": [
                    # Copper gap to R1.2 is (0.5 - 0.4) - (-0.5 + 0.4) = 0.20 mm;
                    # with +0.1016 mm (4 mil) per-side expansion, mask web = -0.0032 mm (overlap!)
                    {"pin": "1", "net": "SENSE_IN", "ax": 0.5, "ay": 0.0, "w": 0.8, "h": 0.6, "shape": "rect"},
                    {"pin": "2", "net": "GND", "ax": 2.0, "ay": 0.0, "w": 0.6, "h": 0.6, "shape": "rect"},
                ],
            },
            "LED1": {
                "x": -9.0,
                "y": 5.0,
                "rot": 0.0,
                "side": "TOP",
                "mirror": False,
                "pads": [
                    # Left edge at -9.82 -> 0.18 mm to outline x = -10.0 (< 0.20 mm)
                    {"pin": "1", "net": "LED_A", "ax": -9.52, "ay": 5.0, "w": 0.60, "h": 0.60, "shape": "rect"},
                    {"pin": "2", "net": "GND", "ax": -8.40, "ay": 5.0, "w": 0.60, "h": 0.60, "shape": "rect"},
                ],
            },
            "J1": {
                "x": 3.5,
                "y": 0.0,
                "rot": 0.0,
                "side": "BOT",
                "mirror": True,
                "pads": [
                    # Right edge at 3.83 -> 0.17 mm to cutout x = 4.0 (< 0.20 mm)
                    {"pin": "G1", "net": "GND", "ax": 3.53, "ay": 0.0, "w": 0.60, "h": 0.60, "shape": "rect"},
                ],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_drill_to_drill_and_downstep_fix():
    board = _base_board()
    board["comps"] = {}
    # Two 0.30 mm drill / 0.40 mm OD vias at 0.40 mm center-to-center -> 0.10 mm drill gap (< 0.20 mm)
    board["vias"] = [
        {"id": "v1", "net": "PWR_5V", "x": 0.0, "y": 0.0, "d": 0.40, "h": 0.30},
        {"id": "v2", "net": "PWR_5V", "x": 0.40, "y": 0.0, "d": 0.40, "h": 0.30},
    ]
    res = check_fab_dfm(board, min_hole_gap_mm=0.20)
    assert not res["ok"]
    assert res["counts"].get("DRILL_TO_DRILL") == 1
    hit = res["violations"][0]
    assert abs(hit["edge_gap_mm"] - 0.10) < 1e-4

    # Zero-displacement drill down-stepping to 0.20 mm drills -> 0.20 mm edge gap -> clean!
    board["vias"][0]["h"] = 0.20
    board["vias"][1]["h"] = 0.20
    res_fixed = check_fab_dfm(board, min_hole_gap_mm=0.20)
    assert res_fixed["ok"]


def test_cross_net_solder_mask_overlap_and_pad_edge_clearance():
    board = _base_board()
    res = check_fab_dfm(
        board,
        default_mask_exp_mm=0.1016,
        min_mask_web_mm=0.075,
        min_pad_edge_mm=0.20,
    )
    assert not res["ok"]
    assert res["counts"].get("MASK_OVERLAP") == 1
    assert res["counts"].get("PAD_EDGE_CLEARANCE") == 2

    mask_hit = next(v for v in res["violations"] if v["type"] == "MASK_OVERLAP")
    assert {mask_hit["pad_a"], mask_hit["pad_b"]} == {"R1.2", "R2.1"}
    assert mask_hit["mask_web_mm"] < 0.0

    # Tighten per-pad mask expansion to 0.02 mm and trim outer pad edges by 0.05 mm
    board["comps"]["R1"]["pads"][1]["mask_exp"] = 0.02
    board["comps"]["R2"]["pads"][0]["mask_exp"] = 0.02
    board["comps"]["LED1"]["pads"][0]["ax"] = -9.495
    board["comps"]["LED1"]["pads"][0]["w"] = 0.55
    board["comps"]["J1"]["pads"][0]["ax"] = 3.505
    board["comps"]["J1"]["pads"][0]["w"] = 0.55

    res_clean = check_fab_dfm(
        board,
        default_mask_exp_mm=0.1016,
        min_mask_web_mm=0.075,
        min_pad_edge_mm=0.20,
    )
    assert res_clean["ok"], res_clean["violations"]


def test_unloaded_inner_layer_clock_loop_detected_while_duplicate_segment_ignored():
    board = _base_board()
    board["comps"] = {
        "OSC1": {
            "x": -4.0,
            "y": -4.0,
            "rot": 0.0,
            "side": "BOT",
            "mirror": True,
            "pads": [
                {"pin": "3", "net": "CLK_8M", "ax": -4.0, "ay": -4.0, "w": 0.6, "h": 0.6, "shape": "rect"},
            ],
        },
        "R55": {
            "x": -2.0,
            "y": -4.0,
            "rot": 0.0,
            "side": "BOT",
            "mirror": True,
            "pads": [
                {"pin": "2", "net": "CLK_8M", "ax": -2.0, "ay": -4.0, "w": 0.5, "h": 0.5, "shape": "rect"},
            ],
        },
    }
    # Direct BOT trace + redundant via V3 dropping an unloaded closed rectangular loop onto L2
    board["vias"] = [
        {"id": "v3", "net": "CLK_8M", "x": -4.0, "y": -4.0, "d": 0.40, "h": 0.20},
    ]
    board["tracks"] = [
        {"id": "t_bot1", "net": "CLK_8M", "layer": "BOT", "w": 0.15, "pts": [[-4.0, -4.0], [-2.0, -4.0]]},
        # Exact duplicate collinear segment on BOT must NOT false-trigger a loop
        {"id": "t_bot_dup", "net": "CLK_8M", "layer": "BOT", "w": 0.15, "pts": [[-4.0, -4.0], [-2.0, -4.0]]},
        # Unloaded L2 closed loop attached only at V3 (-4, -4)
        {"id": "t_l2_stem", "net": "CLK_8M", "layer": "L2", "w": 0.15, "pts": [[-4.0, -4.0], [-3.0, -4.0]]},
        {
            "id": "t_l2_ring",
            "net": "CLK_8M",
            "layer": "L2",
            "w": 0.15,
            "pts": [[-3.0, -4.0], [-3.0, 0.0], [1.0, 0.0], [1.0, -4.0], [-3.0, -4.0]],
        },
    ]
    res = check_fab_dfm(board, min_pad_edge_mm=0.20)
    assert not res["ok"]
    assert res["counts"] == {"REDUNDANT_TRACE_LOOP": 1}
    loop = res["violations"][0]
    assert loop["net"] == "CLK_8M"
    assert loop["layer"] == "L2"
    assert loop["unloaded"] is True
    assert loop["severity"] == "error"
    assert abs(loop["loop_perimeter_mm"] - 16.0) < 1e-3

    # Dropping the redundant L2 loop via drop_ad clears the defect cleanly
    scen = {"route": {"drop_ad": {"vias": [0], "tracks": [2, 3]}}}
    res_after = check_fab_dfm(board, scen, min_pad_edge_mm=0.20)
    assert res_after["ok"]


def test_fab_check_cli_exit_codes(tmp_path: Path):
    board = _base_board()
    board["comps"] = {}
    board["vias"] = [
        {"id": "v1", "net": "SIG1", "x": 0.0, "y": 0.0, "d": 0.45, "h": 0.30},
        {"id": "v2", "net": "SIG2", "x": 0.42, "y": 0.0, "d": 0.45, "h": 0.30},
    ]
    bp = tmp_path / "board.json"
    op = tmp_path / "fab_report.json"
    bp.write_text(json.dumps(board), encoding="utf-8")

    rc_fail = cli_main(["fab-check", str(bp), "--min-hole-gap", "0.20", "-o", str(op)])
    assert rc_fail == 2
    rep = json.loads(op.read_text(encoding="utf-8"))
    assert rep["ok"] is False
    assert rep["counts"]["DRILL_TO_DRILL"] == 1

    rc_pass = cli_main(["fab-check", str(bp), "--min-hole-gap", "0.10"])
    assert rc_pass == 0
