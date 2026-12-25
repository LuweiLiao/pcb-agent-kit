"""Regression tests for Round-20 Class-A pcbtwin fixes (A-R020-1..4)."""
from __future__ import annotations

import math

import pytest

from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.net_audit import scan_craft_defects, scan_detour_audit
from pcbtwin.checks.silk_audit import audit_silkscreen
from pcbtwin.checks.stackup import (
    audit_stackup,
    calc_diff_stripline_zdiff,
    calc_microstrip_z0,
    calc_stripline_z0,
)
from pcbtwin.core import route_check
from pcbtwin.core.easyeda import _extract_pad_dims, build_from_live_snapshot, build_from_records


# ---------------------------------------------------------------------------
# A-R020-1: Raw plated=False NPTH pad parsing (round & slotted) + cutout-check
# ---------------------------------------------------------------------------


def test_extract_pad_dims_unplated_hole_is_not_th() -> None:
    unplated_hole = {
        "layerId": 12,
        "plated": False,
        "defaultPad": {"padType": "ELLIPSE", "width": 59.0551, "height": 59.0551},
        "hole": {"holeType": "ROUND", "width": 59.0551, "height": 59.0551},
    }
    shp, w_mm, h_mm, hole_mm, is_th = _extract_pad_dims(unplated_hole)
    assert shp == "circle"
    assert w_mm == pytest.approx(1.5, abs=1e-3)
    assert h_mm == pytest.approx(1.5, abs=1e-3)
    assert hole_mm == pytest.approx(1.5, abs=1e-3)
    assert is_th is False

    unplated_smd = {
        "layerId": 1,
        "plated": False,
        "defaultPad": {"padType": "RECT", "width": 40.0, "height": 40.0},
    }
    assert _extract_pad_dims(unplated_smd)[4] is False

    plated_th = {
        "layerId": 12,
        "plated": True,
        "defaultPad": {"padType": "ELLIPSE", "width": 60.0, "height": 60.0},
        "hole": {"holeType": "ROUND", "width": 32.0, "height": 32.0},
    }
    assert _extract_pad_dims(plated_th)[4] is True


def test_easyeda_parses_round_and_slotted_plated_false_npth_pads() -> None:
    pcb_records = [
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top"}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerType": "BOT", "layerName": "Bot"}),
        (
            {"type": "POLY", "id": "bo1"},
            {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": ["R", -500.0, 500.0, 1000.0, 1000.0, 0, 0]},
        ),
        ({"type": "COMPONENT", "id": "c1"}, {"layerId": 1, "x": 0.0, "y": 0.0, "angle": 0.0}),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c1", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "c1", "key": "Footprint", "value": "fp_mod"}),
        # Board-level unplated mounting hole (round 2.3 mm ~= 90.5512 mil)
        (
            {"type": "PAD", "id": "mh1"},
            {
                "layerId": 12,
                "num": "M1",
                "netName": "",
                "plated": False,
                "centerX": -300.0,
                "centerY": 300.0,
                "padAngle": 0.0,
                "defaultPad": {"padType": "ELLIPSE", "width": 90.5512, "height": 90.5512},
                "hole": {"holeType": "ROUND", "width": 90.5512, "height": 90.5512},
            },
        ),
        # Board-level unplated slotted hole (3.0 x 1.2 mm)
        (
            {"type": "PAD", "id": "sl1"},
            {
                "layerId": 12,
                "num": "S1",
                "netName": "",
                "plated": False,
                "centerX": 200.0,
                "centerY": -200.0,
                "padAngle": 0.0,
                "defaultPad": {"padType": "OVAL", "width": 118.1102, "height": 47.2441},
                "hole": {"holeType": "SLOT", "width": 118.1102, "height": 47.2441},
            },
        ),
    ]
    footprints = {
        "fp_mod": {
            "title": "MOD_NPTH_TEST",
            "records": [
                ({"type": "CANVAS"}, {"originX": 0.0, "originY": 0.0}),
                (
                    {"type": "PAD", "id": "p1"},
                    {
                        "layerId": 1,
                        "num": "1",
                        "centerX": -50.0,
                        "centerY": 0.0,
                        "padAngle": 0.0,
                        "defaultPad": {"padType": "RECT", "width": 20.0, "height": 30.0},
                    },
                ),
                (
                    {"type": "PAD", "id": "peg1"},
                    {
                        "layerId": 12,
                        "num": "\x00",
                        "netName": "",
                        "plated": False,
                        "centerX": 100.0,
                        "centerY": 0.0,
                        "padAngle": 0.0,
                        "defaultPad": {"padType": "ELLIPSE", "width": 59.0551, "height": 59.0551},
                        "hole": {"holeType": "ROUND", "width": 59.0551, "height": 59.0551},
                    },
                ),
                (
                    {"type": "PAD", "id": "smd_np"},
                    {
                        "layerId": 1,
                        "num": "9",
                        "netName": "",
                        "plated": False,
                        "centerX": 0.0,
                        "centerY": -80.0,
                        "padAngle": 0.0,
                        "defaultPad": {"padType": "RECT", "width": 20.0, "height": 20.0},
                    },
                ),
            ],
        }
    }
    board = build_from_records(pcb_records, footprints, source="synth_npth_pad.epro2")
    holes = board.get("npth_holes") or []
    assert len(holes) == 3
    assert board["stats"]["npth_holes"] == 3
    assert "_FREE_PADS" not in board["comps"]
    # Footprint keeps 1 electrical SMD pad + 1 holeless unplated SMD pad; peg moved to npth_holes
    assert len(board["comps"]["J1"]["pads"]) == 2
    assert all(not p["th"] for p in board["comps"]["J1"]["pads"])

    slotted = next(h for h in holes if h.get("hole_shape") == "slot")
    assert slotted["slot_length"] == pytest.approx(3.0, abs=1e-2)
    assert slotted["slot_width"] == pytest.approx(1.2, abs=1e-2)

    # Track passing near the slotted NPTH tip (x = sx + 1.55 mm) triggers NPTH_CLEARANCE
    sx, sy = slotted["x"], slotted["y"]
    route = {
        "tracks": [
            {"id": "t_tip", "net": "SIG_A", "layer": "TOP", "w": 0.2, "pts": [[sx + 1.70, sy - 2.0], [sx + 1.70, sy + 2.0]]}
        ]
    }
    rep = check_cutouts(board, route, min_npth_clearance_mm=0.20, check_outline=False)
    assert rep["npth_holes_checked"] == 3
    assert rep["npth_clearance_count"] >= 1
    assert rep["ok"] is False

    # Live snapshot path also routes plated=False hole into npth_holes
    snap = {
        "layers": [{"id": 1, "name": "TopLayer"}, {"id": 2, "name": "BottomLayer"}],
        "outline": [[-500, -500], [500, -500], [500, 500], [-500, 500]],
        "components": [
            {
                "designator": "J2",
                "layer": 1,
                "x": 0,
                "y": 0,
                "rotation": 0,
                "pads": [
                    {"pin": "P", "net": "", "layer": 12, "hole": 59.0551, "plated": False, "x": 0, "y": 0, "w": 59.0551, "h": 59.0551, "shape": "circle"},
                    {"pin": "1", "net": "SIG", "layer": 1, "hole": 0, "plated": True, "x": 100, "y": 0, "w": 20, "h": 20, "shape": "rect"},
                ],
            }
        ],
    }
    bs = build_from_live_snapshot(snap, source="snap")
    assert len(bs.get("npth_holes") or []) == 1
    assert len(bs["comps"]["J2"]["pads"]) == 1


# ---------------------------------------------------------------------------
# A-R020-2: Split-ground net recognition across route_check & net_audit
# ---------------------------------------------------------------------------


def test_split_ground_and_power_classification() -> None:
    for g in ("GND", "DGND", "AGND", "PGND", "PGND2", "GNDA", "GNDD", "GND_EARTH", "CHS_GND", "GND_IN", "GND_REF1", "HVGND", "VSS", "AVSS", "DVSS", "PVSS"):
        assert route_check.is_gnd_plane_net(g) is True, g
        assert route_check.is_power(g) is True, g

    for pwr in ("D3.3", "A3.3", "BAT+", "LDO_5V", "+5V", "VDD_IO", "VBUS", "VCAP1", "VREF"):
        assert route_check.is_gnd_plane_net(pwr) is False, pwr
        assert route_check.is_power(pwr) is True, pwr

    for sig in ("GND_EN", "GND_SENSE", "PGND_SW", "3.3V_EN", "POWER_EN", "ADC_BAT", "SPI_CLK", "IO1", "DM", "DP"):
        assert route_check.is_gnd_plane_net(sig) is False, sig
        assert route_check.is_power(sig) is False, sig


def test_split_ground_skipped_by_default_and_audited_when_requested() -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": {
            "R1": {
                "pkg": "R0603",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "DGND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": -4.0, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": -4.0, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "AGND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": 4.0, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": 4.0, "ly": 0.0, "lrot": 0.0},
                ],
            },
            "R2": {
                "pkg": "R0603",
                "side": "TOP",
                "x": 0.0,
                "y": 4.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "DGND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": -4.0, "ay": 4.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": -4.0, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "AGND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": 4.0, "ay": 4.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": 4.0, "ly": 0.0, "lrot": 0.0},
                ],
            },
        },
        "nets": {"DGND": [["R1", "1", 0], ["R2", "1", 0]], "AGND": [["R1", "2", 1], ["R2", "2", 1]]},
        "tracks": [
            # Long detour on DGND with a sharp Z-kink
            ["TOP", "DGND", -4.0, 0.0, -8.5, 0.0, 0.25],
            ["TOP", "DGND", -8.5, 0.0, -8.5, 8.0, 0.25],
            ["TOP", "DGND", -8.5, 8.0, -4.0, 8.0, 0.25],
            ["TOP", "DGND", -4.0, 8.0, -4.0, 4.0, 0.25],
            ["TOP", "AGND", 4.0, 0.0, 4.0, 4.0, 0.25],
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    # route_check puts unrouted DGND/AGND into rats_gnd
    unrouted = dict(board, tracks=[])
    ck = route_check.check(unrouted, None)
    assert len(ck["rats"]) == 0
    assert len(ck["rats_gnd"]) == 2
    assert ck["summary"]["power_ratsnest_mm"] > 0
    assert ck["summary"]["signal_ratsnest_mm"] == 0.0

    # detour-audit skips DGND & AGND by default, flags DGND when skip_nets=set()
    det_def = scan_detour_audit(board, None)
    assert det_def["skip_nets"] == ["AGND", "DGND"]
    assert det_def["gnd_vias_excluded"] is True
    assert det_def["flagged_count"] == 0

    det_inc = scan_detour_audit(board, None, skip_nets=set())
    assert det_inc["gnd_vias_excluded"] is False
    assert any(r["net"] == "DGND" for r in det_inc["flagged"])

    # craft audit skips DGND & AGND by default, includes them with skip_nets=set()
    aud_def = scan_craft_defects(board, None)
    assert aud_def["gnd_included"] is False
    assert aud_def["skip_nets"] == ["AGND", "DGND"]

    aud_inc = scan_craft_defects(board, None, skip_nets=set())
    assert aud_inc["gnd_included"] is True
    assert aud_inc["skip_nets"] == []


# ---------------------------------------------------------------------------
# A-R020-3: Cross-side SILK_AMBIGUOUS_OWNER elimination
# ---------------------------------------------------------------------------


def test_silk_audit_excludes_opposite_side_th_and_unplated_pegs() -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "comps": {
            "BIG1": {
                "pkg": "CONN_TH",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "aoutline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
                "designator_label": {
                    "text": "BIG1",
                    "visible": True,
                    "side": "TOP",
                    "x": 0.0,
                    "y": 11.2,
                    "rot": 0.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
                "pads": [
                    {
                        "pin": "1",
                        "net": "N1",
                        "layers": ["TOP", "BOT"],
                        "th": True,
                        "hole": 0.9,
                        "ax": -8.0,
                        "ay": -8.0,
                        "arot": 0.0,
                        "shape": "circle",
                        "w": 1.6,
                        "h": 1.6,
                        "lx": -8.0,
                        "ly": -8.0,
                        "lrot": 0.0,
                    },
                    {
                        "pin": "PEG",
                        "net": "",
                        "layers": ["TOP", "BOT"],
                        "th": True,
                        "plated": False,
                        "hole": 1.5,
                        "ax": 8.0,
                        "ay": 8.0,
                        "arot": 0.0,
                        "shape": "circle",
                        "w": 1.5,
                        "h": 1.5,
                        "lx": 8.0,
                        "ly": 8.0,
                        "lrot": 0.0,
                    },
                ],
            },
            "R1": {
                "pkg": "R0603",
                "side": "BOT",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "designator_label": {
                    "text": "R1",
                    "visible": True,
                    "side": "BOT",
                    "x": 0.0,
                    "y": 1.1,
                    "rot": 0.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
                "pads": [
                    {"pin": "1", "net": "A", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": -0.8, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": -0.8, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "B", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 0.8, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.9, "lx": 0.8, "ly": 0.0, "lrot": 0.0},
                ],
            },
        },
        "silk_texts": [],
    }
    res = audit_silkscreen(board)
    assert res["by_rule"].get("SILK_AMBIGUOUS_OWNER", 0) == 0

    # Putting R1's BOT label directly onto BIG1's plated TH pad MUST still trigger SILK_PAD_OVERLAP
    board["comps"]["R1"]["designator_label"]["x"] = -8.0
    board["comps"]["R1"]["designator_label"]["y"] = -8.0
    res_pad = audit_silkscreen(board)
    assert res_pad["by_rule"].get("SILK_PAD_OVERLAP", 0) >= 1

    # Putting R1's BOT label directly onto BIG1's unplated NPTH peg must NOT trigger SILK_PAD_OVERLAP
    board["comps"]["R1"]["designator_label"]["x"] = 8.0
    board["comps"]["R1"]["designator_label"]["y"] = 8.0
    res_peg = audit_silkscreen(board)
    assert res_peg["by_rule"].get("SILK_PAD_OVERLAP", 0) == 0


# ---------------------------------------------------------------------------
# A-R020-4: Asymmetric/symmetric stripline accuracy & ultra-thin stackup notice
# ---------------------------------------------------------------------------


def test_stripline_impedance_matches_reference_models() -> None:
    # Symmetric stripline (h1 == h2 == 0.15, w = 0.127, t = 0.0175, er = 4.2) -> ~48.4 Ohm
    z_sym = calc_stripline_z0(0.127, 0.15, 0.15, 0.0175, 4.2)
    assert 47.0 <= z_sym <= 49.5

    # Asymmetric stripline reference points (within <3% of 2D FDM reference)
    zd_base = calc_diff_stripline_zdiff(0.16, 0.15, 0.1088, 0.55, 0.0152, 4.2)
    assert abs(zd_base - 85.07) / 85.07 < 0.03

    zd_ref = calc_diff_stripline_zdiff(0.2032, 0.2032, 0.1088, 0.55, 0.0152, 4.2)
    assert abs(zd_ref - 79.73) / 79.73 < 0.03

    dk_eff = (4.1 / 0.0994 + 4.6 / 0.55) / (1.0 / 0.0994 + 1.0 / 0.55)
    zd_016 = calc_diff_stripline_zdiff(0.16, 0.15, 0.0994, 0.55, 0.0175, dk_eff)
    assert abs(zd_016 - 85.07) / 85.07 < 0.03

    zd_018 = calc_diff_stripline_zdiff(0.18, 0.16, 0.0994, 0.55, 0.035, dk_eff)
    assert abs(zd_018 - 75.48) / 75.48 < 0.03

    with pytest.raises(ValueError):
        calc_stripline_z0(0.0, 0.1, 0.1)


def test_audit_stackup_emits_non_fatal_thin_stackup_notice() -> None:
    thin_st = {
        "source": "synth_thin.epro2",
        "format": "easyeda-layer-phys",
        "copper_layer_count": 4,
        "total_thickness_mm": 0.624,
        "impedance_profiles": [],
        "layers": [
            {"index": 1, "name": "TOP", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"index": 2, "name": "PP1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.071, "dk": 4.1},
            {"index": 3, "name": "L2", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"index": 4, "name": "CORE", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.342, "dk": 4.6},
            {"index": 5, "name": "L3", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"index": 6, "name": "PP2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.071, "dk": 4.1},
            {"index": 7, "name": "BOT", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
        ],
    }
    rep = audit_stackup(thin_st)
    assert rep["ok"] is True
    assert rep["error_count"] == 0
    assert rep["info_count"] >= 1
    notices = [f for f in rep["findings"] if f["code"] == "THIN_STACKUP_IMPEDANCE_NOTICE"]
    assert len(notices) == 1
    assert notices[0]["severity"] == "info"
    guidance = rep["reference_impedance_guidance"]
    assert guidance is not None
    w50 = guidance["estimated_50ohm_width_mm"]
    assert math.isclose(calc_microstrip_z0(w50, 0.071, 0.035, 4.1), 50.0, abs_tol=0.5)
    assert "0.15mm" in guidance["z0_at_widths_ohm"]
