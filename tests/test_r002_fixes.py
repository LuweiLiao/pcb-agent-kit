"""Regression unit tests for R002 pcbtwin fixes (A1, A2, A3, A4, A5)."""
from __future__ import annotations

import json
import os
import zipfile
from pathlib import Path

import pytest

from pcbtwin.checks._geom import iter_merged_primitives, region_polygon
from pcbtwin.checks.clearance import check_clearance
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.core import easyeda, route_check

_RAW_OSHWHUB = Path(os.environ["PCBTWIN_OSHWHUB_DIR"]) if os.environ.get("PCBTWIN_OSHWHUB_DIR") else (
    Path(__file__).resolve().parents[3] / "raw_oshwhub"
)


def _line(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def _rect_ring(x0: float, y0: float, x1: float, y1: float, *, cw: bool = False) -> list:
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    if cw:
        pts = list(reversed(pts))
    out: list = [pts[0][0], pts[0][1], "L"]
    for x, y in pts[1:]:
        out.extend([x, y])
    out.extend([pts[0][0], pts[0][1]])
    return out


# ===========================================================================
# A1: EasyEDA Device->Footprint fallback, CANVAS origin, missing count, POUR/POURED
# ===========================================================================


def test_a1_device_fallback_canvas_origin_and_missing_footprint_count(tmp_path: Path) -> None:
    # Footprint with non-zero CANVAS origin (-100, -50 mil) and pad at (-100, -50) -> local (0, 0)
    fp_doc = [
        _line("DOCHEAD", "dh_fp", 1, {"docType": "FOOTPRINT", "uuid": "fp_off"}),
        _line("META", "meta_fp", 2, {"title": "OFFSET_1P"}),
        _line("CANVAS", "canv_fp", 3, {"originX": -100.0, "originY": -50.0, "unit": "mm"}),
        _line(
            "PAD",
            "p1",
            4,
            {
                "layerId": 1,
                "num": "1",
                "centerX": -100.0,
                "centerY": -50.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 20.0, "height": 20.0},
            },
        ),
        _line(
            "LINE",
            "silk1",
            5,
            {"layerId": 3, "startX": -120.0, "startY": -70.0, "endX": -80.0, "endY": -30.0},
        ),
    ]
    # Device referencing fp_off via META.attributes.Footprint
    dev_ok = [
        _line("DOCHEAD", "dh_d1", 1, {"docType": "DEVICE", "uuid": "dev_ok"}),
        _line("META", "meta_d1", 2, {"title": "DEV_OK", "attributes": {"Footprint": "fp_off"}}),
    ]
    # Device whose title matches footprint title (fallback when Footprint attribute is empty)
    dev_title = [
        _line("DOCHEAD", "dh_d2", 1, {"docType": "DEVICE", "uuid": "dev_title"}),
        _line("META", "meta_d2", 2, {"title": "OFFSET_1P", "attributes": {}}),
    ]
    # Device referencing non-existent footprint -> must increment missing_footprints
    dev_miss = [
        _line("DOCHEAD", "dh_d3", 1, {"docType": "DEVICE", "uuid": "dev_miss"}),
        _line("META", "meta_d3", 2, {"title": "DEV_MISS", "attributes": {"Footprint": "fp_gone"}}),
    ]
    # PCB: 0..1000 mil square, center = (500, 500) mil
    pcb_doc = [
        _line("DOCHEAD", "dh_pcb", 1, {"docType": "PCB", "uuid": "pcb_1"}),
        _line("META", "meta_pcb", 2, {"title": "A1Test"}),
        _line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _line("LAYER", '["LAYER",2]', 4, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True}),
        _line("POLY", "bo", 5, {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": _rect_ring(0, 0, 1000, 1000)}),
        # U1 uses Device->Footprint UUID
        _line("COMPONENT", "c1", 6, {"layerId": 1, "x": 500.0, "y": 500.0, "angle": 0.0}),
        _line("ATTR", "a1d", 7, {"parentId": "c1", "key": "Designator", "value": "U1"}),
        _line("ATTR", "a1v", 8, {"parentId": "c1", "key": "Device", "value": "dev_ok"}),
        # U2 uses Device->title fallback
        _line("COMPONENT", "c2", 9, {"layerId": 1, "x": 600.0, "y": 500.0, "angle": 0.0}),
        _line("ATTR", "a2d", 10, {"parentId": "c2", "key": "Designator", "value": "U2"}),
        _line("ATTR", "a2v", 11, {"parentId": "c2", "key": "Device", "value": "dev_title"}),
        # U3 has Device with missing footprint -> missing_footprints must be 1
        _line("COMPONENT", "c3", 12, {"layerId": 1, "x": 700.0, "y": 500.0, "angle": 0.0}),
        _line("ATTR", "a3d", 13, {"parentId": "c3", "key": "Designator", "value": "U3"}),
        _line("ATTR", "a3v", 14, {"parentId": "c3", "key": "Device", "value": "dev_miss"}),
    ]
    epro2 = tmp_path / "a1_test.epro2"
    with zipfile.ZipFile(epro2, "w") as zf:
        zf.writestr("proj.epru", "\n".join(fp_doc + dev_ok + dev_title + dev_miss + pcb_doc) + "\n")

    board = easyeda.build(epro2)
    assert len(board["comps"]["U1"]["pads"]) == 1
    assert board["comps"]["U1"]["pkg"] == "OFFSET_1P"
    # CANVAS origin (-100, -50) subtracted from pad (-100, -50) -> placed exactly at board center (0, 0)
    assert abs(board["comps"]["U1"]["pads"][0]["ax"]) < 1e-4
    assert abs(board["comps"]["U1"]["pads"][0]["ay"]) < 1e-4
    assert len(board["comps"]["U2"]["pads"]) == 1
    assert abs(board["comps"]["U2"]["pads"][0]["ax"] - 100.0 * easyeda.MIL) < 1e-3
    assert len(board["comps"]["U3"]["pads"]) == 0
    assert board["stats"]["missing_footprints"] == 1


def test_a1_pour_poured_scale_detection_islands_and_holes(tmp_path: Path) -> None:
    # Board outline 0..1000 mil (center 500,500 mil = 12.7,12.7 mm)
    # POUR p1 (10*mil POURED): outer 100..500 x 100..500 mil with hole 200..400 x 200..400 mil
    #   AND nested island 250..350 x 250..350 mil inside the hole (CCW/CW mixed!)
    #   AND separate outer island 600..900 x 100..400 mil in the SAME pourFill!
    # POUR p2 (1*mil POURED): 100..400 x 600..900 mil with hole 200..300 x 700..800 mil
    pcb_doc = [
        _line("DOCHEAD", "dh_pcb", 1, {"docType": "PCB", "uuid": "pcb_pour"}),
        _line("META", "meta_pcb", 2, {"title": "PourTest"}),
        _line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _line("LAYER", '["LAYER",15]', 4, {"layerId": 15, "layerType": "SIGNAL", "layerName": "In1", "use": True}),
        _line("LAYER", '["LAYER",2]', 5, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True}),
        _line("POLY", "bo", 6, {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": _rect_ring(0, 0, 1000, 1000)}),
        _line(
            "POUR",
            "p1",
            7,
            {
                "layerId": 15,
                "netName": "GND",
                "pourType": {"pourType": "SOLID", "fineness": 0},
                "path": [_rect_ring(100, 100, 900, 500)],
            },
        ),
        _line(
            "POURED",
            '["POURED","p1"]',
            8,
            {
                "pourFill": [
                    {
                        "id": "f0",
                        "fill": True,
                        "strokeWidth": 0,
                        "path": [
                            _rect_ring(10, 10, 50, 50, cw=True),    # outer shell 1
                            _rect_ring(20, 20, 40, 40, cw=False),   # hole in shell 1
                            _rect_ring(25, 25, 35, 35, cw=True),    # island inside hole
                            _rect_ring(60, 10, 90, 40, cw=True),    # disjoint outer shell 2
                        ],
                    },
                    {
                        "id": "f_spoke",
                        "fill": False,
                        "strokeWidth": 1,
                        "path": [[20, 30, "L", 15, 30]],
                    },
                ]
            },
        ),
        _line(
            "POUR",
            "p2",
            9,
            {
                "layerId": 1,
                "netName": "VCC",
                "pourType": "SOLID",
                "path": [_rect_ring(100, 600, 400, 900)],
            },
        ),
        _line(
            "POURED",
            '["POURED","p2"]',
            10,
            {
                "pourFill": [
                    {
                        "id": "f1",
                        "fill": True,
                        "strokeWidth": 0,
                        "path": [
                            _rect_ring(100, 600, 400, 900, cw=False),
                            _rect_ring(200, 700, 300, 800, cw=True),
                        ],
                    }
                ]
            },
        ),
    ]
    epro2 = tmp_path / "pour_test.epro2"
    with zipfile.ZipFile(epro2, "w") as zf:
        zf.writestr("pour.epru", "\n".join(pcb_doc) + "\n")

    board = easyeda.build(epro2)
    assert board["stats"]["pours_decoded"] == 2
    gnd_regs = [r for r in board["regions"] if r[0] == "L2" and r[1] == "GND"]
    vcc_regs = [r for r in board["regions"] if r[0] == "TOP" and r[1] == "VCC"]
    assert len(gnd_regs) == 3  # shell 1 + nested island + disjoint shell 2
    assert sum(len(r[3]) for r in gnd_regs) == 1  # only shell 1 has the hole
    assert len(vcc_regs) == 1
    assert len(vcc_regs[0][3]) == 1

    # Verify clearance check sees the hole inside shell 1 (not filled solid!)
    # Shell 1 center is (300, 300) mil -> offset from (500, 500) mil = (-200, -200) mil = (-5.08, -5.08) mm
    # Nested island is (250..350 mil); place a foreign via between hole wall (200 mil) and nested island (250 mil):
    # x = 225 mil -> (-275 mil) = -6.985 mm, y = -5.08 mm; hole width gap is 50 mil = 1.27 mm -> clear for 0.3 mm via!
    board["vias"].append([-6.985, -5.08, 0.30, 0.15, "SIG_IN_HOLE", "TOP", "BOT"])
    clr = check_clearance(board, min_clearance_mm=0.10)
    assert clr["ok"] is True
    assert clr["short_count"] == 0


@pytest.mark.skipif(not _RAW_OSHWHUB.exists(), reason="raw_oshwhub fixtures unavailable")
def test_a1_real_oshwhub_boards_regression() -> None:
    # 1. pocketservo.epro2
    b_ps = easyeda.build(_RAW_OSHWHUB / "pocketservo.epro2", pcb_index=0)
    assert b_ps["stats"]["missing_footprints"] == 0
    assert [r for r, c in b_ps["comps"].items() if not c["pads"]] == []
    expected_pads = {"U1": 64, "U7": 9, "USB": 20, "CN2": 5, "H1": 14, "CN11": 4, "CN12": 8}
    for ref, cnt in expected_pads.items():
        assert len(b_ps["comps"][ref]["pads"]) == cnt, f"{ref} expected {cnt} pads"
    assert b_ps["stats"]["pours_decoded"] == 48
    assert len(b_ps["regions"]) >= 48
    clr_ps = check_clearance(b_ps, min_clearance_mm=0.10)
    assert clr_ps["ok"] is True
    assert clr_ps["short_count"] == 0

    # 2. typec_hdmi_pd.epro2 (previously missing 52 comps)
    b_tc = easyeda.build(_RAW_OSHWHUB / "typec_hdmi_pd.epro2", pcb_index=0)
    assert len(b_tc["comps"]) == 109
    assert b_tc["stats"]["missing_footprints"] == 0
    assert [r for r, c in b_tc["comps"].items() if not c["pads"]] == []
    clr_tc = check_clearance(b_tc, min_clearance_mm=0.10)
    assert clr_tc["ok"] is True
    assert clr_tc["short_count"] == 0

    # 3. usb_pd_sniffer_v2.epro2 (backward compatibility, zero regression)
    b_sn = easyeda.build(_RAW_OSHWHUB / "usb_pd_sniffer_v2.epro2", pcb_index=1)
    assert len(b_sn["comps"]) == 47
    assert b_sn["stats"]["missing_footprints"] == 0
    assert [r for r, c in b_sn["comps"].items() if not c["pads"]] == []
    clr_sn = check_clearance(b_sn, min_clearance_mm=0.10)
    assert clr_sn["ok"] is True
    assert clr_sn["short_count"] == 0


# ===========================================================================
# A4: Hole-aware region geometry & clearance checking
# ===========================================================================


def test_a4_regions_with_holes_clearance_and_degenerate_hole_filtering() -> None:
    outer = [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]]
    hole = [[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]
    degen_hole = [[2.0, 2.0], [3.0, 2.0]]  # < 3 points -> must be safely dropped
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [
            ["L2", "GND", outer, [hole, degen_hole]],
        ],
    }
    route_ok = {
        "vias": [{"id": "v_center", "net": "SIG1", "x": 0.0, "y": 0.0, "d": 0.50, "h": 0.25}],
        "regions": [
            {
                "id": "r_dict",
                "layer": "L3",
                "net": "PWR",
                "pts": [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
                "holes": [hole, degen_hole],
            }
        ],
    }
    _, _, _, merged_regs = iter_merged_primitives(board, route_ok)
    assert len(merged_regs) == 2
    assert len(merged_regs[0]["holes"]) == 1
    assert len(merged_regs[1]["holes"]) == 1
    assert abs(region_polygon(merged_regs[0]).area - (100.0 - 4.0)) < 1e-4

    # Foreign via centered inside 2x2 mm hole -> clearance = 0.75 mm >= 0.10 mm
    clr_ok = check_clearance(board, route_ok, min_clearance_mm=0.10)
    assert clr_ok["ok"] is True
    assert clr_ok["short_count"] == 0

    # Foreign via pushed close to hole wall (wall at x=1.0; via center at x=0.70, r=0.25 -> gap=0.05 < 0.10)
    route_bad = {
        "vias": [{"id": "v_near", "net": "SIG1", "x": 0.70, "y": 0.0, "d": 0.50, "h": 0.25}]
    }
    clr_bad = check_clearance(board, route_bad, min_clearance_mm=0.10)
    assert clr_bad["ok"] is False
    assert clr_bad["clearance_violation_count"] == 1
    assert abs(clr_bad["clearance_violations"][0]["distance_mm"] - 0.05) < 1e-3


# ===========================================================================
# A3: Route connectivity inside solid regions, respecting holes & L2 GND
# ===========================================================================


def test_a3_region_interior_connectivity_holes_and_gnd_symmetry() -> None:
    def _pad(pin: str, net: str, ax: float, ay: float, *, layers: list[str]) -> dict:
        return {
            "pin": pin,
            "net": net,
            "layers": layers,
            "th": len(layers) > 1,
            "hole": 0.2 if len(layers) > 1 else 0.0,
            "ax": ax,
            "ay": ay,
            "arot": 0.0,
            "shape": "rect",
            "w": 0.4,
            "h": 0.4,
            "lx": ax,
            "ly": ay,
            "lrot": 0.0,
        }

    # Solid PWR rectangle [-5,5]x[-5,5] with hole [-1,1]x[-1,1] on TOP;
    # Two pads strictly inside solid copper (avoiding boundary and centroid spokes!) -> connected
    # Third pad strictly inside the hole (0, 0) -> NOT connected!
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": {
            "U1": {
                "x": 0,
                "y": 0,
                "rot": 0,
                "mirror": False,
                "vrot": 0,
                "pads": [
                    _pad("1", "PWR", -3.2, -1.7, layers=["TOP"]),
                    _pad("2", "PWR", 3.4, 2.1, layers=["TOP"]),
                    _pad("3", "GND", -3.5, 3.5, layers=["TOP"]),
                    _pad("4", "GND", 3.5, -3.5, layers=["TOP"]),
                    _pad("5", "GND", 3.5, 3.5, layers=["TOP"]),
                ],
            }
        },
        "regions": [
            [
                "TOP",
                "PWR",
                [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
                [[[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]],
            ],
            [
                "L2",
                "GND",
                [[-6.0, -6.0], [6.0, -6.0], [6.0, 6.0], [-6.0, 6.0]],
                [[[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]],
            ],
        ],
        "tracks": [],
        "arcs": [],
        "vias": [
            [-3.5, 3.5, 0.35, 0.20, "GND", "TOP", "BOT"],
            [3.5, -3.5, 0.35, 0.20, "GND", "TOP", "BOT"],
            [3.5, 3.5, 0.35, 0.20, "GND", "TOP", "BOT"],
        ],
    }
    ck = route_check.check(board, None)
    assert ck["net_map"]["PWR"] == "done"
    assert ck["net_map"]["GND"] == "done"
    assert len(ck["rats"]) == 0
    assert len(ck["rats_gnd"]) == 0

    # Adding a PWR pad strictly inside the hole (0, 0) must show PWR as disconnected ('part')
    board["comps"]["U1"]["pads"].append(_pad("6", "PWR", 0.0, 0.0, layers=["TOP"]))
    ck_hole = route_check.check(board, None)
    assert ck_hole["net_map"]["PWR"] == "part"
    assert len(ck_hole["rats"]) == 1


# ===========================================================================
# A2: Same-component TH pad drill-to-drill downgraded to warning
# ===========================================================================


def test_a2_same_component_th_drill_downgraded_while_via_and_cross_comp_stay_error() -> None:
    def _th(pin: str, net: str, ax: float, ay: float, hole: float = 0.30) -> dict:
        return {
            "pin": pin,
            "net": net,
            "layers": ["TOP", "L2", "L3", "BOT"],
            "th": True,
            "hole": hole,
            "ax": ax,
            "ay": ay,
            "arot": 0.0,
            "shape": "circle",
            "w": hole + 0.2,
            "h": hole + 0.2,
            "lx": ax,
            "ly": ay,
            "lrot": 0.0,
        }

    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": {
            "J1": {"x": 0, "y": 0, "rot": 0, "mirror": False, "vrot": 0, "pads": [_th("1", "GND", 0.0, 0.0), _th("2", "GND", 0.45, 0.0)]},
            "J2": {"x": 5, "y": 0, "rot": 0, "mirror": False, "vrot": 0, "pads": [_th("1", "GND", 5.0, 0.0)]},
            "J3": {"x": 5.45, "y": 0, "rot": 0, "mirror": False, "vrot": 0, "pads": [_th("1", "GND", 5.45, 0.0)]},
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    # Case 1: only same-component J1.1 vs J1.2 -> warning, error_count=0
    b_same = dict(board, comps={"J1": board["comps"]["J1"]})
    r_same = check_fab_dfm(b_same, min_hole_gap_mm=0.20)
    assert r_same["error_count"] == 0
    assert r_same["warning_count"] == 1
    assert r_same["violations"][0]["same_component"] is True
    assert r_same["violations"][0]["severity"] == "warning"

    # Case 2: cross-component J2.1 vs J3.1 -> stays error
    b_cross = dict(board, comps={"J2": board["comps"]["J2"], "J3": board["comps"]["J3"]})
    r_cross = check_fab_dfm(b_cross, min_hole_gap_mm=0.20)
    assert r_cross["error_count"] == 1
    assert r_cross["violations"][0]["severity"] == "error"

    # Case 3: via near TH pad -> stays error
    b_via = dict(b_same, vias=[{"id": "v1", "net": "GND", "x": 0.0, "y": 0.45, "d": 0.5, "h": 0.3}])
    r_via = check_fab_dfm(b_via, min_hole_gap_mm=0.20)
    assert r_via["error_count"] >= 1
    assert any(v["severity"] == "error" and "via:v1" in (v["a"], v["b"]) for v in r_via["violations"])


# ===========================================================================
# A5: Split power pad edge vias from fine-pitch SMD nibbling & drill clustering
# ===========================================================================


def test_a5_split_power_pad_edge_via_and_asymmetric_drill_diameter_filter() -> None:
    def _smd(pin: str, net: str, ax: float, ay: float, w: float, h: float) -> dict:
        return {
            "pin": pin,
            "net": net,
            "layers": ["TOP"],
            "th": False,
            "hole": 0.0,
            "ax": ax,
            "ay": ay,
            "arot": 0.0,
            "shape": "rect",
            "w": w,
            "h": h,
            "lx": ax,
            "ly": ay,
            "lrot": 0.0,
        }

    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20, -20], [20, -20], [20, 20], [-20, 20]],
        "comps": {
            "U1": {
                "x": 0,
                "y": 0,
                "rot": 0,
                "mirror": False,
                "vrot": 0,
                "pads": [
                    # Fine-pitch signal pin -> MUST stay HIGH NIBBLING_VIA
                    _smd("1", "SIG_FP", 0.0, 0.0, 0.30, 2.00),
                    # Large thermal/power pad -> MUST become INFO POWER_PAD_EDGE_VIA
                    _smd("EP", "DCBUS", 8.0, 0.0, 2.00, 2.50),
                ],
            }
        },
        "tracks": [
            # Micro-hop dual via on VB_SIG (same drill 0.20 mm, 0.42 mm apart, no regions) -> HIGH
            ["TOP", "VB_SIG", -10.0, 0.0, -8.0, 0.0, 0.15],
            ["BOT", "VB_SIG", -7.6, 0.0, -5.0, 0.0, 0.15],
            # Branch tap from parallel stitching array on DCBUS (shared TOP/L2/BOT regions) -> NOT flagged
            ["L3", "DCBUS", 10.0, 5.0, 14.0, 5.0, 0.25],
        ],
        "arcs": [],
        "vias": [
            {"id": "v_fp", "net": "SIG_FP", "x": 0.0, "y": 0.90, "d": 0.36, "h": 0.20},
            {"id": "v_ep", "net": "DCBUS", "x": 8.0, "y": 1.20, "d": 0.60, "h": 0.30},
            # Mismatched drill diameters near each other (0.30 vs 0.20, diff=0.10 > 0.06) -> NOT clustered
            {"id": "v_m1", "net": "PWR_MIX", "x": -5.0, "y": 8.0, "d": 0.60, "h": 0.30},
            {"id": "v_m2", "net": "PWR_MIX", "x": -4.4, "y": 8.0, "d": 0.40, "h": 0.20},
            # Genuine micro-hop dual via (0.20 vs 0.20)
            {"id": "v_vb1", "net": "VB_SIG", "x": -8.0, "y": 0.0, "d": 0.36, "h": 0.20},
            {"id": "v_vb2", "net": "VB_SIG", "x": -7.6, "y": 0.0, "d": 0.36, "h": 0.20},
            # Parallel power stitching pair with single L3 branch tap
            {"id": "v_pw1", "net": "DCBUS", "x": 9.3, "y": 5.0, "d": 0.60, "h": 0.30},
            {"id": "v_pw2", "net": "DCBUS", "x": 10.0, "y": 5.0, "d": 0.60, "h": 0.30},
        ],
        "regions": [
            ["TOP", "DCBUS", [[7.0, 3.0], [12.0, 3.0], [12.0, 7.0], [7.0, 7.0]], []],
            ["L2", "DCBUS", [[7.0, 3.0], [12.0, 3.0], [12.0, 7.0], [7.0, 7.0]], []],
            ["BOT", "DCBUS", [[7.0, 3.0], [12.0, 3.0], [12.0, 7.0], [7.0, 7.0]], []],
            ["TOP", "PWR_MIX", [[-7.0, 6.0], [-2.0, 6.0], [-2.0, 10.0], [-7.0, 10.0]], []],
        ],
    }
    res = scan_craft_defects(board, None)
    assert res["summary"].get("NIBBLING_VIA") == 1
    assert res["summary"].get("POWER_PAD_EDGE_VIA") == 1
    assert res["defect_summary"].get("NIBBLING_VIA") == 1
    assert "POWER_PAD_EDGE_VIA" not in res["defect_summary"]
    assert res["info_total"] == 1

    nibs = [f for f in res["findings"] if f["kind"] == "NIBBLING_VIA"]
    assert nibs[0]["severity"] == "HIGH" and nibs[0]["net"] == "SIG_FP"

    pows = [f for f in res["findings"] if f["kind"] == "POWER_PAD_EDGE_VIA"]
    assert pows[0]["severity"] == "INFO" and pows[0]["net"] == "DCBUS"

    asyms = [f for f in res["findings"] if f["kind"] == "ASYMMETRIC_DUAL_VIA"]
    assert all(f["net"] == "VB_SIG" and f["severity"] == "HIGH" for f in asyms)
    assert len(asyms) == 2  # TOP and BOT
