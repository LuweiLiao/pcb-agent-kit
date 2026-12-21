"""Regression tests for R005 pcbtwin fixes (A1-A8)."""
from __future__ import annotations

import json
import math
from pathlib import Path

from shapely.geometry import LineString, Point

from pcbtwin.checks import check_diff_pairs, check_fab_dfm
from pcbtwin.cli import main as cli_main
from pcbtwin.core import easyeda, route_check
from pcbtwin.craft import arcify_route, padfix_route

_MIL_PER_MM = 1.0 / 0.0254


def _mm(v: float) -> float:
    return v * _MIL_PER_MM


def _rect_path_mil(x0_mm: float, y0_mm: float, x1_mm: float, y1_mm: float) -> list:
    x0, y0, x1, y1 = _mm(x0_mm), _mm(y0_mm), _mm(x1_mm), _mm(y1_mm)
    return [x0, y0, "L", x1, y0, x1, y1, x0, y1, x0, y0]


def test_a1_duplicate_board_outline_filtered() -> None:
    # Two coincident BOARD_OUTLINE polygons (shifted by 0.001 mm) + one real interior cutout.
    recs = [
        (
            {"type": "POLY", "id": "bo1"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": _rect_path_mil(0, 0, 20, 20)},
        ),
        (
            {"type": "POLY", "id": "bo2"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": _rect_path_mil(0.001, 0, 20.001, 20)},
        ),
        (
            {"type": "POLY", "id": "slot1"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_CUTOUT", "path": _rect_path_mil(8, 8, 12, 12)},
        ),
    ]
    board = easyeda.build_from_records(recs, {})
    assert len(board["cutouts"]) == 1
    xs = [p[0] for p in board["outline"]]
    ys = [p[1] for p in board["outline"]]
    assert abs((max(xs) - min(xs)) - 20.0) < 0.01
    assert abs((max(ys) - min(ys)) - 20.0) < 0.01
    cxs = [p[0] for p in board["cutouts"][0]]
    assert abs((max(cxs) - min(cxs)) - 4.0) < 0.01


def test_a2_open_board_outline_fragments_stitched() -> None:
    # Build a 30 x 20 mm outline with a rounded corner using open POLY fragments + LINE + ARC.
    recs = [
        (
            {"type": "POLY", "id": "p1"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": [_mm(5), _mm(0), "L", _mm(30), _mm(0)]},
        ),
        (
            {"type": "POLY", "id": "p2"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": [_mm(30), _mm(0), "L", _mm(30), _mm(20)]},
        ),
        (
            {"type": "POLY", "id": "p3"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": [_mm(30), _mm(20), "L", _mm(0), _mm(20)]},
        ),
        (
            {"type": "LINE", "id": "l1"},
            {"layerId": easyeda.LAYER_OUTLINE, "startX": _mm(0), "startY": _mm(20), "endX": _mm(0), "endY": _mm(5)},
        ),
        (
            {"type": "POLY", "id": "p4"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": [_mm(0), _mm(5), "ARC", 90, _mm(5), _mm(0)]},
        ),
    ]
    board = easyeda.build_from_records(recs, {})
    assert board["cutouts"] == []
    xs = [p[0] for p in board["outline"]]
    ys = [p[1] for p in board["outline"]]
    assert abs((max(xs) - min(xs)) - 30.0) < 0.05
    assert abs((max(ys) - min(ys)) - 20.0) < 0.05
    area = easyeda._poly_area_abs([(p[0], p[1]) for p in board["outline"]])
    # True area = 600 - (5*5 - pi*25/4) ~= 594.63 mm^2 (not a tiny fragment bbox!)
    assert 590.0 < area < 599.0


def test_a3_extract_prohibit_keepouts_and_fab_check() -> None:
    recs = [
        (
            {"type": "POLY", "id": "bo1"},
            {"layerId": easyeda.LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": _rect_path_mil(0, 0, 20, 20)},
        ),
        (
            {"type": "REGION", "id": "ko_pour"},
            {
                "layerId": easyeda.LAYER_TOP,
                "regionType": "PROHIBIT",
                "prohibitType": ["FILL", "COPPER", "PLANE"],
                "name": "NO_POUR_TOP",
                "path": [_rect_path_mil(2, 2, 6, 6)],
            },
        ),
        (
            {"type": "REGION", "id": "ko_all"},
            {
                "layerId": easyeda.LAYER_MULTI,
                "regionType": "PROHIBIT",
                "prohibitType": ["TRACK", "FILL", "COPPER", "PLANE"],
                "name": "MOUNT_HOLE",
                "path": [["CIRCLE", _mm(15), _mm(15), _mm(2)]],
            },
        ),
    ]
    board = easyeda.build_from_records(recs, {})
    assert len(board.get("keepouts", [])) == 2
    by_id = {k["id"]: k for k in board["keepouts"]}
    assert by_id["ko_pour"]["layer"] == "TOP"
    assert by_id["ko_pour"]["kind"] == "PROHIBIT"
    assert by_id["ko_pour"]["prohibit_types"] == ["FILL", "COPPER", "PLANE"]
    assert by_id["ko_all"]["layer"] == "MULTI"
    assert len(by_id["ko_all"]["bounds"]) == 4

    # Track crossing FILL/COPPER/PLANE-only keepout must NOT trigger; via tangent outside must NOT trigger.
    ox, oy = 10.0, 10.0
    clean_route = {
        "tracks": [
            {"id": "t_ok", "net": "SIG1", "layer": "TOP", "w": 0.2, "pts": [[2 - ox, 4 - oy], [6 - ox, 4 - oy]]},
        ],
        "vias": [
            {"id": "v_tan", "net": "SIG1", "x": 15 - ox, "y": 15 - oy - 2.25, "d": 0.5, "h": 0.25},
        ],
        "arcs": [],
        "regions": [],
    }
    res_ok = check_fab_dfm(board, clean_route)
    assert not any(v["type"] in ("COPPER_IN_KEEPOUT", "VIA_IN_KEEPOUT") for v in res_ok["violations"])

    # Pour in ko_pour + track and via inside MULTI ko_all MUST fail as error.
    bad_route = {
        "tracks": [
            {"id": "t_bad", "net": "SIG2", "layer": "BOT", "w": 0.2, "pts": [[14 - ox, 15 - oy], [16 - ox, 15 - oy]]},
        ],
        "vias": [
            {"id": "v_bad", "net": "SIG2", "x": 15 - ox, "y": 15 - oy, "d": 0.5, "h": 0.25},
        ],
        "arcs": [],
        "regions": [
            {
                "id": "r_bad",
                "net": "PWR",
                "layer": "TOP",
                "pts": [[3 - ox, 3 - oy], [5 - ox, 3 - oy], [5 - ox, 5 - oy], [3 - ox, 5 - oy]],
            }
        ],
    }
    res_bad = check_fab_dfm(board, bad_route)
    assert res_bad["counts"]["COPPER_IN_KEEPOUT"] == 2
    assert res_bad["counts"]["VIA_IN_KEEPOUT"] == 1
    assert res_bad["error_count"] >= 3


def test_a4_duplicate_cutout_defensive_and_min_trace_width(tmp_path: Path) -> None:
    outline = [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]]
    dup_cutout = [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]]
    board = {
        "layers": ["TOP", "BOT"],
        "outline": outline,
        "cutouts": [dup_cutout],
        "comps": {
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "side": "TOP",
                "mirror": False,
                "pads": [
                    {"pin": "1", "net": "N1", "ax": 0.0, "ay": 0.0, "w": 0.6, "h": 0.6, "shape": "rect"},
                    {"pin": "2", "net": "N1", "ax": 5.0, "ay": 0.0, "w": 0.6, "h": 0.6, "shape": "rect"},
                ],
            }
        },
        "tracks": [
            {"id": "t_thin", "net": "N1", "layer": "TOP", "w": 0.120, "pts": [[0.0, 0.0], [2.0, 0.0]]},
            {"id": "t_ok", "net": "N1", "layer": "TOP", "w": 0.127, "pts": [[2.0, 0.0], [5.0, 0.0]]},
        ],
        "arcs": [
            {"id": "a_thin", "net": "N1", "layer": "TOP", "cx": 2.0, "cy": 1.0, "r": 1.0, "sa": 270.0, "ea": 360.0, "w": 0.120},
        ],
        "vias": [],
        "regions": [],
    }
    res = check_fab_dfm(board, None)
    assert res["counts"]["DUPLICATE_OUTLINE_CUTOUT"] == 1
    assert res["counts"].get("PAD_EDGE_CLEARANCE", 0) == 0
    assert res["counts"]["MIN_TRACE_WIDTH"] == 2
    assert abs(res["min_trace_width_measured_mm"] - 0.12) < 1e-6
    assert res["sub_5mil_count"] == 2

    res_relaxed = check_fab_dfm(board, None, min_trace_width_mm=0.10)
    assert res_relaxed["counts"].get("MIN_TRACE_WIDTH", 0) == 0
    assert res_relaxed["sub_5mil_count"] == 2

    bp = tmp_path / "b.json"
    op = tmp_path / "rep.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    rc = cli_main(["fab-check", str(bp), "--min-trace-width", "0.125", "-o", str(op)])
    assert rc == 2
    rep = json.loads(op.read_text(encoding="utf-8"))
    assert rep["min_trace_width_measured_mm"] == 0.12
    assert rep["sub_5mil_count"] == 2


def test_a5_route_check_supports_dict_and_tuple_boards() -> None:
    base_comps = {
        "U1": {
            "x": -3.0,
            "y": 0.0,
            "rot": 0.0,
            "side": "TOP",
            "mirror": False,
            "pads": [
                {
                    "pin": "1",
                    "net": "SIG1",
                    "layers": ["TOP"],
                    "ax": -3.0,
                    "ay": 0.0,
                    "arot": 0.0,
                    "w": 0.5,
                    "h": 0.5,
                    "shape": "rect",
                }
            ],
        },
        "U2": {
            "x": 3.0,
            "y": 1.0,
            "rot": 0.0,
            "side": "BOT",
            "mirror": True,
            "pads": [
                {
                    "pin": "1",
                    "net": "SIG1",
                    "layers": ["BOT"],
                    "ax": 3.0,
                    "ay": 1.0,
                    "arot": 0.0,
                    "w": 0.5,
                    "h": 0.5,
                    "shape": "rect",
                }
            ],
        },
    }
    tuple_board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": base_comps,
        "tracks": [["TOP", "SIG1", -3.0, 0.0, 0.0, 0.0, 0.2]],
        "arcs": [["TOP", "SIG1", 0.0, 1.0, 1.0, 270.0, 360.0, 0.2]],
        "vias": [[1.0, 1.0, 0.45, 0.25, "SIG1", "TOP", "BOT"]],
        "regions": [["BOT", "SIG1", [[0.5, 0.5], [3.5, 0.5], [3.5, 1.5], [0.5, 1.5]], []]],
    }
    dict_board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": base_comps,
        "tracks": [{"id": "t0", "layer": "TOP", "net": "SIG1", "w": 0.2, "pts": [[-3.0, 0.0], [0.0, 0.0]]}],
        "arcs": [{"id": "a0", "layer": "TOP", "net": "SIG1", "cx": 0.0, "cy": 1.0, "r": 1.0, "sa": 270.0, "ea": 360.0, "w": 0.2}],
        "vias": [{"id": "v0", "x": 1.0, "y": 1.0, "d": 0.45, "h": 0.25, "net": "SIG1", "l1": "TOP", "l2": "BOT"}],
        "regions": [{"id": "r0", "layer": "BOT", "net": "SIG1", "pts": [[0.5, 0.5], [3.5, 0.5], [3.5, 1.5], [0.5, 1.5]], "holes": []}],
    }
    ck_t = route_check.check(tuple_board, None)
    ck_d = route_check.check(dict_board, None)
    assert ck_t["summary"]["open_connections"] == 0
    assert ck_d["summary"]["open_connections"] == 0
    assert ck_t["net_map"] == ck_d["net_map"] == {"SIG1": "done"}


def test_a6_diff_pair_bridges_off_center_pad_node_within_snap_tol() -> None:
    def _make_typec_board(cross_face: bool) -> dict:
        # Trace endpoints land 0.019 mm away from pad centers (> node_snap_tol=0.002, <= snap_tol=0.025).
        off = 0.019
        dp_tracks = [
            ["TOP", "DP", 0.0 + off, 0.0, 5.0, 0.0, 0.15],
            ["TOP", "DP", 0.0, 0.0, 0.0, 1.0, 0.15],  # A6 -> B6 bridge (1.0 mm)
        ]
        if cross_face:
            # Cross-face launch: DP launches from A6 (y=0), DM launches from B7 (y=1.5)
            dm_tracks = [
                ["TOP", "DM", 0.0 + off, 1.5, 5.0, 1.5, 0.15],
                ["TOP", "DM", 0.0, 1.5, -1.0, 1.5, 0.15],
                ["TOP", "DM", -1.0, 1.5, -1.0, 0.5, 0.15],
                ["TOP", "DM", -1.0, 0.5, 0.0, 0.5, 0.15],  # A7 -> B7 long bridge (3.0 mm)
            ]
        else:
            dm_tracks = [
                ["TOP", "DM", 0.0 + off, 0.5, 5.0, 0.5, 0.15],
                ["TOP", "DM", 0.0, 0.5, 0.0, 1.5, 0.15],  # A7 -> B7 symmetric bridge (1.0 mm)
            ]
        return {
            "layers": ["TOP", "BOT"],
            "outline": [[-5, -5], [10, -5], [10, 5], [-5, 5]],
            "comps": {
                "J1": {
                    "pkg": "USB-C-16P",
                    "x": 0.0,
                    "y": 0.75,
                    "rot": 0.0,
                    "side": "TOP",
                    "mirror": False,
                    "pads": [
                        {"pin": "A6", "net": "DP", "ax": 0.0, "ay": 0.0, "w": 0.3, "h": 0.6, "shape": "rect"},
                        {"pin": "B6", "net": "DP", "ax": 0.0, "ay": 1.0, "w": 0.3, "h": 0.6, "shape": "rect"},
                        {"pin": "A7", "net": "DM", "ax": 0.0, "ay": 0.5, "w": 0.3, "h": 0.6, "shape": "rect"},
                        {"pin": "B7", "net": "DM", "ax": 0.0, "ay": 1.5, "w": 0.3, "h": 0.6, "shape": "rect"},
                    ],
                },
                "U1": {
                    "pkg": "QFN-32",
                    "x": 5.0,
                    "y": 0.5,
                    "rot": 0.0,
                    "side": "TOP",
                    "mirror": False,
                    "pads": [
                        {"pin": "1", "net": "DP", "ax": 5.0, "ay": 0.0, "w": 0.3, "h": 0.3, "shape": "rect"},
                        {"pin": "2", "net": "DM", "ax": 5.0, "ay": 0.5 if not cross_face else 1.5, "w": 0.3, "h": 0.3, "shape": "rect"},
                    ],
                },
            },
            "tracks": dp_tracks + dm_tracks,
            "arcs": [],
            "vias": [],
            "regions": [],
        }

    rep_bad = check_diff_pairs(_make_typec_board(cross_face=True), None)
    pair = rep_bad["pairs"][0]
    assert pair["receiver_pads"]["D+"] == "U1.1"
    assert pair["receiver_pads"]["D-"] == "U1.2"
    assert rep_bad["summary"].get("CROSS_FACE_USB_LAUNCH") == 1
    assert rep_bad["summary"].get("DIFF_SKEW") == 1

    rep_ok = check_diff_pairs(_make_typec_board(cross_face=False), None)
    assert rep_ok["summary"].get("CROSS_FACE_USB_LAUNCH", 0) == 0
    assert rep_ok["summary"].get("DIFF_SKEW", 0) == 0


def test_a7_padfix_protects_interior_via_anchor() -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "comps": {
            "C1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "side": "TOP",
                "mirror": False,
                "pads": [
                    {"pin": "1", "net": "PWR_A", "ax": 0.0, "ay": 0.0, "w": 1.0, "h": 0.5, "shape": "rect"},
                ],
            }
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    route = {
        "tracks": [
            # Diagonal exit from C1.1 directly into via v1 (-0.8, 0.8), continuing orthogonally to v2 (-2.0, 0.8)
            {"id": "t1", "net": "PWR_A", "layer": "TOP", "w": 0.4, "pts": [[-2.0, 0.8], [-0.8, 0.8], [0.0, 0.0]]},
        ],
        "arcs": [],
        "vias": [
            {"id": "v1", "net": "PWR_A", "x": -0.8, "y": 0.8, "d": 0.5, "h": 0.25, "l1": "TOP", "l2": "BOT"},
            {"id": "v2", "net": "PWR_A", "x": -2.0, "y": 0.8, "d": 0.5, "h": 0.25, "l1": "TOP", "l2": "BOT"},
        ],
        "regions": [],
    }
    fixed, stats = padfix_route(board, route, min_clearance_mm=0.10)
    assert stats["fixed"] == 0
    assert stats["skipped"] == 1
    assert stats["skipped_details"][0]["reason"] == "via_anchor_protected"
    pts = fixed["tracks"][0]["pts"]
    assert LineString(pts).distance(Point(-0.8, 0.8)) < 1e-6
    assert LineString(pts).distance(Point(-2.0, 0.8)) < 1e-6

    # Also test a via sitting midway on segment E->F.
    route_mid = {
        "tracks": [
            {"id": "t2", "net": "PWR_A", "layer": "TOP", "w": 0.4, "pts": [[-2.0, 2.0], [0.0, 0.0]]},
        ],
        "arcs": [],
        "vias": [
            {"id": "vm", "net": "PWR_A", "x": -1.0, "y": 1.0, "d": 0.5, "h": 0.25, "l1": "TOP", "l2": "BOT"},
        ],
        "regions": [],
    }
    fixed_mid, stats_mid = padfix_route(board, route_mid, min_clearance_mm=0.10)
    assert stats_mid["fixed"] == 0
    assert stats_mid["skipped_details"][0]["reason"] == "via_on_exit"
    assert LineString(fixed_mid["tracks"][0]["pts"]).distance(Point(-1.0, 1.0)) < 1e-6


def test_a8_arcify_skip_nets_and_lock_diff_pairs(tmp_path: Path) -> None:
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10, -10], [20, -10], [20, 20], [-10, 20]],
        "comps": {
            "U1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "side": "TOP",
                "mirror": False,
                "pads": [
                    {"pin": "1", "net": "DP", "ax": 0.0, "ay": 0.0, "w": 0.3, "h": 0.3, "shape": "rect"},
                    {"pin": "2", "net": "DM", "ax": 0.0, "ay": 0.5, "w": 0.3, "h": 0.3, "shape": "rect"},
                    {"pin": "3", "net": "SIG1", "ax": 0.0, "ay": 3.0, "w": 0.3, "h": 0.3, "shape": "rect"},
                ],
            },
            "U2": {
                "x": 10.0,
                "y": 10.0,
                "rot": 0.0,
                "side": "TOP",
                "mirror": False,
                "pads": [
                    {"pin": "1", "net": "DP", "ax": 10.0, "ay": 10.0, "w": 0.3, "h": 0.3, "shape": "rect"},
                    {"pin": "2", "net": "DM", "ax": 10.0, "ay": 10.5, "w": 0.3, "h": 0.3, "shape": "rect"},
                    {"pin": "3", "net": "SIG1", "ax": 10.0, "ay": 13.0, "w": 0.3, "h": 0.3, "shape": "rect"},
                ],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    route = {
        "tracks": [
            {"id": "tdp", "net": "DP", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [5.0, 0.0], [5.0, 10.0], [10.0, 10.0]]},
            {"id": "tdm", "net": "DM", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.5], [4.5, 0.5], [4.5, 10.5], [10.0, 10.5]]},
            {"id": "tsig", "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[0.0, 3.0], [2.0, 3.0], [2.0, 13.0], [10.0, 13.0]]},
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    # 1. Explicit skip_nets
    ar_skip, st_skip = arcify_route(board, route, skip_nets={"DP", "DM"})
    assert st_skip["skipped_tracks"] == 2
    assert not any(a["net"] in ("DP", "DM") for a in ar_skip["arcs"])
    assert any(a["net"] == "SIG1" for a in ar_skip["arcs"])
    assert next(t for t in ar_skip["tracks"] if t["id"] == "tdp")["pts"] == route["tracks"][0]["pts"]
    assert next(t for t in ar_skip["tracks"] if t["id"] == "tdm")["pts"] == route["tracks"][1]["pts"]

    # 2. Automatic lock_diff_pairs + CLI
    ar_lock, st_lock = arcify_route(board, route, lock_diff_pairs=True)
    assert "DM:DP" in st_lock["locked_diff_pairs"] or "DP:DM" in st_lock["locked_diff_pairs"]
    assert not any(a["net"] in ("DP", "DM") for a in ar_lock["arcs"])
    assert any(a["net"] == "SIG1" for a in ar_lock["arcs"])

    bp = tmp_path / "b.json"
    sp = tmp_path / "s.json"
    op = tmp_path / "o.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    sp.write_text(json.dumps(route), encoding="utf-8")
    assert cli_main(["arcify", str(bp), str(sp), "-o", str(op), "--skip-nets", "DP,DM"]) == 0
    out_cli = json.loads(op.read_text(encoding="utf-8"))
    assert not any(a["net"] in ("DP", "DM") for a in out_cli["arcs"])
    assert any(a["net"] == "SIG1" for a in out_cli["arcs"])

    op2 = tmp_path / "o2.json"
    assert cli_main(["arcify", str(bp), str(sp), "-o", str(op2), "--lock-diff-pairs"]) == 0
    out_cli2 = json.loads(op2.read_text(encoding="utf-8"))
    assert not any(a["net"] in ("DP", "DM") for a in out_cli2["arcs"])
    assert any(a["net"] == "SIG1" for a in out_cli2["arcs"])
