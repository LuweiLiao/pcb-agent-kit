"""Synthetic regression tests for R018 pcbtwin fixes:
- A-R018-1: EasyEDA negative-plane LAYER_FILL decoding (0.1 deg arcs, holes/antipads, layerId fallback, layer_type='PLANE')
- A-R018-2: Strictly bounded port-letter Ethernet/EtherCAT differential auto-pairing (TXPA/TXNA..RXPD/RXND)
- A-R018-3: Zero-length degenerate LINE guard in easyeda.build_from_records (metadata/warnings recorded, net_audit DEGENERATE_SEG untouched)
"""
from __future__ import annotations

import math

from shapely.geometry import Point

from pcbtwin.checks._geom import region_polygon
from pcbtwin.checks.clearance import check_clearance
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.core import easyeda


def _mil(mm: float) -> float:
    return mm / easyeda.MIL


def _rect_outline_record(w_mm: float = 20.0, h_mm: float = 20.0) -> tuple[dict, dict]:
    hw, hh = _mil(w_mm / 2.0), _mil(h_mm / 2.0)
    return (
        {"type": "POLY", "id": "outline_1"},
        {
            "layerId": easyeda.LAYER_OUTLINE,
            "polyType": "BOARD_OUTLINE",
            "path": [-hw, -hh, "L", hw, -hh, hw, hh, -hw, hh, -hw, -hh],
        },
    )


def _plane_layers() -> list[tuple[dict, dict]]:
    return [
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerId": 1, "layerType": "TOP", "layerName": "Top Layer", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",15]'}, {"layerType": "PLANE", "layerName": "Inner1", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",16]'}, {"layerId": 16, "layerType": "SIGNAL", "layerName": "Inner2", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
    ]


def test_negative_plane_layer_fill_holes_antipads_and_no_false_dead_end_via() -> None:
    # Outer 19x19 mm rounded rectangle (corner radius 1 mm) using EasyEDA LAYER_FILL 0.1-deg arcs (-900).
    x0, y0, x1, y1, cr = -9.5, -9.5, 9.5, 9.5, 1.0
    outer_path = [
        _mil(x0), _mil(y0 + cr),
        "L", _mil(x0), _mil(y1 - cr),
        "ARC", -900, _mil(x0 + cr), _mil(y1),
        "L", _mil(x1 - cr), _mil(y1),
        "ARC", -900, _mil(x1), _mil(y1 - cr),
        "L", _mil(x1), _mil(y0 + cr),
        "ARC", -900, _mil(x1 - cr), _mil(y0),
        "L", _mil(x0 + cr), _mil(y0),
        "ARC", -900, _mil(x0), _mil(y0 + cr),
    ]
    # Antipad 1: circular hole around foreign SIG1 via at (4.0, 0.0) with radius 0.6 mm (two 1800 tenth-deg semicircles).
    sx, sy, sr = 4.0, 0.0, 0.6
    hole_sig = [
        _mil(sx - sr), _mil(sy),
        "ARC", 1800, _mil(sx + sr), _mil(sy),
        "ARC", 1800, _mil(sx - sr), _mil(sy),
    ]
    # Antipad 2: four 900 tenth-deg quarter-arcs around (-4.0, 0.0) with radius 0.8 mm containing a GND spoke island.
    gx, gy, gr = -4.0, 0.0, 0.8
    hole_gnd = [
        _mil(gx), _mil(gy - gr),
        "ARC", 900, _mil(gx + gr), _mil(gy),
        "ARC", 900, _mil(gx), _mil(gy + gr),
        "ARC", 900, _mil(gx - gr), _mil(gy),
        "ARC", 900, _mil(gx), _mil(gy - gr),
    ]
    # Thermal island inside hole_gnd around (-4.0, 0.0) touching GND via (-4.0, 0.0).
    spoke_island = [
        _mil(gx - 0.35), _mil(gy - 0.15),
        "L", _mil(gx + 0.35), _mil(gy - 0.15),
        _mil(gx + 0.35), _mil(gy + 0.15),
        _mil(gx - 0.35), _mil(gy + 0.15),
        _mil(gx - 0.35), _mil(gy - 0.15),
    ]

    pcb_records = [
        *_plane_layers(),
        _rect_outline_record(20.0, 20.0),
        # GND stitching via anchored on TOP track + L2 negative plane (must NOT be DEAD_END_VIA).
        ({"type": "VIA", "id": "v_gnd_1"}, {"centerX": 0.0, "centerY": 0.0, "viaDiameter": _mil(0.45), "holeDiameter": _mil(0.20), "netName": "GND"}),
        ({"type": "LINE", "id": "t_gnd_1"}, {"layerId": 1, "netName": "GND", "startX": 0.0, "startY": 0.0, "endX": _mil(2.0), "endY": 0.0, "width": _mil(0.25)}),
        # GND via inside antipad2 connected via thermal spoke island + TOP track.
        ({"type": "VIA", "id": "v_gnd_2"}, {"centerX": _mil(gx), "centerY": _mil(gy), "viaDiameter": _mil(0.45), "holeDiameter": _mil(0.20), "netName": "GND"}),
        ({"type": "LINE", "id": "t_gnd_2"}, {"layerId": 1, "netName": "GND", "startX": _mil(gx), "startY": _mil(gy), "endX": _mil(gx), "endY": _mil(2.0), "width": _mil(0.25)}),
        # Foreign SIG1 via inside antipad1 connecting TOP and BOT (clearance to hole edge = 0.6 - 0.225 = 0.375 mm).
        ({"type": "VIA", "id": "v_sig_1"}, {"centerX": _mil(sx), "centerY": _mil(sy), "viaDiameter": _mil(0.45), "holeDiameter": _mil(0.20), "netName": "SIG1"}),
        ({"type": "LINE", "id": "t_sig_top"}, {"layerId": 1, "netName": "SIG1", "startX": _mil(sx), "startY": _mil(sy), "endX": _mil(sx), "endY": _mil(3.0), "width": _mil(0.20)}),
        ({"type": "LINE", "id": "t_sig_bot"}, {"layerId": 2, "netName": "SIG1", "startX": _mil(sx), "startY": _mil(sy), "endX": _mil(sx), "endY": _mil(-3.0), "width": _mil(0.20)}),
        # LAYER_FILL with layerId=None on item[0] to exercise header id fallback!
        (
            {"type": "LAYER_FILL", "id": '["LAYER_FILL",15]'},
            {
                "fill": [
                    {
                        "id": "lf_main",
                        "layerId": None,
                        "netName": "GND",
                        "width": 0,
                        "path": [outer_path, hole_sig, hole_gnd],
                    },
                    {
                        "id": "lf_spoke",
                        "layerId": 15,
                        "netName": "GND",
                        "width": 0,
                        "path": [spoke_island],
                    },
                ]
            },
        ),
        # Empty LAYER_FILL record must be handled gracefully without crashing.
        ({"type": "LAYER_FILL", "id": '["LAYER_FILL",16]'}, {"fill": []}),
    ]

    board = easyeda.build_from_records(pcb_records, {}, source="synthetic_plane.epru")
    l2_info = next(li for li in board["layer_info"] if li["name"] == "L2")
    assert l2_info["layer_type"] == "PLANE"
    assert board["stats"]["layer_fills_decoded"] == 1
    assert board["stats"]["layer_fill_regions_decoded"] == 2
    assert board["stats"]["regions_by_layer"] == {"L2": 2}

    l2_regs = [r for r in board["regions"] if r[0] == "L2"]
    main_reg = max(l2_regs, key=lambda r: region_polygon({"pts": r[2], "holes": r[3]}).area)
    assert len(main_reg[3]) == 2  # both antipad holes preserved
    main_poly = region_polygon({"pts": main_reg[2], "holes": main_reg[3]})
    assert not main_poly.contains(Point(sx, sy))
    assert main_poly.contains(Point(0.0, 0.0))
    # Expected area: 19*19 - (4 - pi)*1^2 - pi*(0.6^2 + 0.8^2) ≈ 357.00 mm^2
    assert math.isclose(main_poly.area, 361.0 - (4.0 - math.pi) - math.pi * (0.36 + 0.64), abs_tol=0.25)

    aud = scan_craft_defects(board, None, skip_nets=[])
    assert aud["dead_end_via_count"] == 0

    clr = check_clearance(board, None, min_clearance_mm=0.20)
    assert clr["ok"] is True
    assert clr["short_count"] == 0
    assert clr["clearance_violation_count"] == 0
    assert clr["per_layer_min_clearance_mm"]["L2"] >= 0.35

    # Default decode_single_polygon arc_scale=1.0 must remain in degrees (not tenths).
    deg_pts = easyeda.decode_single_polygon([0.0, 0.0, "ARC", 90.0, 100.0, 100.0])
    assert len(deg_pts) > 3


def test_port_letter_eth_ecat_diff_auto_pairing() -> None:
    nets = [
        # Positive matches (port letters A-D)
        "TXPA", "TXNA",
        "RXPA", "RXNA",
        "TXPB", "TXNB",
        "RXPB", "RXNB",
        "TXPC", "TXNC",
        "RXPD", "RXND",
        "ETH0_TXPA", "ETH0_TXNA",
        "TX0PB", "TX0NB",
        # Negative decoys — must NEVER pair
        "PA", "PB",
        "GPIOA", "GPIOB",
        "PORTA", "PORTB",
        "TXP1", "TXN2",
        "TXPE", "TXNE",
        "RXPF", "RXNF",
        "ATXPA", "ATXNA",
        "DATA_PA", "DATA_NA",
        "TXP_X", "TXN_Y",
    ]
    detected = set(auto_detect_diff_pairs(nets))
    assert detected == {
        ("TXPA", "TXNA"),
        ("RXPA", "RXNA"),
        ("TXPB", "TXNB"),
        ("RXPB", "RXNB"),
        ("TXPC", "TXNC"),
        ("RXPD", "RXND"),
        ("ETH0_TXPA", "ETH0_TXNA"),
        ("TX0PB", "TX0NB"),
    }
    # Lowercase check (separate list to avoid case-insensitive collision with TXPA/TXNA)
    assert set(auto_detect_diff_pairs(["txpa", "txna"])) == {("txpa", "txna")}

    # Verify cross-port mismatch TXPA / TXNB never pairs
    assert auto_detect_diff_pairs(["TXPA", "TXNB"]) == []

    # Verify check_diff_pairs picks up TXPA/TXNA and RXPB/RXNB cleanly
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "nets": {},
        "comps": {
            "U1": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "TXPA", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": 2.0, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "2", "net": "TXNA", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": 1.6, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "3", "net": "RXPB", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": -1.6, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "4", "net": "RXNB", "layers": ["TOP"], "th": False, "ax": -8.0, "ay": -2.0, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                ],
            },
            "U2": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "TXPA", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": 2.0, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "2", "net": "TXNA", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": 1.6, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "3", "net": "RXPB", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": -1.6, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                    {"pin": "4", "net": "RXNB", "layers": ["TOP"], "th": False, "ax": 8.0, "ay": -2.0, "w": 0.4, "h": 0.4, "arot": 0.0, "shape": "rect"},
                ],
            },
        },
        "tracks": [
            ["TOP", "TXPA", -8.0, 2.0, 8.0, 2.0, 0.15],
            ["TOP", "TXNA", -8.0, 1.6, 8.0, 1.6, 0.15],
            ["TOP", "RXPB", -8.0, -1.6, 8.0, -1.6, 0.15],
            ["TOP", "RXNB", -8.0, -2.0, 8.0, -2.0, 0.15],
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    dp = check_diff_pairs(board, None, auto=True)
    assert dp["pair_count"] == 2
    assert {p["pair"] for p in dp["pairs"]} == {"TXPA/TXNA", "RXPB/RXNB"}
    assert dp["finding_count"] == 0


def test_zero_len_line_guard_and_net_audit_degenerate_preserved() -> None:
    pcb_records = [
        *_plane_layers(),
        _rect_outline_record(20.0, 20.0),
        # Valid 10 mm track
        ({"type": "LINE", "id": "t_ok"}, {"layerId": 1, "netName": "NET1", "startX": _mil(-5.0), "startY": 0.0, "endX": _mil(5.0), "endY": 0.0, "width": _mil(0.20)}),
        # Exact zero-length degenerate dot
        ({"type": "LINE", "id": "t_zero"}, {"layerId": 2, "netName": "ORPHAN", "startX": _mil(1.0), "startY": _mil(-1.0), "endX": _mil(1.0), "endY": _mil(-1.0), "width": _mil(0.20)}),
        # Sub-1e-5 mm rounded-to-zero dot
        ({"type": "LINE", "id": "t_tiny"}, {"layerId": 1, "netName": "ORPHAN2", "startX": _mil(2.0), "startY": _mil(2.0), "endX": _mil(2.0 + 1e-6), "endY": _mil(2.0), "width": _mil(0.20)}),
    ]
    board = easyeda.build_from_records(pcb_records, {}, source="synthetic_zero_len.epru")
    assert len(board["tracks"]) == 1
    assert board["tracks"][0][1] == "NET1"
    assert board["stats"]["dropped_zero_len_tracks"] == 2
    assert board.get("warnings") == ["dropped 2 degenerate zero-length LINE track(s) (<= 1e-5 mm)"]

    # Direct board.json with a zero-length segment MUST still trigger HIGH:DEGENERATE_SEG in net_audit.py!
    direct_board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "nets": {},
        "comps": {},
        "tracks": [["BOT", "NET_DEG", 1.0, 1.0, 1.0, 1.0, 0.20]],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    aud = scan_craft_defects(direct_board, None, skip_nets=[])
    deg = [f for f in aud["findings"] if f["kind"] == "DEGENERATE_SEG"]
    assert len(deg) == 1
    assert deg[0]["severity"] == "HIGH"
    assert deg[0]["net"] == "NET_DEG"
