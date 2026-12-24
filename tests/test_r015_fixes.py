"""Generic synthetic regression tests for split-layer companion matching and oblique pad shape wording."""
from __future__ import annotations

from pcbtwin.checks.diff_pair import check_diff_pairs
from pcbtwin.checks.net_audit import scan_craft_defects


def _pair_board(tracks: list, vias: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "U1": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "DP_A", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": 0.2, "w": 0.25, "h": 0.6},
                    {"pin": "2", "net": "DN_A", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": -0.2, "w": 0.25, "h": 0.6},
                ],
            },
            "J1": {
                "pkg": "CONN",
                "pads": [
                    {"pin": "1", "net": "DP_A", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": 0.5, "w": 0.25, "h": 0.6},
                    {"pin": "2", "net": "DN_A", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": 0.0, "w": 0.25, "h": 0.6},
                    {"pin": "3", "net": "DP_A", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": -0.5, "w": 0.25, "h": 0.6},
                    {"pin": "4", "net": "DN_A", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": -1.0, "w": 0.25, "h": 0.6},
                ],
            },
        },
        "nets": {"DP_A": [], "DN_A": []},
        "tracks": tracks,
        "arcs": [],
        "vias": vias or [],
        "regions": [],
    }


def test_split_layer_bridge_near_terminated_orthogonal_partner_trunk():
    # DP_A arrives horizontally on BOT and turns 90 deg vertically to bridge two connector pins;
    # DN_A stops orthogonally 0.48 mm away on BOT and bridges its two pins on L3.
    board = _pair_board(
        tracks=[
            ["BOT", "DP_A", -3.0, -0.5, 2.8, -0.5, 0.16],
            ["BOT", "DP_A", 2.8, -0.5, 2.8, 0.5, 0.16],
            ["TOP", "DP_A", 2.8, 0.5, 4.0, 0.5, 0.16],
            ["TOP", "DP_A", 2.8, -0.5, 4.0, -0.5, 0.16],
            ["BOT", "DN_A", -3.0, 0.0, 2.32, 0.0, 0.16],
            ["L3", "DN_A", 2.32, 0.0, 2.32, -0.86, 0.16],
            ["L3", "DN_A", 2.32, -0.86, 2.46, -1.0, 0.16],
            ["TOP", "DN_A", 2.32, 0.0, 4.0, 0.0, 0.16],
            ["TOP", "DN_A", 2.46, -1.0, 4.0, -1.0, 0.16],
            ["TOP", "DP_A", -4.0, 0.2, -3.0, -0.5, 0.16],
            ["TOP", "DN_A", -4.0, -0.2, -3.0, 0.0, 0.16],
        ],
        vias=[
            [-3.0, -0.5, 0.4, 0.2, "DP_A"],
            [2.8, 0.5, 0.4, 0.2, "DP_A"],
            [2.8, -0.5, 0.4, 0.2, "DP_A"],
            [-3.0, 0.0, 0.4, 0.2, "DN_A"],
            [2.32, 0.0, 0.4, 0.2, "DN_A"],
            [2.46, -1.0, 0.4, 0.2, "DN_A"],
        ],
    )
    res = check_diff_pairs(board, None, pairs=[("DP_A", "DN_A")], coupling_window_mm=2.5)
    split = [f for f in res["findings"] if f["kind"] == "DIFF_SPLIT_LAYER"]
    assert len(split) == 2
    assert all(f["severity"] == "HIGH" for f in split)
    assert {f["layer"] for f in split} == {"BOT", "L3"}
    assert {f["metrics"]["net"] for f in split} == {"DP_A", "DN_A"}


def test_compact_x_swap_and_same_layer_fanout_not_flagged():
    # Legitimate compact X-swap on BOT/L3 plus wide-pitch (1.27 mm) same-layer TOP pin fanout.
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "U1": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "SIG_P", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": 0.635, "w": 0.4, "h": 0.8},
                    {"pin": "2", "net": "SIG_N", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": -0.635, "w": 0.4, "h": 0.8},
                ],
            },
            "U2": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "SIG_P", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": 0.2, "w": 0.3, "h": 0.3},
                    {"pin": "2", "net": "SIG_N", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": -0.2, "w": 0.3, "h": 0.3},
                ],
            },
        },
        "nets": {"SIG_P": [], "SIG_N": []},
        "tracks": [
            # Same-layer 1.27 mm pitch parallel fanout exiting U1 on TOP
            ["TOP", "SIG_P", -4.0, 0.635, -2.7, 0.635, 0.16],
            ["TOP", "SIG_N", -4.0, -0.635, -2.7, -0.635, 0.16],
            # Compact symmetric X-swap crossing between TOP and L3
            ["BOT", "SIG_P", -2.7, 0.635, -1.9, -0.2, 0.16],
            ["L3", "SIG_N", -2.7, -0.635, -1.9, 0.2, 0.16],
            # Coupled parallel continuation on L3
            ["L3", "SIG_P", -1.9, -0.2, 3.0, -0.2, 0.16],
            ["L3", "SIG_N", -1.9, 0.2, 3.0, 0.2, 0.16],
            ["TOP", "SIG_P", 3.0, -0.2, 4.0, 0.2, 0.16],
            ["TOP", "SIG_N", 3.0, 0.2, 4.0, -0.2, 0.16],
        ],
        "arcs": [],
        "vias": [
            [-2.7, 0.635, 0.4, 0.2, "SIG_P"],
            [-1.9, -0.2, 0.4, 0.2, "SIG_P"],
            [-2.7, -0.635, 0.4, 0.2, "SIG_N"],
            [-1.9, 0.2, 0.4, 0.2, "SIG_N"],
            [3.0, -0.2, 0.4, 0.2, "SIG_P"],
            [3.0, 0.2, 0.4, 0.2, "SIG_N"],
        ],
        "regions": [],
    }
    res = check_diff_pairs(board, None, pairs=[("SIG_P", "SIG_N")])
    assert not any(f["kind"] == "DIFF_SPLIT_LAYER" for f in res["findings"])


def test_oblique_pad_exit_reports_actual_pad_shape():
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "U1": {
                "pkg": "QFN",
                "pads": [
                    {"pin": "1", "net": "SIG_O", "layers": ["TOP"], "th": False, "shape": "oval", "ax": 0.0, "ay": 0.0, "w": 1.0, "h": 0.2, "arot": 225.0},
                    {"pin": "2", "net": "SIG_R", "layers": ["TOP"], "th": False, "shape": "rect", "ax": 3.0, "ay": 0.0, "w": 0.8, "h": 0.9, "arot": 0.0},
                ],
            }
        },
        "tracks": [
            # Vertical exit (90 deg) from 225 deg oval pad -> 45 deg off pad axis
            ["TOP", "SIG_O", 0.0, 0.0, 0.0, 2.0, 0.16],
            # 45 deg exit from 0 deg rect pad -> 45 deg off pad axis
            ["TOP", "SIG_R", 3.0, 0.0, 4.5, 1.5, 0.16],
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    rep = scan_craft_defects(board, None, strict_45=True)
    oblique = {f["ids"][1]: f["detail"] for f in rep["findings"] if f["kind"] == "OBLIQUE_PAD_EXIT"}
    assert "oval pad U1.1" in oblique["U1.1"]
    assert "rectangular pad" not in oblique["U1.1"]
    assert "rect pad U1.2" in oblique["U1.2"]
    assert "rectangular pad" not in oblique["U1.2"]
