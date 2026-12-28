"""Tests for pcbtwin.checks.placement_audit and CLI place-check / place-render."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

from PIL import Image

from pcbtwin.checks import (
    audit_placement,
    classify_component_zone,
    render_placement_comparison,
)


def _rect_outline(cx: float, cy: float, w: float, h: float) -> list[list[float]]:
    hw, hh = w * 0.5, h * 0.5
    return [[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]


def _make_comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "GENERIC",
    comment: str = "",
    side: str = "TOP",
    rot: float = 0.0,
    dnp: bool = False,
) -> dict:
    mir = side.upper() == "BOT"
    vrot = (-rot if mir else rot) % 360.0
    out_pads = []
    for i, p in enumerate(pads):
        lx = float(p.get("lx", 0.0))
        ly = float(p.get("ly", 0.0))
        out_pads.append(
            {
                "pin": str(p.get("pin", i + 1)),
                "net": str(p.get("net", "")),
                "layers": ["TOP", "BOT"] if p.get("th") else [side.upper()],
                "th": bool(p.get("th", False)),
                "plated": bool(p.get("plated", True)),
                "hole": float(p.get("hole", 0.0)),
                "ax": cx + (-lx if mir else lx),
                "ay": cy + ly,
                "arot": vrot,
                "shape": str(p.get("shape", "rect")),
                "w": float(p.get("w", 0.5)),
                "h": float(p.get("h", 0.5)),
                "lx": lx,
                "ly": ly,
                "lrot": 0.0,
            }
        )
    return {
        "pkg": pkg,
        "comment": comment,
        "dnp": dnp,
        "side": side.upper(),
        "x": cx,
        "y": cy,
        "rot": rot,
        "mirror": mir,
        "vrot": vrot,
        "pads": out_pads,
        "outline": _rect_outline(0.0, 0.0, w, h),
        "aoutline": _rect_outline(cx, cy, w, h),
    }


def _make_clean_board() -> dict:
    """Build a realistic 60x40 mm board with clean partitioning and zero collisions."""
    comps = {
        # Power input connector on left edge (-28, 0)
        "J1": _make_comp(
            -27.5,
            0.0,
            5.0,
            8.0,
            [
                {"pin": "1", "net": "VIN", "lx": 1.0, "ly": 1.5, "th": True, "hole": 1.0},
                {"pin": "2", "net": "GND", "lx": 1.0, "ly": -1.5, "th": True, "hole": 1.0},
            ],
            pkg="CONN_JST_2P",
        ),
        # Switching buck stage mid-left (-14, 0)
        "U2": _make_comp(
            -14.0,
            0.0,
            4.0,
            4.0,
            [
                {"pin": "1", "net": "VIN", "lx": -1.5, "ly": 1.0},
                {"pin": "2", "net": "SW", "lx": 1.5, "ly": 1.0},
                {"pin": "3", "net": "BST", "lx": 1.5, "ly": -1.0},
                {"pin": "4", "net": "+3V3", "lx": 1.0, "ly": -1.5},
                {"pin": "5", "net": "GND", "lx": -1.5, "ly": -1.0},
                {"pin": "6", "net": "EN", "lx": -1.0, "ly": 1.5},
            ],
            pkg="SOT23-6_BUCK",
            comment="TPS5430",
        ),
        "L1": _make_comp(
            -8.5,
            0.0,
            4.0,
            4.0,
            [
                {"pin": "1", "net": "SW", "lx": -1.5, "ly": 0.0},
                {"pin": "2", "net": "+3V3", "lx": 1.5, "ly": 0.0},
            ],
            pkg="IND_4X4",
        ),
        # MCU right of power stage (+6, 0) -> monotonic flow J1 -> U2/L1 -> U1
        "U1": _make_comp(
            6.0,
            0.0,
            8.0,
            8.0,
            [
                {"pin": "1", "net": "+3V3", "lx": -3.5, "ly": 2.0},
                {"pin": "2", "net": "GND", "lx": -3.5, "ly": 1.0},
                {"pin": "3", "net": "XTAL_IN", "lx": -3.5, "ly": -1.0},
                {"pin": "4", "net": "XTAL_OUT", "lx": -3.5, "ly": -2.0},
                {"pin": "5", "net": "USB_DP", "lx": 3.5, "ly": 2.0},
                {"pin": "6", "net": "USB_DM", "lx": 3.5, "ly": 1.0},
                {"pin": "7", "net": "SIG_A", "lx": 3.5, "ly": -1.0},
                {"pin": "8", "net": "SIG_B", "lx": 3.5, "ly": -2.0},
            ],
            pkg="LQFP-48",
            comment="MCU",
        ),
        # Decap close to U1 pin 1 (+3V3)
        "C1": _make_comp(
            0.7,
            2.0,
            1.6,
            0.8,
            [
                {"pin": "1", "net": "+3V3", "lx": 0.5, "ly": 0.0},
                {"pin": "2", "net": "GND", "lx": -0.5, "ly": 0.0},
            ],
            pkg="C0402",
        ),
        # Crystal close to U1 XTAL pins
        "Y1": _make_comp(
            -0.5,
            -2.0,
            3.2,
            2.5,
            [
                {"pin": "1", "net": "XTAL_IN", "lx": 1.0, "ly": 0.8},
                {"pin": "2", "net": "XTAL_OUT", "lx": 1.0, "ly": -0.8},
                {"pin": "3", "net": "GND", "lx": -1.0, "ly": 0.8},
                {"pin": "4", "net": "GND", "lx": -1.0, "ly": -0.8},
            ],
            pkg="XTAL_3225",
        ),
        # Analog sensor well isolated from switching power (on far right/top corner)
        "U3": _make_comp(
            21.0,
            12.0,
            4.0,
            4.0,
            [
                {"pin": "1", "net": "+3V3", "lx": -1.5, "ly": 1.0},
                {"pin": "2", "net": "AGND", "lx": -1.5, "ly": -1.0},
                {"pin": "3", "net": "ADC_IN1", "lx": 1.5, "ly": 0.0},
                {"pin": "4", "net": "VREF", "lx": 1.5, "ly": 1.0},
            ],
            pkg="SOIC-8",
            comment="OPA2333",
        ),
        # Mounting hole far from all components (top-left corner)
        "MH1": _make_comp(
            -25.0,
            15.0,
            3.2,
            3.2,
            [{"pin": "1", "net": "", "lx": 0.0, "ly": 0.0, "th": True, "plated": False, "hole": 3.2}],
            pkg="HOLE_M3",
        ),
    }
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "BOT"],
        "outline": _rect_outline(0.0, 0.0, 60.0, 40.0),
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [{"ref": "MH1", "x": -25.0, "y": 15.0, "r": 1.6, "dia": 3.2}],
        "comps": comps,
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_clean_placement_passes_and_classifies_zones():
    board = _make_clean_board()
    rep = audit_placement(board)

    assert rep["hard_gate_passed"] is True
    assert rep["mechanical"]["hard_collision_total"] == 0
    assert rep["zones"]["J1"] == "CONNECTOR"
    assert rep["zones"]["U2"] == "POWER_SW"
    assert rep["zones"]["L1"] == "POWER_SW"
    assert rep["zones"]["U1"] == "MCU_DIG"
    assert rep["zones"]["C1"] == "DECAP"
    assert rep["zones"]["Y1"] == "CLOCK"
    assert rep["zones"]["U3"] == "ANALOG_SENS"
    assert rep["zones"]["MH1"] == "MOUNTING"

    eng = rep["engineering"]
    assert eng["edge_connectors_total"] == 1
    assert eng["edge_aligned_count"] == 1
    assert eng["corridor_blocked_count"] == 0
    assert eng["decap_total"] == 1
    assert eng["decap_within_limit"] == 1
    assert eng["clock_total"] == 1
    assert eng["clock_within_limit"] == 1
    assert eng["isolation_ok"] is True
    assert eng["rf_analog_to_power_min_mm"] > 20.0
    assert eng["power_flow_score"] is not None and eng["power_flow_score"] > 0.9
    assert rep["routability"]["density_within_target"] is True
    assert rep["routability"]["min_neighbor_gap_mm"] is not None
    assert rep["routability"]["tight_gap_count"] == 0
    assert rep["score_100"] > 90.0


def test_classify_component_zone_rf_and_passive_and_dnp_skipped():
    rf_comp = _make_comp(0, 0, 4, 2, [{"pin": "1", "net": "ANT_FEED"}, {"pin": "2", "net": "GND"}], pkg="ANT_2G4")
    assert classify_component_zone("ANT1", rf_comp) == "RF"

    res_comp = _make_comp(0, 0, 1, 0.5, [{"pin": "1", "net": "SIG1"}, {"pin": "2", "net": "GND"}], pkg="R0402")
    assert classify_component_zone("R1", res_comp) == "PASSIVE"

    board = _make_clean_board()
    # Overlapping DNP component should be skipped, NOT flagged as a collision
    board["comps"]["R99"] = _make_comp(6.0, 0.0, 2.0, 2.0, [{"pin": "1", "net": "GND"}], dnp=True)
    # Synthetic _FREE container should also be skipped
    board["comps"]["_FREE_1"] = _make_comp(6.0, 0.0, 2.0, 2.0, [{"pin": "1", "net": "GND"}])
    rep = audit_placement(board)
    assert rep["hard_gate_passed"] is True
    assert rep["mechanical"]["skipped_dnp_refs"] == ["R99"]


def test_body_overlap_and_nested_shield_exemption_and_3d_overlap():
    board = _make_clean_board()
    # Intentional RF shield surrounding C1 -> NOT a collision
    board["comps"]["SH1"] = _make_comp(0.7, 2.0, 4.0, 3.0, [{"pin": "1", "net": "GND"}], pkg="RF_SHIELD_CAN")
    # Overlap C1 directly on top of U1 using placement override
    rep = audit_placement(board, placements={"C1": {"x": 5.0, "y": 1.0}})
    assert rep["hard_gate_passed"] is False
    overlaps = rep["mechanical"]["body_overlaps"]
    assert any({o["ref_a"], o["ref_b"]} == {"C1", "U1"} for o in overlaps)
    assert not any({o["ref_a"], o["ref_b"]} == {"C1", "SH1"} for o in overlaps)

    # Bottom side placement of same X/Y does NOT collide with TOP U1
    rep_bot = audit_placement(board, placements={"C1": {"x": 5.0, "y": 1.0, "side": "BOT"}})
    assert not any({o["ref_a"], o["ref_b"]} == {"C1", "U1"} for o in rep_bot["mechanical"]["body_overlaps"])

    # 3D body overlap via body_db catches overhanging housing even when 2D aoutline is clear
    board_3d = _make_clean_board()
    board_3d["comps"]["R10"] = _make_comp(11.5, 0.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402_3D")
    body_db = {
        "LQFP-48": [[-6.0, -4.0, 6.0, 4.0, 1.6]],
        "R0402_3D": [[-1.0, -0.5, 1.0, 0.5, 0.5]],
    }
    rep_3d = audit_placement(board_3d, body_db=body_db)
    assert rep_3d["hard_gate_passed"] is False
    assert len(rep_3d["mechanical"]["body_3d_overlaps"]) == 1
    pair = rep_3d["mechanical"]["body_3d_overlaps"][0]
    assert {pair["ref_a"], pair["ref_b"]} == {"R10", "U1"}


def test_out_of_board_vs_edge_connector_overhang():
    board = _make_clean_board()
    # Move connector J1 so it overhangs left edge (-30) by 2.0 mm -> info only!
    rep_conn = audit_placement(board, placements={"J1": {"x": -29.5, "y": 0.0}})
    assert rep_conn["hard_gate_passed"] is True
    assert len(rep_conn["mechanical"]["out_of_board"]) == 0
    assert len(rep_conn["mechanical"]["edge_connector_overhangs"]) == 1
    assert any(f["severity"] == "info" and f["category"] == "EDGE_CONNECTOR_OVERHANG" for f in rep_conn["findings"])

    # Move U3 outside right edge (+30) by > 0.15 mm -> error!
    rep_bad = audit_placement(board, placements={"U3": {"x": 29.5, "y": 12.0}})
    assert rep_bad["hard_gate_passed"] is False
    assert any(o["ref"] == "U3" for o in rep_bad["mechanical"]["out_of_board"])

    # Connector overhanging > 4.0 mm -> error!
    rep_conn_far = audit_placement(board, placements={"J1": {"x": -32.0, "y": 0.0}})
    assert rep_conn_far["hard_gate_passed"] is False
    assert any(o["ref"] == "J1" for o in rep_conn_far["mechanical"]["out_of_board"])


def test_mounting_hole_keepout_and_cutout_and_component_keepout():
    board = _make_clean_board()
    board["keepouts"] = [
        {"id": "KO_TOP", "layer": "TOP", "prohibit_types": ["COMPONENT"], "poly": _rect_outline(20.0, -10.0, 6.0, 6.0)},
        {"id": "KO_CU_ONLY", "layer": "TOP", "prohibit_types": ["COPPER"], "poly": _rect_outline(6.0, 0.0, 4.0, 4.0)},
    ]
    board["cutouts"] = [_rect_outline(-10.0, -12.0, 5.0, 4.0)]
    board["npth_holes"].append({"ref": "J1", "x": -24.0, "y": 2.0, "r": 0.35, "dia": 0.7})
    board["comps"]["R2"] = _make_comp(-22.8, 15.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402")
    board["comps"]["R3"] = _make_comp(20.0, -10.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402")
    board["comps"]["R4"] = _make_comp(-10.0, -12.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402")
    board["comps"]["R5"] = _make_comp(-22.5, 2.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402")

    rep = audit_placement(board)
    assert rep["hard_gate_passed"] is False
    mech = rep["mechanical"]
    # R2 intrudes Ø5.2 mm keepout around M3.2 hole MH1 (radius 2.6, edge at x=-22.4)
    assert any(h["ref"] == "R2" and h["hole_ref"] == "MH1" for h in mech["mounting_hole_intrusions"])
    # Tiny 0.7 mm connector alignment peg J1 must NOT generate a Ø4.5 mm screw-head intrusion on R5
    assert not any(h["ref"] == "R5" and h["hole_ref"] == "J1" for h in mech["mounting_hole_intrusions"])
    # R3 intrudes COMPONENT keepout; U1 is NOT flagged by COPPER-only keepout KO_CU_ONLY
    ko_refs = {(k["keepout_id"], k["ref"]) for k in mech["keepout_intrusions"]}
    assert ("KO_TOP", "R3") in ko_refs
    assert ("cutout_0", "R4") in ko_refs
    assert not any(k["keepout_id"] == "KO_CU_ONLY" for k in mech["keepout_intrusions"])


def test_routability_crossings_tight_gap_and_engineering_degradations():
    board = _make_clean_board()
    # Add two crossing 2-pin nets in open space (NET_X vertical, NET_Y horizontal)
    board["comps"]["R11"] = _make_comp(0.0, 10.0, 1.0, 1.0, [{"pin": "1", "net": "NET_X"}], pkg="R0402")
    board["comps"]["R12"] = _make_comp(0.0, 16.0, 1.0, 1.0, [{"pin": "1", "net": "NET_X"}], pkg="R0402")
    board["comps"]["R13"] = _make_comp(-3.0, 13.0, 1.0, 1.0, [{"pin": "1", "net": "NET_Y"}], pkg="R0402")
    board["comps"]["R14"] = _make_comp(3.0, 13.0, 1.0, 1.0, [{"pin": "1", "net": "NET_Y"}], pkg="R0402")
    # Tight gap: R15 placed 0.10 mm from R11 (center diff 1.10 mm, body width 1.0 mm)
    board["comps"]["R15"] = _make_comp(1.10, 10.0, 1.0, 1.0, [{"pin": "1", "net": "SIG_Z"}], pkg="R0402")

    # Degrade decap distance, crystal distance, RF/analog isolation, and power flow
    bad_pl = {
        "C1": {"x": -20.0, "y": -15.0},
        "Y1": {"x": -20.0, "y": 10.0},
        "U3": {"x": -14.0, "y": 5.5},
        "U1": {"x": -20.0, "y": 0.0},  # backtracks behind U2/L1 relative to J1 (-27.5)
    }
    rep = audit_placement(board, placements=bad_pl, min_courtyard_gap_mm=0.25)
    rout = rep["routability"]
    assert rout["ratsnest_crossings"] >= 1
    assert rout["total_hpwl_mm"] > 0
    assert rout["weighted_hpwl_mm"] >= rout["total_hpwl_mm"]
    assert rout["tight_gap_count"] >= 1
    assert any({t["ref_a"], t["ref_b"]} == {"R11", "R15"} for t in rout["tight_gap_pairs"])

    eng = rep["engineering"]
    assert eng["decap_within_limit"] == 0
    assert len(eng["decap_violations"]) == 1
    assert eng["clock_within_limit"] == 0
    assert eng["isolation_ok"] is False
    assert any(v["sens_ref"] == "U3" for v in eng["isolation_violations"])


def test_vs_reference_and_rendering_and_cli(tmp_path: Path):
    ref_board = _make_clean_board()
    cand_board = copy.deepcopy(ref_board)
    # Worse candidate: decap moved far away and overlapping U3 on L1
    pl = {"C1": {"x": 20.0, "y": -14.0}, "U3": {"x": -9.0, "y": 0.5}}

    rep = audit_placement(cand_board, placements=pl, ref_board=ref_board)
    vs = rep["vs_reference"]
    assert vs is not None
    assert vs["hard_collision_delta"] > 0
    assert vs["score_delta"] < 0
    assert vs["hpwl_ratio_vs_ref"] > 1.0

    # Side-by-side PNG + congestion heatmap PNG
    out_png = tmp_path / "compare.png"
    hm_png = tmp_path / "heatmap.png"
    rinfo = render_placement_comparison(
        cand_board,
        out_png,
        placements=pl,
        ref_board=ref_board,
        heatmap_path=hm_png,
        px_per_mm=16.0,
    )
    assert rinfo["side_by_side"] is True
    assert out_png.exists() and out_png.stat().st_size > 1000
    assert hm_png.exists() and hm_png.stat().st_size > 1000
    with Image.open(out_png) as im:
        assert im.width > im.height
    with Image.open(hm_png) as hm:
        assert hm.width >= 480 and hm.height >= 360

    # CLI subprocess tests (clean -> exit 0, colliding -> exit 2, render -> exit 0)
    bp = tmp_path / "board.json"
    rp = tmp_path / "ref.json"
    pp = tmp_path / "pl.json"
    out_json = tmp_path / "report.json"
    cli_png = tmp_path / "cli_compare.png"
    cli_hm = tmp_path / "cli_hm.png"
    bp.write_text(json.dumps(cand_board), encoding="utf-8")
    rp.write_text(json.dumps(ref_board), encoding="utf-8")
    pp.write_text(json.dumps(pl), encoding="utf-8")

    repo_root = str(Path(__file__).resolve().parent.parent)
    ok_proc = subprocess.run(
        [sys.executable, "-m", "pcbtwin", "place-check", str(rp)],
        capture_output=True,
        text=True,
        cwd=repo_root,
        check=False,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert json.loads(ok_proc.stdout)["hard_gate_passed"] is True

    bad_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pcbtwin",
            "place-check",
            str(bp),
            "--placements",
            str(pp),
            "--ref",
            str(rp),
            "-o",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        cwd=repo_root,
        check=False,
    )
    assert bad_proc.returncode == 2, bad_proc.stderr
    summary = json.loads(bad_proc.stdout)
    assert summary["hard_gate_passed"] is False
    assert summary["vs_reference"]["hard_collision_delta"] > 0
    assert out_json.exists()

    ren_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pcbtwin",
            "place-render",
            str(bp),
            "-o",
            str(cli_png),
            "--placements",
            str(pp),
            "--ref",
            str(rp),
            "--heatmap",
            str(cli_hm),
            "--px-per-mm",
            "12",
        ],
        capture_output=True,
        text=True,
        cwd=repo_root,
        check=False,
    )
    assert ren_proc.returncode == 0, ren_proc.stderr
    assert cli_png.exists() and cli_png.stat().st_size > 1000
    assert cli_hm.exists() and cli_hm.stat().st_size > 1000
