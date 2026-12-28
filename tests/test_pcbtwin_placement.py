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


def test_connector_backside_shadow_active_and_th_slot_clearance():
    board = _make_clean_board()
    # Large TH-slot recessed connector on TOP (12x6 mm = 72 mm^2) with 4 TH shell pads
    board["comps"]["USB0"] = _make_comp(
        0.0,
        15.0,
        12.0,
        6.0,
        [
            {"pin": "1", "net": "VBUS", "lx": -2.0, "ly": -2.0},
            {"pin": "2", "net": "USB_DP", "lx": 0.0, "ly": -2.0},
            {"pin": "3", "net": "USB_DM", "lx": 1.0, "ly": -2.0},
            {"pin": "SH1", "net": "GND", "lx": -5.5, "ly": 1.5, "th": True, "hole": 1.2},
            {"pin": "SH2", "net": "GND", "lx": 5.5, "ly": 1.5, "th": True, "hole": 1.2},
        ],
        pkg="USB-C-RECESSED",
    )
    # 1. Tiny ESD diode on BOT >= 1.5 mm from TH slots -> allowed (0 shadow violations)
    board["comps"]["D1"] = _make_comp(
        0.0,
        13.5,
        1.0,
        0.6,
        [{"pin": "1", "net": "VBUS"}, {"pin": "2", "net": "GND"}],
        pkg="SOD-523",
        side="BOT",
    )
    rep_ok = audit_placement(board)
    assert rep_ok["engineering"]["connector_backside_shadow"]["violation_count"] == 0

    # 2. Place active regulator LDO1 on BOT under USB0 + passive R20 within 0.5 mm of TH slot SH2
    board["comps"]["LDO1"] = _make_comp(
        -1.5,
        15.5,
        2.0,
        2.0,
        [
            {"pin": "1", "net": "VBUS"},
            {"pin": "2", "net": "GND"},
            {"pin": "3", "net": "+3V3"},
            {"pin": "4", "net": "EN"},
        ],
        pkg="X2SON-4",
        comment="LDO 3V3",
        side="BOT",
    )
    board["comps"]["R20"] = _make_comp(
        4.6,
        16.5,
        1.0,
        0.6,
        [{"pin": "1", "net": "SIG_A"}, {"pin": "2", "net": "GND"}],
        pkg="R0402",
        side="BOT",
    )
    rep_bad = audit_placement(board)
    sh = rep_bad["engineering"]["connector_backside_shadow"]
    assert any(v["ref"] == "LDO1" and v["connector_ref"] == "USB0" for v in sh["active_violations"])
    assert any(v["ref"] == "R20" and v["connector_ref"] == "USB0" for v in sh["th_clearance_violations"])
    assert any(f["category"] == "CONNECTOR_BACKSIDE_SHADOW" for f in rep_bad["findings"])
    assert rep_bad["score_100"] < rep_ok["score_100"] - 5.0


def test_fixed_tp_stub_high_speed_and_general():
    board = _make_clean_board()
    # Add fixed _FREE_PADS test points: one close to U1 USB_DP, one far on USB_DM (>3mm), one far on SIG_A (>8mm)
    board["comps"]["_FREE_PADS"] = _make_comp(
        0.0,
        0.0,
        1.0,
        1.0,
        [
            {"pin": "TP1", "net": "USB_DP", "lx": 10.0, "ly": 2.0, "w": 0.9, "h": 0.9, "shape": "circle"},
            {"pin": "TP2", "net": "USB_DM", "lx": 20.0, "ly": 1.0, "w": 0.9, "h": 0.9, "shape": "circle"},
            {"pin": "TP3", "net": "SIG_A", "lx": -15.0, "ly": -15.0, "w": 0.9, "h": 0.9, "shape": "circle"},
            {"pin": "SH1", "net": "GND", "lx": -28.0, "ly": 5.0, "th": True, "hole": 0.5},
        ],
        pkg="FREE_PADS",
        side="BOT",
    )
    # _FREE_PADS pads live at exact board coordinates when lx/ly are stored on TOP
    for p in board["comps"]["_FREE_PADS"]["pads"]:
        p["ax"] = p["lx"]
        p["ay"] = p["ly"]
    board["comps"]["_FREE_PADS"]["side"] = "TOP"
    board["comps"]["_FREE_PADS"]["mirror"] = False

    rep = audit_placement(board)
    tps = rep["engineering"]["fixed_tp_stubs"]
    assert tps["tp_total"] == 3
    assert tps["tp_within_limit"] == 1
    viol_ids = {v["tp_id"]: v for v in tps["violations"]}
    assert "TP2" in viol_ids and viol_ids["TP2"]["is_high_speed"] is True and viol_ids["TP2"]["stub_mm"] > 3.0
    assert "TP3" in viol_ids and viol_ids["TP3"]["is_high_speed"] is False and viol_ids["TP3"]["stub_mm"] > 8.0
    assert any(f["category"] == "FIXED_TP_STUB" and f["ref"] == "TP2" for f in rep["findings"])


def test_board_balance_and_double_sided_stacking():
    board = _make_clean_board()
    # Clean board has no opposite-side stacking -> not imbalanced
    rep_clean = audit_placement(board)
    assert rep_clean["engineering"]["board_balance"]["imbalanced"] is False

    # Move all interior parts to top half (y >= +6) leaving bottom 65% empty AND stack BOT parts under TOP parts
    pl = {
        "U2": {"x": -14.0, "y": 14.0},
        "L1": {"x": -8.5, "y": 14.0},
        "U1": {"x": 6.0, "y": 13.0},
        "C1": {"x": 0.7, "y": 15.0},
        "Y1": {"x": -0.5, "y": 11.0},
        "U3": {"x": 21.0, "y": 14.0},
    }
    board["comps"]["R50"] = _make_comp(6.0, 13.0, 2.0, 1.0, [{"pin": "1", "net": "SIG_A"}], pkg="R0402", side="BOT")
    board["comps"]["R51"] = _make_comp(6.0, 14.5, 2.0, 1.0, [{"pin": "1", "net": "SIG_B"}], pkg="R0402", side="BOT")
    rep_imb = audit_placement(board, placements=pl)
    bal = rep_imb["engineering"]["board_balance"]
    assert bal["max_empty_band_frac"] >= 0.50
    assert bal["opposite_side_overlap_count"] >= 2
    assert bal["imbalanced"] is True
    assert any(f["category"] == "BOARD_BALANCE" for f in rep_imb["findings"])
    assert rep_imb["score_100"] < rep_clean["score_100"]


def test_fastener_envelope_metric_parsing_and_render(tmp_path: Path):
    board = _make_clean_board()
    # Two M1.2 SMD nuts on TOP spaced 3.0 mm apart -> M1.2 head is 2.4 mm -> NO head overlap!
    board["comps"]["H1"] = _make_comp(
        -20.0, -15.0, 2.3, 2.3, [{"pin": "1", "net": "GND", "hole": 1.85, "th": True}], pkg="SMD_NUT_M1.2"
    )
    board["comps"]["H2"] = _make_comp(
        -17.0, -15.0, 2.3, 2.3, [{"pin": "1", "net": "GND", "hole": 1.85, "th": True}], pkg="SMD_NUT_M1.2"
    )
    rep_ok = audit_placement(board)
    fe_ok = rep_ok["mechanical"]["fastener_envelope"]
    h1_info = next(f for f in fe_ok["fasteners"] if f["ref"] == "H1")
    assert h1_info["fastener_spec"] == "M1.2"
    assert abs(h1_info["head_dia_mm"] - 2.4) < 0.05
    assert fe_ok["head_overlaps"] == []

    # Two M3 fasteners on TOP spaced 4.0 mm apart (< 5.5 mm sum of radii) AND protruding edge
    board["comps"]["MH2"] = _make_comp(
        28.5, -18.5, 3.2, 3.2, [{"pin": "1", "net": "", "hole": 3.2, "th": True, "plated": False}], pkg="HOLE_M3"
    )
    board["comps"]["MH3"] = _make_comp(
        24.5, -18.5, 3.2, 3.2, [{"pin": "1", "net": "", "hole": 3.2, "th": True, "plated": False}], pkg="HOLE_M3"
    )
    rep_bad = audit_placement(board)
    fe_bad = rep_bad["mechanical"]["fastener_envelope"]
    assert any({o["ref_a"], o["ref_b"]} == {"MH2", "MH3"} for o in fe_bad["head_overlaps"])
    assert any(p["ref"] == "MH2" for p in fe_bad["head_protrusions"])
    assert any(f["category"] == "FASTENER_ENVELOPE" for f in rep_bad["findings"])

    # Confirm render works with parsed realistic fastener diameters
    out_png = tmp_path / "fasteners.png"
    rinfo = render_placement_comparison(board, out_png, px_per_mm=12.0)
    assert out_png.exists() and rinfo["width"] > 0


def test_deterministic_crossings_dnp_aligned_vs_ref_refined_power_sw_and_3d_edge_align():
    # 1. Refined POWER_SW: tiny SOT-563 signal/CC switch MOSFET is NOT POWER_SW
    sig_fet = _make_comp(
        0, 0, 1.6, 1.2,
        [{"pin": "1", "net": "CC_EN"}, {"pin": "2", "net": "CC1"}, {"pin": "3", "net": "GND"}],
        pkg="SOT-563-6_L1.6-W1.2",
        comment="EM6K34T2CR",
    )
    assert classify_component_zone("Q1", sig_fet) == "PASSIVE"
    # Real buck/power MOSFET on SW/VIN still classifies as POWER_SW
    pwr_fet = _make_comp(
        0, 0, 5.0, 6.0,
        [{"pin": "1", "net": "VIN"}, {"pin": "2", "net": "SW"}, {"pin": "3", "net": "GATE"}],
        pkg="DFN5X6",
        comment="POWER MOSFET",
    )
    assert classify_component_zone("Q2", pwr_fet) == "POWER_SW"

    # 2. Deterministic ratsnest_crossings invariant to component/pad dict insertion order
    board_a = _make_clean_board()
    for idx, (x, y) in enumerate([(0, 8), (0, 14), (-3, 11), (3, 11), (1, 9), (1, 13)]):
        net = "NET_G1" if idx < 2 else ("NET_G2" if idx < 4 else "NET_G1")
        board_a["comps"][f"RX{idx}"] = _make_comp(x, y, 1.0, 1.0, [{"pin": "1", "net": net}], pkg="R0402")
    board_b = copy.deepcopy(board_a)
    board_b["comps"] = dict(reversed(list(board_b["comps"].items())))
    for c in board_b["comps"].values():
        c["pads"] = list(reversed(c["pads"]))
    rep_a = audit_placement(board_a)
    rep_b = audit_placement(board_b)
    assert rep_a["routability"]["ratsnest_crossings"] == rep_b["routability"]["ratsnest_crossings"]
    assert rep_a["score_100"] == rep_b["score_100"]

    # 3. DNP-aligned vs_reference reports both matched_active and all_components cleanly
    ref = _make_clean_board()
    ref["comps"]["R_DNP"] = _make_comp(15.0, -10.0, 1.0, 0.5, [{"pin": "1", "net": "SIG_A"}, {"pin": "2", "net": "SIG_B"}], dnp=True)
    cand = copy.deepcopy(ref)
    cand["comps"]["R_DNP"]["dnp"] = False  # blind starter stripped dnp
    rep_vs = audit_placement(cand, ref_board=ref)
    vs = rep_vs["vs_reference"]
    assert vs["dnp_aligned"] is True
    assert vs["dnp_mismatch_count"] == 1
    assert vs["matched_active"]["hpwl_ratio"] == 1.0
    assert vs["all_components"]["hpwl_ratio"] == 1.0

    # 4. Recessed connector 3D envelope metadata restores edge_aligned=True
    board_3d_conn = _make_clean_board()
    # Pad-row aoutline is 1.8x9.0 mm centered at x=23.5 (edge x=30.0 -> raw edge_dist=5.6 mm > 3.0 mm)
    # 3D shell depth is 7.0 mm -> effective edge_dist = 5.6 - (7.0 - 1.8) = 0.4 mm <= 3.0 mm
    board_3d_conn["comps"]["USB2"] = _make_comp(
        23.5, 0.0, 1.8, 9.0,
        [{"pin": "1", "net": "USB_DP"}, {"pin": "2", "net": "USB_DM"}],
        pkg="USB-C-RECESSED",
    )
    board_3d_conn["comps"]["USB2"]["model_size_mm"] = [9.0, 7.0, 3.2]
    rep_3d_conn = audit_placement(board_3d_conn)
    u2_det = next(d for d in rep_3d_conn["engineering"]["connector_details"] if d["ref"] == "USB2")
    assert u2_det["raw_edge_dist_mm"] > 5.0
    assert u2_det["edge_dist_mm"] <= 1.0
    assert u2_det["edge_aligned"] is True
    assert u2_det["edge_aligned_source"] == "3d_model_envelope"
