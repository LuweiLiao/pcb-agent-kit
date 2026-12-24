"""Synthetic regression tests for diff-pair auto-detection, 2-point polyline stitching
in arcify, rounded-rectangle cornerRadius decoding, footprint NPTH hole extraction and
cutout collision checks, diff-pair Python API auto semantics, and sub-micron duplicate
segment tolerance alignment.

Strictly generic geometry — zero board-specific names, coordinates, or local paths.
"""
from __future__ import annotations

import math

import pytest

from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.diff_pair import (
    _pair_candidates,
    auto_detect_diff_pairs,
    check_diff_pairs,
)
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.core.easyeda import build_from_records, decode_single_polygon
from pcbtwin.craft.arcify import arcify_route


def _synth_board(
    *,
    outline: list[list[float]] | None = None,
    comps: dict | None = None,
    layers: list[str] | None = None,
    npth_holes: list[dict] | None = None,
) -> dict:
    board: dict = {
        "layers": layers or ["TOP", "L2", "L3", "BOT"],
        "outline": outline
        if outline is not None
        else [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "comps": comps or {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    if npth_holes is not None:
        board["npth_holes"] = npth_holes
    return board


# ---------------------------------------------------------------------------
# 1. auto_detect_diff_pairs DQS + FPGA bank + dedup + false-pos guard
# ---------------------------------------------------------------------------


def test_auto_detect_diff_pairs_dqs_fpga_banks_and_guards() -> None:
    nets = {
        # DDR DQS variants
        "MEM_LDQSP",
        "MEM_LDQSN",
        "MEM_UDQSP",
        "MEM_UDQSN",
        "DQS0P",
        "DQS0N",
        "DQS_P",
        "DQS_N",
        # Generic FPGA / LVDS / SerDes bank pairs
        "BANKA_L1P",
        "BANKA_L1N",
        "BANKB_L14P",
        "BANKB_L14N",
        "IO_L23P",
        "IO_L23N",
        "IO_L4P_CLK",
        "IO_L4N_CLK",
        "SER_TX0P",
        "SER_TX0N",
        "SER_RX1P",
        "SER_RX1N",
        "DP",
        "DN",
        # Unmatched single-pin bank pair (excluded when active_nets filters it out)
        "BANKC_L9P",
        "BANKC_L9N",
        # False-positive guards: power rails, control/enable words, unrelated nets
        "VCC_3V3",
        "GND",
        "SYS_EN",
        "SYS_EP",
        "STEP",
        "STEN",
        "UART_TX",
        "UART_RX",
        "XTAL_P",
        "XTAL_N",
    }
    active = nets - {"BANKC_L9P", "BANKC_L9N"}
    detected = set(auto_detect_diff_pairs(nets, active_nets=active))

    expected = {
        ("MEM_LDQSP", "MEM_LDQSN"),
        ("MEM_UDQSP", "MEM_UDQSN"),
        ("DQS0P", "DQS0N"),
        ("DQS_P", "DQS_N"),
        ("BANKA_L1P", "BANKA_L1N"),
        ("BANKB_L14P", "BANKB_L14N"),
        ("IO_L23P", "IO_L23N"),
        ("IO_L4P_CLK", "IO_L4N_CLK"),
        ("SER_TX0P", "SER_TX0N"),
        ("SER_RX1P", "SER_RX1N"),
        ("DP", "DN"),
    }
    assert detected == expected

    # Candidate list for bare "DP" must not contain duplicate "DN" entries.
    dp_cands = _pair_candidates("DP")
    assert dp_cands.count("DN") == 1
    assert len(dp_cands) == len(set(dp_cands))


# ---------------------------------------------------------------------------
# 2. arcify auto-stitches contiguous 2-point segments cleanly
# ---------------------------------------------------------------------------


def test_arcify_stitches_two_point_segments_and_respects_boundaries() -> None:
    board = _synth_board(
        comps={
            "U_A": {
                "pkg": "SOIC-4",
                "x": -8.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG_S",
                        "ax": -8.0,
                        "ay": 0.0,
                        "w": 0.6,
                        "h": 0.6,
                        "shape": "rect",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                    },
                    {
                        "pin": "2",
                        "net": "SIG_S",
                        "ax": 0.0,
                        "ay": 5.0,
                        "w": 0.6,
                        "h": 0.6,
                        "shape": "rect",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                    },
                    {
                        "pin": "3",
                        "net": "SIG_V",
                        "ax": -8.0,
                        "ay": -4.0,
                        "w": 0.6,
                        "h": 0.6,
                        "shape": "rect",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                    },
                ],
            }
        }
    )

    # Pre-merged 3-point polyline vs equivalent two 2-point segments
    route_poly = {
        "tracks": [
            {
                "id": "t_poly",
                "net": "SIG_S",
                "layer": "TOP",
                "w": 0.20,
                "pts": [[-8.0, 0.0], [0.0, 0.0], [0.0, 5.0]],
            }
        ],
        "vias": [],
        "arcs": [],
        "regions": [],
    }
    route_split = {
        "tracks": [
            ["TOP", "SIG_S", -8.0, 0.0, 0.0, 0.0, 0.20],
            ["TOP", "SIG_S", 0.0, 0.0, 0.0, 5.0, 0.20],
            # Via sits right at vertex (0, -4) -> MUST NOT stitch across via
            ["TOP", "SIG_V", -8.0, -4.0, 0.0, -4.0, 0.20],
            ["TOP", "SIG_V", 0.0, -4.0, 0.0, -9.0, 0.20],
            # Different widths at (5, -4) -> MUST NOT stitch across width change
            ["TOP", "SIG_W", 2.0, -4.0, 5.0, -4.0, 0.20],
            ["TOP", "SIG_W", 5.0, -4.0, 5.0, -8.0, 0.35],
            # T-junction (degree 3) at (10, -4) -> MUST NOT stitch
            ["TOP", "SIG_T", 7.0, -4.0, 10.0, -4.0, 0.20],
            ["TOP", "SIG_T", 10.0, -4.0, 13.0, -4.0, 0.20],
            ["TOP", "SIG_T", 10.0, -4.0, 10.0, -8.0, 0.20],
        ],
        "vias": [
            [0.0, -4.0, 0.45, 0.22, "SIG_V", "TOP", "BOT"],
        ],
        "arcs": [],
        "regions": [],
    }

    r_poly, st_poly = arcify_route(board, route_poly)
    r_split, st_split = arcify_route(board, route_split)

    assert st_poly["corners_total"] == 1
    assert st_poly["arcs_created"] == 1
    assert st_split["stitched_segments"] == 1
    assert st_split["corners_total"] == 1
    assert st_split["arcs_created"] == 1

    # Compare the generated arc for SIG_S against pre-merged polyline
    a_poly = r_poly["arcs"][0]
    a_split = r_split["arcs"][0]
    assert a_split["net"] == "SIG_S"
    for k in ("cx", "cy", "r", "sa", "ea", "w"):
        assert a_split[k] == pytest.approx(a_poly[k], abs=1e-4)


# ---------------------------------------------------------------------------
# 3. decode_single_polygon honors R cornerRadius & preserves sharp R
# ---------------------------------------------------------------------------


def test_decode_single_polygon_rounded_rect_and_sharp_compat() -> None:
    sharp_omitted = decode_single_polygon(["R", 0.0, 100.0, 200.0, 100.0])
    sharp_zero = decode_single_polygon(["R", 0.0, 100.0, 200.0, 100.0, 0.0, 0.0])
    assert sharp_omitted == [(0.0, 100.0), (200.0, 100.0), (200.0, 0.0), (0.0, 0.0)]
    assert sharp_zero == sharp_omitted

    # Radius 20 mil -> 4 * 9 = 36 points with exact quarter-circle corners
    rounded = decode_single_polygon(["R", 0.0, 100.0, 200.0, 100.0, 0.0, 20.0])
    assert len(rounded) == 36
    # All points lie inside [0, 200] x [0, 100], none reach sharp corners (0,0)/(200,0)/(200,100)/(0,100)
    assert all(-1e-6 <= x <= 200.0 + 1e-6 and -1e-6 <= y <= 100.0 + 1e-6 for x, y in rounded)
    for cx, cy in ((0.0, 0.0), (200.0, 0.0), (200.0, 100.0), (0.0, 100.0)):
        assert min(math.hypot(px - cx, py - cy) for px, py in rounded) == pytest.approx(
            20.0 * (math.sqrt(2.0) - 1.0), abs=0.25
        )

    # Oversized radius clamps cleanly to min(w, h) / 2 (capsule/stadium without self-intersection)
    clamped = decode_single_polygon(["R", 0.0, 100.0, 200.0, 100.0, 0.0, 999.0])
    assert len(clamped) >= 16
    assert all(-1e-6 <= x <= 200.0 + 1e-6 and -1e-6 <= y <= 100.0 + 1e-6 for x, y in clamped)

    # Rotated rounded rect keeps radius distances invariant
    rot_pts = decode_single_polygon(["R", 10.0, 20.0, 100.0, 60.0, 90.0, 10.0])
    assert len(rot_pts) == 36


# ---------------------------------------------------------------------------
# 4. easyeda footprint NPTH hole extraction + cutout-check reporting
# ---------------------------------------------------------------------------


def test_easyeda_extracts_npth_holes_without_polluting_cutouts() -> None:
    # Minimal PCB + FOOTPRINT containing a rounded outline (R=2 mm ~= 78.74 mil)
    # and one connector footprint with a net-less SOLID FILL circle on layerId=12 (r=20 mil -> Ø1.016 mm).
    pcb_records = [
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top"}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerType": "BOT", "layerName": "Bot"}),
        (
            {"type": "POLY", "id": "bo1"},
            {
                "layerId": 11,
                "polyType": "BOARD_OUTLINE",
                "path": ["R", -500.0, 500.0, 1000.0, 1000.0, 0, 78.7402],
            },
        ),
        (
            {"type": "COMPONENT", "id": "c1"},
            {"layerId": 1, "x": 0.0, "y": 0.0, "angle": 0.0},
        ),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c1", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "c1", "key": "Footprint", "value": "fp_conn"}),
    ]
    footprints = {
        "fp_conn": {
            "title": "CONN_PEG_TEST",
            "records": [
                ({"type": "CANVAS"}, {"originX": 0.0, "originY": 0.0}),
                (
                    {"type": "PAD", "id": "p1"},
                    {
                        "layerId": 1,
                        "num": "1",
                        "centerX": -100.0,
                        "centerY": 0.0,
                        "padAngle": 0.0,
                        "defaultPad": {"padType": "RECT", "width": 20.0, "height": 40.0},
                    },
                ),
                (
                    {"type": "FILL", "id": "h1"},
                    {
                        "layerId": 12,
                        "fillStyle": "SOLID",
                        "netName": "",
                        "path": ["CIRCLE", 100.0, 0.0, 20.0],
                    },
                ),
            ],
        }
    }

    board = build_from_records(pcb_records, footprints, source="synth.epro2")
    assert len(board["outline"]) == 36  # rounded rectangle preserved
    assert board["cutouts"] == []  # milled cutouts untouched
    assert len(board["npth_holes"]) == 1
    nh = board["npth_holes"][0]
    assert nh["ref"] == "J1"
    assert nh["kind"] == "npth_hole"
    assert nh["x"] == pytest.approx(2.54, abs=1e-3)
    assert nh["y"] == pytest.approx(0.0, abs=1e-3)
    assert nh["r"] == pytest.approx(0.508, abs=1e-3)
    assert nh["dia"] == pytest.approx(1.016, abs=1e-3)

    # Track passing straight through NPTH peg triggers NPTH_SEVERED error
    hit_route = {
        "tracks": [
            {"id": "t_hit", "net": "SIG_X", "layer": "TOP", "w": 0.20, "pts": [[0.0, 0.0], [5.0, 0.0]]}
        ],
    }
    rep_hit = check_cutouts(board, hit_route)
    assert rep_hit["npth_holes_checked"] == 1
    assert rep_hit["npth_severed_count"] == 1
    assert rep_hit["ok"] is False
    assert any(f["kind"] == "NPTH_SEVERED" and f["ref"] == "J1" for f in rep_hit["findings"])

    # Track with 0.10 mm gap triggers NPTH_CLEARANCE warning (below 0.20 mm default)
    near_route = {
        "tracks": [
            {"id": "t_near", "net": "SIG_X", "layer": "TOP", "w": 0.20, "pts": [[0.0, 0.708], [5.0, 0.708]]}
        ],
    }
    rep_near = check_cutouts(board, near_route)
    assert rep_near["npth_severed_count"] == 0
    assert rep_near["npth_clearance_count"] == 1
    assert any(f["kind"] == "NPTH_CLEARANCE" and f["ref"] == "J1" for f in rep_near["findings"])

    # Clean track with >= 0.30 mm clearance passes
    ok_route = {
        "tracks": [
            {"id": "t_ok", "net": "SIG_X", "layer": "TOP", "w": 0.20, "pts": [[0.0, 2.0], [5.0, 2.0]]}
        ],
        "regions": [
            {
                "id": "r_poured",
                "net": "GND",
                "layer": "L2",
                "pts": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
                # Hole cleanly punched around (2.54, 0.0) with radius 0.85 mm (0.342 mm margin)
                "holes": [
                    [
                        [2.54 + 0.85 * math.cos(2.0 * math.pi * k / 16), 0.85 * math.sin(2.0 * math.pi * k / 16)]
                        for k in range(16)
                    ]
                ],
            }
        ],
    }
    rep_ok = check_cutouts(board, ok_route)
    assert rep_ok["ok"] is True
    assert rep_ok["npth_severed_count"] == 0
    assert rep_ok["npth_clearance_count"] == 0


# ---------------------------------------------------------------------------
# 5. check_diff_pairs Python API auto=None matches CLI semantics
# ---------------------------------------------------------------------------


def test_check_diff_pairs_api_respects_explicit_pairs_without_auto_merge() -> None:
    board = _synth_board(
        comps={
            "U1": {
                "pkg": "QFP-16",
                "x": -5.0,
                "y": 0.0,
                "pads": [
                    {"pin": "1", "net": "A_P", "ax": -5.0, "ay": 2.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "2", "net": "A_N", "ax": -5.0, "ay": 1.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "3", "net": "B_P", "ax": -5.0, "ay": -1.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "4", "net": "B_N", "ax": -5.0, "ay": -2.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                ],
            },
            "U2": {
                "pkg": "QFP-16",
                "x": 5.0,
                "y": 0.0,
                "pads": [
                    {"pin": "1", "net": "A_P", "ax": 5.0, "ay": 2.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "2", "net": "A_N", "ax": 5.0, "ay": 1.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "3", "net": "B_P", "ax": 5.0, "ay": -1.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                    {"pin": "4", "net": "B_N", "ax": 5.0, "ay": -2.0, "w": 0.5, "h": 0.5, "layers": ["TOP"]},
                ],
            },
        }
    )
    route = {
        "tracks": [
            ["TOP", "A_P", -5.0, 2.0, 5.0, 2.0, 0.20],
            ["TOP", "A_N", -5.0, 1.0, 5.0, 1.0, 0.20],
            ["TOP", "B_P", -5.0, -1.0, 5.0, -1.0, 0.20],
            ["TOP", "B_N", -5.0, -2.0, 5.0, -2.0, 0.20],
        ],
    }

    # Explicit pairs with auto omitted -> ONLY A_P/A_N audited
    rep_explicit = check_diff_pairs(board, route, pairs=[("A_P", "A_N")])
    assert [p["pair"] for p in rep_explicit["pairs"]] == ["A_P/A_N"]

    # Explicit pairs + auto=True -> BOTH pairs audited
    rep_both = check_diff_pairs(board, route, pairs=[("A_P", "A_N")], auto=True)
    assert {p["pair"] for p in rep_both["pairs"]} == {"A_P/A_N", "B_P/B_N"}

    # No explicit pairs + auto omitted -> auto-detect runs
    rep_auto = check_diff_pairs(board, route)
    assert {p["pair"] for p in rep_auto["pairs"]} == {"A_P/A_N", "B_P/B_N"}


# ---------------------------------------------------------------------------
# 6. DUPLICATE_SEGMENT ignores sub-0.001 mm rounding jitter
# ---------------------------------------------------------------------------


def test_duplicate_segment_ignores_sub_micron_rounding_and_catches_real_overlap() -> None:
    board = _synth_board()
    route_jitter = {
        "tracks": [
            ["TOP", "SIG_J", -5.0, 0.0, 0.0, 0.0, 0.20],
            # 0.0001 mm overlap (4-decimal rounding jitter) -> MUST NOT trigger DUPLICATE_SEGMENT
            ["TOP", "SIG_J", -0.0001, 0.0, 5.0, 0.0, 0.20],
        ],
    }
    rep_j = scan_craft_defects(board, route_jitter)
    assert rep_j["summary"].get("DUPLICATE_SEGMENT", 0) == 0

    route_real = {
        "tracks": [
            ["TOP", "SIG_R", -5.0, 2.0, 0.0, 2.0, 0.20],
            # 0.05 mm real overlap (>= 0.001 mm) -> MUST trigger DUPLICATE_SEGMENT
            ["TOP", "SIG_R", -0.05, 2.0, 5.0, 2.0, 0.20],
        ],
    }
    rep_r = scan_craft_defects(board, route_real)
    assert rep_r["summary"].get("DUPLICATE_SEGMENT", 0) == 1
    assert rep_r["duplicate_overlap_mm"] == pytest.approx(0.05, abs=1e-4)
