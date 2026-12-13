"""Unit tests for internal cutout severance/clearance check and selective ``drop_ad`` ECO support."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks import check_cutouts
from pcbtwin.checks._geom import apply_drop_ad, iter_merged_primitives
from pcbtwin.cli import main as cli_main
from pcbtwin.core import route_check
from pcbtwin.sync.adsync import merge_effective_route, plan_writeback


def _sample_board_with_cutout() -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "origin_mil": [1000.0, 1000.0],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        # Internal USB-like mechanical cutout slot centered at (0, 0), width 1.0 x height 1.0
        "cutouts": [[[-0.5, -0.5], [0.5, -0.5], [0.5, 0.5], [-0.5, 0.5]]],
        "nets": ["SIG_A", "SIG_B", "VDD_5V", "GND"],
        "comps": {
            "U1": {
                "pkg": "QFN",
                "side": "TOP",
                "x": -10.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "SIG_A", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.5},
                    {"pin": "2", "net": "VDD_5V", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": 4.0, "arot": 0.0, "shape": "rect", "w": 0.6, "h": 0.6},
                ],
            },
            "J1": {
                "pkg": "CONN",
                "side": "TOP",
                "x": 10.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "SIG_A", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.5},
                    {"pin": "2", "net": "VDD_5V", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": 4.0, "arot": 0.0, "shape": "rect", "w": 0.6, "h": 0.6},
                ],
            },
        },
        "tracks": [
            # idx 0: retained distant power trunk on VDD_5V
            ["TOP", "VDD_5V", -8.0, 4.0, 2.0, 4.0, 0.4],
            # idx 1: stale wrong stub near connector on VDD_5V (to be selectively dropped via drop_ad)
            ["TOP", "VDD_5V", 2.0, 4.0, 8.0, 6.0, 0.4],
            # idx 2: old signal track on SIG_B
            ["L3", "SIG_B", -5.0, -5.0, 5.0, -5.0, 0.15],
        ],
        "vias": [
            [2.0, 4.0, 0.4, 0.3, "VDD_5V", "TOP", "BOT"],
        ],
        "arcs": [],
        "regions": [],
    }


def test_cutout_severed_and_clearance_detection(tmp_path: Path):
    board = _sample_board_with_cutout()

    # Case 1: SIG_A routed straight across internal cutout (-8, 0) -> (8, 0)
    bad_route = {
        "replace_nets": ["SIG_A"],
        "tracks": [
            {"id": "t_cut", "net": "SIG_A", "layer": "L3", "w": 0.15, "pts": [[-8.0, 0.0], [8.0, 0.0]]},
            {"id": "t_near", "net": "SIG_B", "layer": "L3", "w": 0.15, "pts": [[-4.0, 0.75], [4.0, 0.75]]},
        ],
        "vias": [],
        "arcs": [],
        "regions": [],
    }
    rep = check_cutouts(board, bad_route, min_cutout_clearance_mm=0.50)
    assert not rep["ok"]
    assert rep["severed_count"] == 1
    assert rep["clearance_count"] == 1
    kinds = {f["id"]: f for f in rep["findings"]}
    assert kinds["t_cut"]["kind"] == "CUTOUT_SEVERED"
    assert kinds["t_cut"]["fully_severed"] is True
    assert kinds["t_near"]["kind"] == "CUTOUT_CLEARANCE"
    assert kinds["t_near"]["clearance_mm"] < 0.50

    # Case 2: Routed cleanly around cutout with >= 0.50 mm margin and inside outline
    good_route = {
        "replace_nets": ["SIG_A"],
        "tracks": [
            {
                "id": "t_safe",
                "net": "SIG_A",
                "layer": "L3",
                "w": 0.15,
                "pts": [[-8.0, 0.0], [-2.0, 0.0], [-1.2, 1.2], [1.2, 1.2], [2.0, 0.0], [8.0, 0.0]],
            }
        ],
        "vias": [],
        "arcs": [],
        "regions": [],
    }
    rep_ok = check_cutouts(board, good_route, min_cutout_clearance_mm=0.50)
    assert rep_ok["ok"]
    assert rep_ok["violation_count"] == 0

    # Verify CLI invocation (`pcbtwin cutout-check`)
    b_path = tmp_path / "board.json"
    s_path = tmp_path / "scen.json"
    o_path = tmp_path / "out.json"
    b_path.write_text(json.dumps(board), encoding="utf-8")
    s_path.write_text(json.dumps({"route": bad_route}), encoding="utf-8")
    rc = cli_main(["cutout-check", str(b_path), str(s_path), "-o", str(o_path)])
    assert rc == 2
    saved = json.loads(o_path.read_text(encoding="utf-8"))
    assert saved["severed_count"] == 1


def test_apply_drop_ad_idempotent_and_selective_power_writeback():
    board = _sample_board_with_cutout()
    # Partial ECO on multi-drop power rail VDD_5V: drop only track index 1, add corrected segment to pad (8, 4)
    partial_scen = {
        "route": {
            "replace_nets": ["SIG_A"],
            "drop_ad": {"tracks": [1], "vias": [], "arcs": [], "regions": []},
            "tracks": [
                {"id": "t_pwr_fix", "net": "VDD_5V", "layer": "TOP", "w": 0.4, "pts": [[2.0, 4.0], [8.0, 4.0]]},
                {"id": "t_siga", "net": "SIG_A", "layer": "TOP", "w": 0.15, "pts": [[-8.0, 2.0], [8.0, 2.0]]},
            ],
            "vias": [],
            "arcs": [],
            "regions": [],
        }
    }

    # 1. route_check sees VDD_5V connected (groups == 1) after dropping wrong stub 1 and adding t_pwr_fix
    ck = route_check.check(board, partial_scen["route"])
    assert ck["net_map"]["VDD_5V"] == "done"

    # 2. apply_drop_ad is idempotent (calling twice does not double-drop index 1!)
    b1, r1 = apply_drop_ad(board, partial_scen)
    b2, r2 = apply_drop_ad(b1, r1)
    assert len(b1["tracks"]) == 2
    assert len(b2["tracks"]) == 2
    tracks_merged, _, _, _ = iter_merged_primitives(b2, r2)
    vdd_tracks = [t for t in tracks_merged if t["net"] == "VDD_5V"]
    assert len(vdd_tracks) == 2  # retained idx 0 + newly added t_pwr_fix

    # 3. adsync.plan_writeback preserves retained VDD_5V trunk (idx 0) and deletes ONLY dropped stub (idx 1)
    eff = merge_effective_route(board, partial_scen)
    assert len(eff["tracks"]) == 4  # VDD_5V idx 0 + SIG_B idx 2 + t_pwr_fix + t_siga

    plan = plan_writeback(board, partial_scen)
    assert len(plan["del_tracks"]) == 1
    assert plan["del_tracks"][0]["net"] == "VDD_5V"
    assert abs(plan["del_tracks"][0]["y2"] - 6.0) < 1e-4  # ONLY the dropped wrong stub!
    assert len(plan["del_vias"]) == 0  # Retained VDD_5V via is NOT deleted!
    added_nets = {t["net"] for t in plan["add_tracks"]}
    assert added_nets == {"VDD_5V", "SIG_A"}
