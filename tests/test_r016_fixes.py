"""Synthetic regression tests for AUX/series-passive diff detection, CLI --pair
accumulation, compact-list two-argument connectivity checks, and arcify chamfer
preservation when a merged corner keeps zero arc radius.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.cli import main as cli_main
from pcbtwin.core import route_check
from pcbtwin.craft.arcify import arcify_route


def _smd_pad(pin: str, net: str, x: float, y: float, w: float = 0.5, h: float = 0.5, layer: str = "TOP") -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "ax": x,
        "ay": y,
        "w": w,
        "h": h,
        "arot": 0.0,
        "shape": "rect",
    }


def _two_pin_passive(ref_pkg: str, comment: str, n1: str, n2: str, x: float, y: float, dnp: bool = False) -> dict:
    return {
        "pkg": ref_pkg,
        "comment": comment,
        "dnp": dnp,
        "pads": [
            _smd_pad("1", n1, x - 0.5, y),
            _smd_pad("2", n2, x + 0.5, y),
        ],
    }


def test_auto_detect_aux_and_series_passive_continuation() -> None:
    # Naming variants including AUX pairs
    named = auto_detect_diff_pairs(
        ["AUXP", "AUXN", "DP_AUXP", "DP_AUXN", "AUX_P", "AUX_N", "AUX+", "AUX-"]
    )
    assert set(named) == {
        ("AUXP", "AUXN"),
        ("DP_AUXP", "DP_AUXN"),
        ("AUX_P", "AUX_N"),
        ("AUX+", "AUX-"),
    }

    # Board with 2-stage series continuation (C cross-notation + R cross-notation)
    # plus pull-up/down, shunt, mismatched C, mismatched class/footprint, and high-fanout decoys.
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "nets": {},
        "comps": {
            "U101": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "AUXP", -8.0, 1.0),
                    _smd_pad("2", "AUXN", -8.0, -1.0),
                    _smd_pad("3", "LANE0P", -8.0, 4.0),
                    _smd_pad("4", "LANE0N", -8.0, 2.5),
                    _smd_pad("5", "BAD1_P", -8.0, -4.0),
                    _smd_pad("6", "BAD1_N", -8.0, -5.5),
                    _smd_pad("7", "BAD2_P", -8.0, -8.0),
                    _smd_pad("8", "BAD2_N", -8.0, -9.5),
                    _smd_pad("9", "BAD3_P", -8.0, 8.0),
                    _smd_pad("10", "BAD3_N", -8.0, 6.5),
                    _smd_pad("11", "BAD4_P", -8.0, 12.0),
                    _smd_pad("12", "BAD4_N", -8.0, 10.5),
                ],
            },
            "U102": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "AUX_TERM_1", 8.0, 1.0),
                    _smd_pad("2", "AUX_TERM_2", 8.0, -1.0),
                    _smd_pad("3", "LANE0_AC_1", 8.0, 4.0),
                    _smd_pad("4", "LANE0_AC_2", 8.0, 2.5),
                    _smd_pad("5", "SHARED_BIAS", 8.0, -4.0),
                    _smd_pad("6", "DEC_MM_A", 8.0, -8.0),
                    _smd_pad("7", "DEC_MM_B", 8.0, -9.5),
                    _smd_pad("8", "DEC_FAN_A", 8.0, 8.0),
                    _smd_pad("9", "DEC_FAN_B", 8.0, 6.5),
                ],
            },
            # Stage 1: matching AC caps with equivalent values in different notation
            "C101": _two_pin_passive("C0402", "0.1uF", "AUXP", "AUX_AC_1", -2.0, 1.0),
            "C102": _two_pin_passive("C0402", "100nF", "AUXN", "AUX_AC_2", -2.0, -1.0),
            # Stage 2: matching series damping resistors in different notation
            "R101": _two_pin_passive("R0402", "22R", "AUX_AC_1", "AUX_TERM_1", 2.0, 1.0),
            "R102": _two_pin_passive("R0402", "22ohm", "AUX_AC_2", "AUX_TERM_2", 2.0, -1.0),
            # Single-stage AC caps on LANE0
            "C103": _two_pin_passive("C0402", "100nF", "LANE0P", "LANE0_AC_1", -2.0, 4.0),
            "C104": _two_pin_passive("C0402", "0.1 uF", "LANE0N", "LANE0_AC_2", -2.0, 2.5),
            # Decoy 1: pull-up / pull-down to VDD_3V3 / GND / shared unnamed rail
            "R103": _two_pin_passive("R0402", "4.7k", "AUXP", "VDD_3V3", -5.0, 1.5),
            "R104": _two_pin_passive("R0402", "4.7k", "AUXN", "GND", -5.0, -1.5),
            "R105": _two_pin_passive("R0402", "10k", "BAD1_P", "SHARED_BIAS", -2.0, -4.0),
            "R106": _two_pin_passive("R0402", "10k", "BAD1_N", "SHARED_BIAS", -2.0, -5.5),
            # Decoy 2: shunt resistor directly across P and N
            "R107": _two_pin_passive("R0402", "100R", "LANE0P", "LANE0N", -5.0, 3.2),
            # Decoy 3: mismatched capacitor values
            "C105": _two_pin_passive("C0402", "100nF", "BAD2_P", "DEC_MM_A", -2.0, -8.0),
            "C106": _two_pin_passive("C0402", "1uF", "BAD2_N", "DEC_MM_B", -2.0, -9.5),
            # Decoy 4: high-fanout output (>4 components)
            "C107": _two_pin_passive("C0402", "100nF", "BAD3_P", "DEC_FAN_A", -2.0, 8.0),
            "C108": _two_pin_passive("C0402", "100nF", "BAD3_N", "DEC_FAN_B", -2.0, 6.5),
            "U103": {"pkg": "IC", "pads": [_smd_pad("1", "DEC_FAN_A", 10.0, 8.0), _smd_pad("2", "DEC_FAN_B", 10.0, 6.5)]},
            "U104": {"pkg": "IC", "pads": [_smd_pad("1", "DEC_FAN_A", 11.0, 8.0), _smd_pad("2", "DEC_FAN_B", 11.0, 6.5)]},
            "U105": {"pkg": "IC", "pads": [_smd_pad("1", "DEC_FAN_A", 12.0, 8.0), _smd_pad("2", "DEC_FAN_B", 12.0, 6.5)]},
            "U106": {"pkg": "IC", "pads": [_smd_pad("1", "DEC_FAN_A", 13.0, 8.0), _smd_pad("2", "DEC_FAN_B", 13.0, 6.5)]},
            # Decoy 5: mismatched footprint on same value caps
            "C109": _two_pin_passive("C0402", "100nF", "BAD4_P", "DEC_PKG_A", -2.0, 12.0),
            "C110": _two_pin_passive("C0603", "100nF", "BAD4_N", "DEC_PKG_B", -2.0, 10.5),
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    # Add active tracks for all real and decoy nets so active_nets filtering is exercised
    routed_pairs = [
        ("AUXP", "AUXN", -8.0, -2.5, 1.0, -1.0),
        ("AUX_AC_1", "AUX_AC_2", -1.5, 1.5, 1.0, -1.0),
        ("AUX_TERM_1", "AUX_TERM_2", 2.5, 8.0, 1.0, -1.0),
        ("LANE0P", "LANE0N", -8.0, -2.5, 4.0, 2.5),
        ("LANE0_AC_1", "LANE0_AC_2", -1.5, 8.0, 4.0, 2.5),
        ("BAD1_P", "BAD1_N", -8.0, -2.5, -4.0, -5.5),
        ("BAD2_P", "BAD2_N", -8.0, -2.5, -8.0, -9.5),
        ("DEC_MM_A", "DEC_MM_B", -1.5, 8.0, -8.0, -9.5),
        ("BAD3_P", "BAD3_N", -8.0, -2.5, 8.0, 6.5),
        ("DEC_FAN_A", "DEC_FAN_B", -1.5, 8.0, 8.0, 6.5),
        ("BAD4_P", "BAD4_N", -8.0, -2.5, 12.0, 10.5),
        ("DEC_PKG_A", "DEC_PKG_B", -1.5, 4.0, 12.0, 10.5),
    ]
    for np_n, nn_n, x1, x2, yp, yn in routed_pairs:
        board["tracks"].append(["TOP", np_n, x1, yp, x2, yp, 0.15])
        board["tracks"].append(["TOP", nn_n, x1, yn, x2, yn, 0.15])

    detected = set(auto_detect_diff_pairs(board))
    expected_new = {
        ("AUXP", "AUXN"),
        ("AUX_AC_1", "AUX_AC_2"),
        ("AUX_TERM_1", "AUX_TERM_2"),
        ("LANE0P", "LANE0N"),
        ("LANE0_AC_1", "LANE0_AC_2"),
    }
    assert expected_new <= detected
    # All decoy continuation pairs must stay out
    assert ("DEC_MM_A", "DEC_MM_B") not in detected
    assert ("DEC_FAN_A", "DEC_FAN_B") not in detected
    assert ("DEC_PKG_A", "DEC_PKG_B") not in detected
    assert not any("SHARED_BIAS" in pair for pair in detected)
    assert not any("VDD_3V3" in pair or "GND" in pair for pair in detected)

    # check_diff_pairs(..., auto=True) uses board comps automatically
    res = check_diff_pairs(board, None, auto=True)
    pair_set = {(p["net_p"], p["net_n"]) for p in res["pairs"]}
    assert expected_new <= pair_set


def test_cli_diff_check_pair_repeatable_and_multi(tmp_path: Path, capsys) -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "nets": {},
        "comps": {
            "U1": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "P1_P", -4.0, 2.0),
                    _smd_pad("2", "P1_N", -4.0, 1.5),
                    _smd_pad("3", "P2_P", -4.0, 0.0),
                    _smd_pad("4", "P2_N", -4.0, -0.5),
                    _smd_pad("5", "P3_P", -4.0, -2.0),
                    _smd_pad("6", "P3_N", -4.0, -2.5),
                ],
            },
            "U2": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "P1_P", 4.0, 2.0),
                    _smd_pad("2", "P1_N", 4.0, 1.5),
                    _smd_pad("3", "P2_P", 4.0, 0.0),
                    _smd_pad("4", "P2_N", 4.0, -0.5),
                    _smd_pad("5", "P3_P", 4.0, -2.0),
                    _smd_pad("6", "P3_N", 4.0, -2.5),
                ],
            },
        },
        "tracks": [
            ["TOP", "P1_P", -4.0, 2.0, 4.0, 2.0, 0.15],
            ["TOP", "P1_N", -4.0, 1.5, 4.0, 1.5, 0.15],
            ["TOP", "P2_P", -4.0, 0.0, 4.0, 0.0, 0.15],
            ["TOP", "P2_N", -4.0, -0.5, 4.0, -0.5, 0.15],
            ["TOP", "P3_P", -4.0, -2.0, 4.0, -2.0, 0.15],
            ["TOP", "P3_N", -4.0, -2.5, 4.0, -2.5, 0.15],
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    bp = tmp_path / "board.json"
    bp.write_text(json.dumps(board), encoding="utf-8")

    # Repeated --pair flags accumulate
    assert cli_main(["diff-check", str(bp), "--pair", "P1_P:P1_N", "--pair", "P2_P:P2_N"]) == 0
    out_rep = json.loads(capsys.readouterr().out)
    assert out_rep["pair_count"] == 2

    # Single --pair with multiple space-separated values accumulates
    assert cli_main(["diff-check", str(bp), "--pair", "P1_P:P1_N", "P2_P:P2_N"]) == 0
    out_mul = json.loads(capsys.readouterr().out)
    assert out_mul["pair_count"] == 2

    # Mixed form accumulates all 3
    assert cli_main(["diff-check", str(bp), "--pair", "P1_P:P1_N", "P2_P:P2_N", "--pair", "P3_P:P3_N"]) == 0
    out_mix = json.loads(capsys.readouterr().out)
    assert out_mix["pair_count"] == 3


def test_two_arg_check_accepts_compact_list_design(tmp_path: Path, capsys) -> None:
    starter = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "nets": {"SIG_A": [], "SIG_B": []},
        "comps": {
            "U1": {"pkg": "IC", "pads": [_smd_pad("1", "SIG_A", -3.0, 0.0), _smd_pad("2", "SIG_B", -3.0, 2.0)]},
            "U2": {"pkg": "IC", "pads": [_smd_pad("1", "SIG_A", 3.0, 0.0), _smd_pad("2", "SIG_B", 3.0, 2.0)]},
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    design = dict(starter)
    design["tracks"] = [
        ["TOP", "SIG_A", -3.0, 0.0, 0.0, 0.0, 0.15],
        ["BOT", "SIG_A", 0.0, 0.0, 3.0, 0.0, 0.15],
        ["TOP", "SIG_B", -3.0, 2.0, 3.0, 2.0, 0.15],
    ]
    design["vias"] = [
        [0.0, 0.0, 0.4, 0.2, "SIG_A"],
        [3.0, 0.0, 0.4, 0.2, "SIG_A"],
    ]
    res = route_check.check(starter, design)
    assert res["summary"]["open_connections"] == 0

    sp = tmp_path / "starter.json"
    dp = tmp_path / "design.json"
    sp.write_text(json.dumps(starter), encoding="utf-8")
    dp.write_text(json.dumps(design), encoding="utf-8")
    assert cli_main(["check", str(sp), str(dp)]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["summary"]["open_connections"] == 0


def test_arcify_preserves_chamfer_when_zero_radius_forced() -> None:
    # A single track with a legal 45-deg chamfer next to a pad (forcing pad_via_margin r_use=0)
    # plus a far-away 90-deg corner that DOES arc (exercising build_geom emission).
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-5.0, -5.0], [15.0, -5.0], [15.0, 10.0], [-5.0, 10.0]],
        "nets": {"SIG_T": []},
        "comps": {
            "R101": {
                "pkg": "R0402",
                "pads": [_smd_pad("1", "SIG_T", 0.0, 0.0, w=0.5, h=0.6)],
            },
            "R102": {
                "pkg": "R0402",
                "pads": [_smd_pad("1", "SIG_T", 8.0, 4.0, w=0.5, h=0.6)],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    route = {
        "tracks": [
            {
                "id": "t_1",
                "layer": "TOP",
                "net": "SIG_T",
                "w": 0.14,
                "pts": [
                    [0.0, 0.0],
                    [0.35, 0.0],
                    [0.50, 0.15],
                    [0.50, 4.0],
                    [8.0, 4.0],
                ],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    for min_clr in (0.15, 0.12, 0.10):
        arced, _ = arcify_route(board, route, min_clearance_mm=min_clr)
        merged = dict(board)
        merged["tracks"] = arced["tracks"]
        merged["arcs"] = arced["arcs"]
        merged["vias"] = arced["vias"]
        merged["regions"] = arced["regions"]
        aud = scan_craft_defects(merged, None)
        bad_corners = [f for f in aud["findings"] if f["kind"] == "BAD_CORNER"]
        assert not bad_corners, f"Unexpected BAD_CORNER at min_clr={min_clr}: {bad_corners}"
        assert len(arced["arcs"]) >= 1
        # Verify the original 45-deg chamfer point wasn't replaced by a fabricated (0.50, 0.0) apex.
        all_pts = [tuple(p) for t in arced["tracks"] for p in t["pts"]]
        assert not any(math.hypot(x - 0.50, y - 0.0) < 0.01 for x, y in all_pts)
        ck = route_check.check(merged, None)
        assert ck["summary"]["open_connections"] == 0
