"""Unit tests for R041 Class-A fixes: footprint BOARD_OUTLINE stitching and EGND/FGND/MGND return vias."""
from __future__ import annotations

import math

import pytest

from pcbtwin.checks.diff_pair import check_diff_pairs
from pcbtwin.core import easyeda

MIL = easyeda.MIL


def _make_rect_open_pcb_and_tab_fp(
    *,
    mir: bool = False,
    ang_deg: float = 0.0,
    fp_ox_mil: float = 0.0,
    fp_oy_mil: float = 0.0,
    cx_mil: float = 1000.0,
    cy_mil: float = 0.0,
    footprint_primitives: bool | None = True,
    poly_type: str = "BOARD_OUTLINE",
    place_component: bool = True,
) -> tuple[list[tuple[dict, dict]], dict[str, dict]]:
    """Build a minimal EasyEDA board with an open gap bridged by a footprint tab containing an ARC."""
    rad = math.radians(ang_deg)
    ce, se = math.cos(rad), math.sin(rad)
    sy = -1.0 if mir else 1.0

    def _to_board_mil(lx_rel: float, ly_rel: float) -> tuple[float, float]:
        return (
            cx_mil + lx_rel * ce - (sy * ly_rel) * se,
            cy_mil + lx_rel * se + (sy * ly_rel) * ce,
        )

    # Footprint-local tab profile (relative to CANVAS origin):
    # Connects p0=(0, -200) -> (300, -200) -> ARC(+90) to (400, -100) -> (400, +100) -> (0, +100)
    local_pts_rel = [
        (0.0, -200.0),
        (300.0, -200.0),
        (400.0, -100.0),
        (400.0, 100.0),
        (0.0, 100.0),
    ]
    p_start = _to_board_mil(*local_pts_rel[0])
    p_end = _to_board_mil(*local_pts_rel[-1])
    # Main PCB body sits to the left of x=1000 mil: from (-1000, -500) to (1000, 500)
    # Wait: define main body in the footprint's frame when rotated so p_start/p_end always join cleanly.
    c0 = _to_board_mil(0.0, -500.0)
    c1 = _to_board_mil(-1000.0, -500.0)
    c2 = _to_board_mil(-1000.0, 500.0)
    c3 = _to_board_mil(0.0, 500.0)

    pcb_records: list[tuple[dict, dict]] = [
        (
            {"type": "POLY", "id": "b1"},
            {
                "layerId": easyeda.LAYER_OUTLINE,
                "polyType": "BOARD_OUTLINE",
                "path": [
                    p_start[0], p_start[1],
                    "L", c0[0], c0[1],
                    c1[0], c1[1],
                    c2[0], c2[1],
                    c3[0], c3[1],
                    p_end[0], p_end[1],
                ],
            },
        ),
    ]
    if place_component:
        comp_body: dict = {
            "x": cx_mil,
            "y": cy_mil,
            "angle": ang_deg,
            "layerId": easyeda.LAYER_BOT if mir else easyeda.LAYER_TOP,
        }
        if footprint_primitives is not None:
            comp_body["footprintPrimitives"] = footprint_primitives
        pcb_records.extend(
            [
                ({"type": "COMPONENT", "id": "c1"}, comp_body),
                ({"type": "ATTR", "id": "a1"}, {"parentId": "c1", "key": "Designator", "value": "CARD1"}),
                ({"type": "ATTR", "id": "a2"}, {"parentId": "c1", "key": "Footprint", "value": "fp_tab"}),
            ]
        )

    fp_path = [
        fp_ox_mil + 0.0, fp_oy_mil - 200.0,
        "L", fp_ox_mil + 300.0, fp_oy_mil - 200.0,
        "ARC", 90.0, fp_ox_mil + 400.0, fp_oy_mil - 100.0,
        "L", fp_ox_mil + 400.0, fp_oy_mil + 100.0,
        fp_ox_mil + 0.0, fp_oy_mil + 100.0,
    ]
    fp_doc = {
        "head": {"docType": "FOOTPRINT", "uuid": "fp_tab", "title": "EDGE_TAB"},
        "title": "EDGE_TAB",
        "records": [
            ({"type": "CANVAS", "id": "cv"}, {"originX": fp_ox_mil, "originY": fp_oy_mil}),
            (
                {"type": "POLY", "id": "fp_out"},
                {"layerId": easyeda.LAYER_OUTLINE, "polyType": poly_type, "path": fp_path},
            ),
        ],
    }
    return pcb_records, {"fp_tab": fp_doc}


@pytest.mark.parametrize(
    ("mir", "ang_deg", "fp_ox", "fp_oy"),
    [
        (False, 0.0, 0.0, 0.0),
        (False, 90.0, 120.0, -80.0),
        (True, 0.0, 50.0, 25.0),
        (True, 135.0, -60.0, 40.0),
    ],
)
def test_footprint_board_outline_stitches_top_and_bot_with_arc_mirror(
    mir: bool, ang_deg: float, fp_ox: float, fp_oy: float
) -> None:
    pcb_records, fps = _make_rect_open_pcb_and_tab_fp(
        mir=mir,
        ang_deg=ang_deg,
        fp_ox_mil=fp_ox,
        fp_oy_mil=fp_oy,
    )
    board = easyeda.build_from_records(pcb_records, fps)
    outline = board["outline"]
    # Must stitch into a real multi-vertex ring (including sampled ARC points), NOT a 4-point bbox fallback.
    assert len(outline) >= 12
    assert board["cutouts"] == []

    # Verify the outward convex arc midpoint lies strictly on the expected side under mirror + rotation.
    # Local arc center = (300, -100), radius = 100, midpoint at -45 deg => (300 + 70.71, -100 - 70.71).
    # Area of main rect (1000 x 1000) + tab rect (400 x 300) - missing corner (100^2 * (1 - pi/4)):
    expected_area_mm2 = (1000.0 * 1000.0 + 400.0 * 300.0 - 100.0 * 100.0 * (1.0 - math.pi / 4.0)) * (MIL ** 2)
    actual_area = easyeda._poly_area_abs([(p[0], p[1]) for p in outline])
    assert actual_area == pytest.approx(expected_area_mm2, rel=1e-2)


def test_footprint_outline_ignores_unplaced_disabled_and_normal_polys() -> None:
    # 1. Unplaced library footprint with BOARD_OUTLINE must be ignored (falls back to 4-pt bbox).
    recs_unplaced, fps_unplaced = _make_rect_open_pcb_and_tab_fp(place_component=False)
    b_unplaced = easyeda.build_from_records(recs_unplaced, fps_unplaced)
    assert len(b_unplaced["outline"]) == 4

    # 2. Placed component with footprintPrimitives=False or omitted must be ignored.
    for fp_flag in (False, None):
        recs_flag, fps_flag = _make_rect_open_pcb_and_tab_fp(footprint_primitives=fp_flag)
        b_flag = easyeda.build_from_records(recs_flag, fps_flag)
        assert len(b_flag["outline"]) == 4

    # 3. polyType="NORMAL" circle or polyline inside placed footprint must be excluded.
    recs_norm, fps_norm = _make_rect_open_pcb_and_tab_fp(poly_type="NORMAL")
    b_norm = easyeda.build_from_records(recs_norm, fps_norm)
    assert len(b_norm["outline"]) == 4


def test_closed_board_outline_ignores_isolated_open_footprint_mark_and_keeps_cutout() -> None:
    # Closed 40 x 30 mm board rectangle (in mil)
    w_mil, h_mil = 40.0 / MIL, 30.0 / MIL
    pcb_records: list[tuple[dict, dict]] = [
        (
            {"type": "POLY", "id": "outer"},
            {
                "layerId": easyeda.LAYER_OUTLINE,
                "polyType": "BOARD_OUTLINE",
                "path": ["R", 0.0, h_mil, w_mil, h_mil],
            },
        ),
        ({"type": "COMPONENT", "id": "j1"}, {"x": w_mil, "y": h_mil / 2.0, "angle": 0, "layerId": 1, "footprintPrimitives": True}),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "j1", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "j1", "key": "Footprint", "value": "fp_mark"}),
        ({"type": "COMPONENT", "id": "m1"}, {"x": w_mil / 2.0, "y": h_mil / 2.0, "angle": 0, "layerId": 1, "footprintPrimitives": True}),
        ({"type": "ATTR", "id": "a3"}, {"parentId": "m1", "key": "Designator", "value": "M1"}),
        ({"type": "ATTR", "id": "a4"}, {"parentId": "m1", "key": "Footprint", "value": "fp_slot"}),
        ({"type": "COMPONENT", "id": "u1"}, {"x": w_mil / 3.0, "y": h_mil / 2.0, "angle": 0, "layerId": 1, "footprintPrimitives": True}),
        ({"type": "ATTR", "id": "a5"}, {"parentId": "u1", "key": "Designator", "value": "U1"}),
        ({"type": "ATTR", "id": "a6"}, {"parentId": "u1", "key": "Footprint", "value": "fp_norm_circle"}),
    ]
    fps = {
        "fp_mark": {
            "head": {"docType": "FOOTPRINT", "uuid": "fp_mark", "title": "EDGE_CONN"},
            "title": "EDGE_CONN",
            "records": [
                ({"type": "CANVAS", "id": "cv"}, {"originX": 0, "originY": 0}),
                (
                    {"type": "POLY", "id": "mk"},
                    {
                        "layerId": easyeda.LAYER_OUTLINE,
                        "polyType": "BOARD_OUTLINE",
                        "path": [0.0, -200.0, "L", 0.0, 200.0],
                    },
                ),
            ],
        },
        "fp_slot": {
            "head": {"docType": "FOOTPRINT", "uuid": "fp_slot", "title": "SLOT_FP"},
            "title": "SLOT_FP",
            "records": [
                ({"type": "CANVAS", "id": "cv"}, {"originX": 0, "originY": 0}),
                (
                    {"type": "POLY", "id": "sl"},
                    {
                        "layerId": easyeda.LAYER_OUTLINE,
                        "polyType": "BOARD_OUTLINE",
                        "path": ["R", -100.0, 50.0, 200.0, 100.0],
                    },
                ),
            ],
        },
        "fp_norm_circle": {
            "head": {"docType": "FOOTPRINT", "uuid": "fp_norm_circle", "title": "NORM_CIRC"},
            "title": "NORM_CIRC",
            "records": [
                ({"type": "CANVAS", "id": "cv"}, {"originX": 0, "originY": 0}),
                (
                    {"type": "POLY", "id": "nc"},
                    {
                        "layerId": easyeda.LAYER_OUTLINE,
                        "polyType": "NORMAL",
                        "path": ["CIRCLE", 0.0, 0.0, 80.0],
                    },
                ),
            ],
        },
    }
    board = easyeda.build_from_records(pcb_records, fps)
    outline = board["outline"]
    xs = [p[0] for p in outline]
    ys = [p[1] for p in outline]
    assert len(outline) == 4
    assert max(xs) - min(xs) == pytest.approx(40.0, abs=1e-3)
    assert max(ys) - min(ys) == pytest.approx(30.0, abs=1e-3)
    # Closed BOARD_OUTLINE cutout strictly inside outer is preserved; NORMAL circle is excluded.
    assert len(board["cutouts"]) == 1


def test_open_board_gap_spliced_when_small_cutout_already_closed() -> None:
    # Small closed cutout exists on the board, while the outer contour is split between PCB and footprint.
    pcb_records, fps = _make_rect_open_pcb_and_tab_fp(mir=False, ang_deg=0.0)
    pcb_records.append(
        (
            {"type": "POLY", "id": "inner_cut"},
            {
                "layerId": easyeda.LAYER_OUTLINE,
                "polyType": "BOARD_OUTLINE",
                "path": ["R", 200.0, 100.0, 200.0, 200.0],
            },
        )
    )
    board = easyeda.build_from_records(pcb_records, fps)
    assert len(board["outline"]) >= 12
    assert len(board["cutouts"]) == 1


def _make_diff_transition_board(gnd_vias: list[tuple[float, float, str]]) -> dict:
    comps = {
        "U1": {
            "x": 0.0, "y": 0.0, "rot": 0, "side": "TOP", "pkg": "QFN-16",
            "pads": [
                {"pin": "1", "net": "TX0+", "x": -0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
                {"pin": "2", "net": "TX0-", "x": 0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
            ],
        },
        "U2": {
            "x": 0.0, "y": 10.0, "rot": 0, "side": "TOP", "pkg": "QFN-16",
            "pads": [
                {"pin": "1", "net": "TX0+", "x": -0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
                {"pin": "2", "net": "TX0-", "x": 0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
            ],
        },
    }
    tracks = [
        ["TOP", "TX0+", -0.2, 0.0, -0.2, 4.0, 0.15],
        ["TOP", "TX0-", 0.2, 0.0, 0.2, 4.0, 0.15],
        ["BOT", "TX0+", -0.2, 4.0, -0.2, 10.0, 0.15],
        ["BOT", "TX0-", 0.2, 4.0, 0.2, 10.0, 0.15],
    ]
    vias = [
        [-0.2, 4.0, 0.45, 0.20, "TX0+", "TOP", "BOT"],
        [0.2, 4.0, 0.45, 0.20, "TX0-", "TOP", "BOT"],
    ]
    for gx, gy, gnet in gnd_vias:
        vias.append([gx, gy, 0.50, 0.25, gnet, "TOP", "BOT"])
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -5], [10, -5], [10, 15], [-10, 15]],
        "comps": comps,
        "tracks": tracks,
        "arcs": [],
        "vias": vias,
        "regions": [],
    }


@pytest.mark.parametrize("alias_net", ["EGND", "FGND", "MGND", "egnd", "ISO_EGND", "FGND1"])
def test_return_via_recognizes_earth_frame_mechanical_ground_aliases(alias_net: str) -> None:
    board = _make_diff_transition_board(gnd_vias=[(-0.8, 4.0, alias_net), (0.8, 4.0, alias_net)])
    rep = check_diff_pairs(board, None, auto=True)
    hits = [f for f in rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert hits == []
    assert rep["pairs"][0]["return_via_missing_count"] == 0
    assert rep["pairs"][0]["return_via_max_dist_mm"] == pytest.approx(0.6, abs=1e-3)


def test_return_via_still_flags_missing_or_far_egnd_and_rejects_control_or_prefix_noise() -> None:
    # Far EGND via (3.5 mm away from transition vias at (-0.2, 4.0) / (0.2, 4.0)) must still flag HIGH.
    far_board = _make_diff_transition_board(gnd_vias=[(3.5, 4.0, "EGND")])
    far_rep = check_diff_pairs(far_board, None, auto=True)
    far_hits = [f for f in far_rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert len(far_hits) == 2
    assert all(f["severity"] == "HIGH" for f in far_hits)
    assert all(f["metrics"]["nearest_gnd_net"] == "EGND" for f in far_hits)

    # Control-suffixed aliases (EGND_EN, FGND_SNS) and unrelated stems (SEGND, REGND) must NOT qualify.
    noise_board = _make_diff_transition_board(
        gnd_vias=[(-0.2, 4.4, "EGND_EN"), (0.2, 4.4, "FGND_SNS"), (0.0, 4.4, "SEGND"), (0.0, 3.6, "REGND"), (4.0, 4.0, "GND")]
    )
    noise_rep = check_diff_pairs(noise_board, None, auto=True)
    noise_hits = [f for f in noise_rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert len(noise_hits) == 2
    assert all(f["metrics"]["nearest_gnd_net"] == "GND" for f in noise_hits)
