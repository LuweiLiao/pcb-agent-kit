"""Synthetic unit and CLI tests for multi-lane diff-pair auto-detection and geometry-aware keepout exits."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.8,
    h: float = 0.8,
    layer: str = "TOP",
    th: bool = False,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": ["TOP", "L2", "L3", "BOT"] if th else [layer],
        "th": th,
        "hole": 0.4 if th else 0.0,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "circle" if th else "rect",
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _board(comps: dict, keepouts: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "keepouts": list(keepouts or []),
        "comps": comps,
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_multilane_letter_diff_pair_auto_detection_and_negatives() -> None:
    positives = [
        ("LN0_AP", "LN0_AN"),
        ("LN0_BP", "LN0_BN"),
        ("LN0_CP", "LN0_CN"),
        ("LN0_DP", "LN0_DN"),
        ("MD_AP", "MD_AN"),
        ("CH1_BP", "CH1_BN"),
        ("LINK-CP1", "LINK-CN1"),
        ("TXA_P", "TXA_N"),
    ]
    negatives = [
        ("SYS_SP", "SYS_SN"),
        ("SPI_WP", "SPI_WN"),
        ("VDD_AP", "VDD_AN"),
        ("GND_BP", "GND_BN"),
        ("MODE_CP", "MODE_DN"),
        ("CTRL_A", "CTRL_B"),
        ("AUX_LP", "AUX_LN"),
        ("GPIO_HP", "GPIO_HN"),
    ]
    nets = [n for pair in positives + negatives for n in pair]
    detected = set(auto_detect_diff_pairs(nets))
    for p, n in positives:
        assert (p, n) in detected, f"Missing expected pair ({p}, {n}); got {sorted(detected)}"
    for p, n in negatives:
        assert (p, n) not in detected and (n, p) not in detected, f"False positive ({p}, {n})"

    # Verify CLI diff-check --auto detects all 4 lane pairs end-to-end
    comps = {
        "U10": {"pkg": "QFN", "x": -10.0, "y": 0.0, "pads": []},
        "J10": {"pkg": "CONN", "x": 10.0, "y": 0.0, "pads": []},
    }
    tracks = []
    for idx, lane in enumerate(("A", "B", "C", "D")):
        yp = -6.0 + idx * 4.0
        yn = yp + 0.4
        np_name = f"LN0_{lane}P"
        nn_name = f"LN0_{lane}N"
        comps["U10"]["pads"].extend([_pad(f"{idx * 2 + 1}", np_name, -10.0, yp), _pad(f"{idx * 2 + 2}", nn_name, -10.0, yn)])
        comps["J10"]["pads"].extend([_pad(f"{idx * 2 + 1}", np_name, 10.0, yp), _pad(f"{idx * 2 + 2}", nn_name, 10.0, yn)])
        tracks.append({"id": f"tp{idx}", "layer": "TOP", "net": np_name, "w": 0.15, "pts": [[-10.0, yp], [10.0, yp]]})
        tracks.append({"id": f"tn{idx}", "layer": "TOP", "net": nn_name, "w": 0.15, "pts": [[-10.0, yn], [10.0, yn]]})
    b = _board(comps)
    b["tracks"] = tracks
    res = check_diff_pairs(b, None, auto=True)
    assert res["pair_count"] == 4
    assert res["ok"] is True


def test_multilane_diff_pair_cli_integration(tmp_path: Path) -> None:
    b = _board(
        {
            "U10": {
                "pkg": "IC",
                "x": -8.0,
                "y": 0.0,
                "pads": [_pad("1", "CH2_AP", -8.0, 0.0), _pad("2", "CH2_AN", -8.0, 0.4)],
            },
            "J10": {
                "pkg": "CONN",
                "x": 8.0,
                "y": 0.0,
                "pads": [_pad("1", "CH2_AP", 8.0, 0.0), _pad("2", "CH2_AN", 8.0, 0.4)],
            },
        }
    )
    b["tracks"] = [
        {"id": "t1", "layer": "TOP", "net": "CH2_AP", "w": 0.15, "pts": [[-8.0, 0.0], [8.0, 0.0]]},
        {"id": "t2", "layer": "TOP", "net": "CH2_AN", "w": 0.15, "pts": [[-8.0, 0.4], [8.0, 0.4]]},
    ]
    bp = tmp_path / "board.json"
    op = tmp_path / "diff.json"
    bp.write_text(json.dumps(b), encoding="utf-8")
    rc = cli_main(["diff-check", str(bp), "--auto", "-o", str(op)])
    assert rc == 0
    rep = json.loads(op.read_text(encoding="utf-8"))
    assert rep["pair_count"] == 1
    assert rep["pairs"][0]["net_p"] == "CH2_AP"
    assert rep["pairs"][0]["net_n"] == "CH2_AN"


def test_geometry_aware_starter_pad_keepout_exit_budget() -> None:
    # 3.0 x 4.0 mm COPPER keepout: starter pad deep inside at x=0.0, y=0.5
    # Distance to nearest boundary (west/east edges at x=+/-1.5) is 1.50 mm -> budget = 3.00 mm.
    # South edge is at y=-2.0 (2.50 mm straight exit > 2.00 mm legacy cap, <= 3.00 mm budget).
    ko_deep = {
        "id": "ko_deep",
        "layer": "MULTI",
        "kind": "PROHIBIT",
        "prohibit_types": ["COPPER"],
        "poly": [[-1.5, -2.0], [1.5, -2.0], [1.5, 2.0], [-1.5, 2.0]],
    }
    # Second keepout whose boundary lies OUTSIDE a neighboring pad's center (only edge overlaps)
    ko_side = {
        "id": "ko_side",
        "layer": "BOT",
        "kind": "PROHIBIT",
        "prohibit_types": ["COPPER"],
        "poly": [[4.3, -6.0], [7.8, -6.0], [7.8, -2.0], [4.3, -2.0]],
    }
    # Wide keepout to test interior non-exiting trace > 2.0 mm remains ERROR
    ko_wide = {
        "id": "ko_wide",
        "layer": "TOP",
        "kind": "PROHIBIT",
        "prohibit_types": ["COPPER"],
        "poly": [[-15.0, 5.0], [-3.0, 5.0], [-3.0, 17.0], [-15.0, 17.0]],
    }
    comps = {
        "J10": {
            "pkg": "CONN",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _pad("1", "SHD_NET", 0.0, 0.5, w=1.4, h=1.4, th=True),
                _pad("2", "SHD_OUT", 4.0, -4.0, w=1.4, h=1.4, th=True),
            ],
        },
        "U20": {
            "pkg": "IC",
            "x": -9.0,
            "y": 11.0,
            "pads": [_pad("1", "INT_NET", -9.0, 11.0, w=0.8, h=0.8, layer="TOP")],
        },
        "R10": {
            "pkg": "R0603",
            "x": 0.0,
            "y": 8.0,
            "pads": [_pad("1", "THRU_NET", -5.0, 0.0), _pad("2", "THRU_NET", 5.0, 0.0)],
        },
    }

    # 1. Valid straight-south minimal exit (2.50 mm > 2.00 mm legacy cap, <= 3.00 mm budget) -> INFO
    b_ok = _board(comps, keepouts=[ko_deep])
    b_ok["tracks"] = [
        {"id": "t_min_exit", "layer": "TOP", "net": "SHD_NET", "w": 0.5, "pts": [[0.0, 0.5], [0.0, -3.2]]},
    ]
    res_ok = check_fab_dfm(b_ok, None, strict_keepout=True)
    assert res_ok["ok"] is True
    assert res_ok["error_count"] == 0
    assert res_ok["info_count"] == 1
    assert res_ok["counts"] == {"STARTER_PAD_KEEPOUT_EXIT": 1}
    hit = res_ok["violations"][0]
    assert abs(hit["in_keepout_length_mm"] - 2.5) < 1e-3
    assert abs(hit["pad_to_boundary_mm"] - 1.5) < 1e-3
    assert abs(hit["exit_budget_mm"] - 3.0) < 1e-3

    # 2. Excessive zigzag exit (> 3.00 mm budget), exit-and-reenter, interior non-exiting run,
    #    pad-center-outside intrusion, and no-pad through-trace MUST all remain ERROR.
    b_bad = _board(comps, keepouts=[ko_deep, ko_side, ko_wide])
    b_bad["tracks"] = [
        # Excessive detour inside ko_deep before exiting (in_len = 4.5 mm > 3.0 mm budget)
        {
            "id": "t_detour_exit",
            "layer": "TOP",
            "net": "SHD_NET",
            "w": 0.3,
            "pts": [[0.0, 0.5], [-1.0, 0.5], [-1.0, -1.5], [0.0, -1.5], [0.0, -3.0]],
        },
        # Starts at J10.2 (center x=4.0 outside ko_side x>=4.3) and shoots 3.0 mm through ko_side
        {"id": "t_outside_pad", "layer": "BOT", "net": "SHD_OUT", "w": 0.4, "pts": [[4.0, -4.0], [8.5, -4.0]]},
        # Deep interior non-exiting run inside ko_wide (3.5 mm, ends still inside ko_wide)
        {"id": "t_interior", "layer": "TOP", "net": "INT_NET", "w": 0.25, "pts": [[-9.0, 11.0], [-5.5, 11.0]]},
        # No-pad through-trace across ko_deep
        {"id": "t_nopad", "layer": "TOP", "net": "THRU_NET", "w": 0.2, "pts": [[-5.0, 0.0], [5.0, 0.0]]},
        # Starts at J10.1 inside ko_deep, exits north, then re-enters and runs south -> ERROR
        {
            "id": "t_reenter",
            "layer": "L3",
            "net": "SHD_NET",
            "w": 0.25,
            "pts": [[0.0, 0.5], [0.0, 2.5], [1.0, 2.5], [1.0, -2.5]],
        },
    ]
    res_bad = check_fab_dfm(b_bad, None, strict_keepout=True)
    assert res_bad["ok"] is False
    assert res_bad["info_count"] == 0
    assert res_bad["error_count"] == 5
    err_ids = {v["id"] for v in res_bad["violations"] if v["severity"] == "error"}
    assert err_ids == {"t_detour_exit", "t_outside_pad", "t_interior", "t_nopad", "t_reenter"}


def test_geometry_aware_keepout_exit_cli(tmp_path: Path) -> None:
    ko = {
        "id": "ko_c",
        "layer": "MULTI",
        "kind": "PROHIBIT",
        "prohibit_types": ["COPPER"],
        "poly": [[-1.5, -2.0], [1.5, -2.0], [1.5, 2.0], [-1.5, 2.0]],
    }
    b = _board(
        {"J10": {"pkg": "CONN", "x": 0.0, "y": 0.5, "pads": [_pad("1", "SHD_NET", 0.0, 0.5, w=1.4, h=1.4, th=True)]}},
        keepouts=[ko],
    )
    b["tracks"] = [
        {"id": "t_exit", "layer": "TOP", "net": "SHD_NET", "w": 0.5, "pts": [[0.0, 0.5], [0.0, -3.2]]},
    ]
    bp = tmp_path / "board_ko.json"
    op = tmp_path / "fab.json"
    bp.write_text(json.dumps(b), encoding="utf-8")
    rc = cli_main(["fab-check", str(bp), "--strict-keepout", "-o", str(op)])
    assert rc == 0
    rep = json.loads(op.read_text(encoding="utf-8"))
    assert rep["error_count"] == 0
    assert rep["info_count"] == 1
    assert rep["counts"] == {"STARTER_PAD_KEEPOUT_EXIT": 1}
