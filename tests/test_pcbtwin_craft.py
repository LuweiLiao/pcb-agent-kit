"""Unit tests for the generalized Phase 2 pcbtwin.craft engine."""

from __future__ import annotations

import copy
import math
import sys
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from pcbtwin.core import route_check
from pcbtwin.craft import (
    arcify_route,
    check_region_clearance,
    finalize_route,
    make_c1_taper_region,
    make_multi_pad_region,
    make_via_pair_region,
    padfix_route,
    simulate_gnd_pours,
    solve_gnd_islands,
)


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    arot: float = 0.0,
    hole: float = 0.0,
    layers: list[str] | None = None,
) -> dict:
    th = hole > 1e-6
    return {
        "pin": pin,
        "net": net,
        "layers": layers if layers is not None else (["TOP", "BOT"] if th else [layer]),
        "th": th,
        "hole": hole,
        "ax": ax,
        "ay": ay,
        "arot": arot,
        "shape": shape,
        "w": w,
        "h": h,
        "lx": 0.0,
        "ly": 0.0,
        "lrot": 0.0,
    }


def _make_board(
    comps: dict,
    *,
    layers: list[str] | None = None,
    outline: list[list[float]] | None = None,
) -> dict:
    layers = layers or ["TOP", "BOT"]
    outline = outline or [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]]
    nets: dict[str, list] = {}
    for ref, comp in comps.items():
        for idx, p in enumerate(comp["pads"]):
            if p.get("net"):
                nets.setdefault(p["net"], []).append([ref, p["pin"], idx])
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "outline": outline,
        "cutouts": [],
        "layers": layers,
        "comps": comps,
        "nets": nets,
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
        "compregions": [],
    }


def _empty_route(**kwargs) -> dict:
    base = {"tracks": [], "arcs": [], "vias": [], "regions": [], "next_id": 1}
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# 1. padfix_route
# ---------------------------------------------------------------------------


def test_padfix_straightens_diagonal_exit_preserving_connectivity():
    board = _make_board(
        {
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_A", 0.0, 0.0, 0.6, 1.2)],
            },
            "R2": {
                "x": 4.0,
                "y": 0.5,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_A", 4.0, 0.5, 0.6, 1.2)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "SIG_A",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [0.5, 0.5], [4.0, 0.5]],
            }
        ],
        next_id=2,
    )
    orig_snapshot = copy.deepcopy(route)

    new_route, stats = padfix_route(board, route, min_clearance_mm=0.10, stub_margin_mm=0.05)

    assert route == orig_snapshot  # input not mutated
    assert stats["fixed"] == 1
    pts = new_route["tracks"][0]["pts"]
    assert len(pts) >= 4
    # First segment must exit horizontally (perpendicular to pad's vertical edge).
    dx = pts[1][0] - pts[0][0]
    dy = pts[1][1] - pts[0][1]
    assert abs(dy) < 1e-4 and dx >= 0.35

    # Connectivity must remain 100% intact.
    ck = route_check.check(board, new_route)
    assert ck["summary"]["open_connections"] == 0


def test_padfix_direct_two_point_diagonal_exit():
    board = _make_board(
        {
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_B", 0.0, 0.0, 1.2, 0.5)],
            },
            "U2": {
                "x": 2.5,
                "y": 1.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_B", 2.5, 1.0, 0.5, 0.5, shape="circle")],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "SIG_B",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [2.5, 1.0]],
            }
        ],
        next_id=2,
    )
    new_route, stats = padfix_route(board, route)
    assert stats["fixed"] == 1
    pts = new_route["tracks"][0]["pts"]
    assert abs(pts[1][1] - pts[0][1]) < 1e-4  # exits along pad's long X axis
    assert pts[1][0] >= 0.65
    assert route_check.check(board, new_route)["summary"]["open_connections"] == 0


def test_padfix_skips_when_obstacle_blocks_clearance():
    board = _make_board(
        {
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_A", 0.0, 0.0, 0.6, 1.2)],
            },
            "R2": {
                "x": 4.0,
                "y": 0.5,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_A", 4.0, 0.5, 0.6, 1.2)],
            },
            "OBS": {
                "x": 0.55,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "OTHER", 0.55, 0.0, 0.35, 0.40)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "SIG_A",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [0.5, 0.5], [4.0, 0.5]],
            }
        ],
        next_id=2,
    )
    new_route, stats = padfix_route(board, route, min_clearance_mm=0.12)
    assert stats["fixed"] == 0
    assert stats["skipped"] == 1
    assert new_route["tracks"][0]["pts"] == route["tracks"][0]["pts"]


# ---------------------------------------------------------------------------
# 2. arcify_route
# ---------------------------------------------------------------------------


def test_arcify_concentric_parallel_bundle():
    pitch = 0.40
    board = _make_board(
        {
            "J1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "BUS0", 0.0, 0.0, 0.25, 0.25, shape="circle"),
                    _pad("2", "BUS1", 0.0, -pitch, 0.25, 0.25, shape="circle"),
                ],
            },
            "J2": {
                "x": 4.0,
                "y": 4.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "BUS0", 4.0, 4.0, 0.25, 0.25, shape="circle"),
                    _pad("2", "BUS1", 4.0 + pitch, 4.0, 0.25, 0.25, shape="circle"),
                ],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "BUS0",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [4.0, 0.0], [4.0, 4.0]],
            },
            {
                "id": "t2",
                "net": "BUS1",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, -pitch], [4.0 + pitch, -pitch], [4.0 + pitch, 4.0]],
            },
        ],
        next_id=3,
    )

    new_route, stats = arcify_route(
        board, route, max_radius_mm=2.5, min_radius_mm=0.15, pad_margin_mm=0.12
    )

    assert stats["arcs_created"] == 2
    assert stats["concentric_bundles"] == 1
    assert stats["remaining_conflicts"] == 0
    arcs = {a["net"]: a for a in new_route["arcs"]}
    assert set(arcs.keys()) == {"BUS0", "BUS1"}

    # Exact schema keys present on each native arc.
    for arc in arcs.values():
        assert {"id", "net", "layer", "cx", "cy", "r", "sa", "ea", "w"} <= set(arc.keys())

    # Concentric check: shared center and r_outer = r_inner + pitch.
    a0, a1 = arcs["BUS0"], arcs["BUS1"]
    assert math.hypot(a0["cx"] - a1["cx"], a0["cy"] - a1["cy"]) < 1e-3
    assert abs((a1["r"] - a0["r"]) - pitch) < 1e-3

    # Connectivity through straight tracks + native arcs must remain 0 open.
    ck = route_check.check(board, new_route)
    assert ck["summary"]["open_connections"] == 0


def test_arcify_shrinks_and_dissolves_on_obstacle():
    # Obstacle positioned inside the 90-degree turn forces arc radius to shrink.
    # For corner at (4, 0) turning north to (4, 4), full r=2.5 puts arc midpoint
    # at (4 - 2.5*(1 - 1/sqrt(2)), 2.5*(1 - 1/sqrt(2))) ≈ (3.268, 0.732).
    board_shrink = _make_board(
        {
            "P1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG1", 0.0, 0.0, 0.25, 0.25, shape="circle")],
            },
            "P2": {
                "x": 4.0,
                "y": 4.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG1", 4.0, 4.0, 0.25, 0.25, shape="circle")],
            },
            "OBS": {
                "x": 3.25,
                "y": 0.75,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "FOREIGN", 3.25, 0.75, 0.40, 0.40, shape="circle")],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "SIG1",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [4.0, 0.0], [4.0, 4.0]],
            }
        ],
        next_id=2,
    )

    shrunk_route, stats_s = arcify_route(
        board_shrink, route, min_clearance_mm=0.12, max_radius_mm=2.5, min_radius_mm=0.15
    )
    assert stats_s["remaining_conflicts"] == 0
    assert stats_s["arcs_created"] == 1
    assert shrunk_route["arcs"][0]["r"] < 2.2  # forced smaller than unconstrained max
    assert route_check.check(board_shrink, shrunk_route)["summary"]["open_connections"] == 0

    # Now place a larger obstacle centered at (3.25, 0.75) that stays clear of the sharp
    # L-corner (distance = 0.75 - 0.55 - 0.06 = 0.14 >= 0.12) while blocking every arc radius
    # down to min_radius_mm=0.85 -> arc must iteratively shrink and dissolve back to sharp.
    board_dissolve = copy.deepcopy(board_shrink)
    board_dissolve["comps"]["OBS"]["pads"][0]["ax"] = 3.25
    board_dissolve["comps"]["OBS"]["pads"][0]["ay"] = 0.75
    board_dissolve["comps"]["OBS"]["pads"][0]["w"] = 1.10
    board_dissolve["comps"]["OBS"]["pads"][0]["h"] = 1.10

    dissolved_route, stats_d = arcify_route(
        board_dissolve, route, min_clearance_mm=0.12, max_radius_mm=2.5, min_radius_mm=0.85
    )
    assert stats_d["arcs_created"] == 0
    assert stats_d["sharp_kept"] == 1
    assert stats_d["remaining_conflicts"] == 0
    assert route_check.check(board_dissolve, dissolved_route)["summary"]["open_connections"] == 0

    # Also verify spandrel jump-over protection: a small obstacle sitting close inside
    # the corner at (3.72, 0.28) cannot be jumped over by r=2.5; it forces dissolve!
    board_jump = copy.deepcopy(board_shrink)
    board_jump["comps"]["OBS"]["pads"][0]["ax"] = 3.72
    board_jump["comps"]["OBS"]["pads"][0]["ay"] = 0.28
    board_jump["comps"]["OBS"]["pads"][0]["w"] = 0.20
    board_jump["comps"]["OBS"]["pads"][0]["h"] = 0.20

    jump_route, stats_j = arcify_route(
        board_jump, route, min_clearance_mm=0.12, max_radius_mm=2.5, min_radius_mm=0.50
    )
    assert stats_j["arcs_created"] == 0
    assert stats_j["remaining_conflicts"] == 0
    assert route_check.check(board_jump, jump_route)["summary"]["open_connections"] == 0


def test_arcify_merges_45_chamfer_and_respects_pad_via_margins():
    board = _make_board(
        {
            "P1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "CLK", 0.0, 0.0, 0.40, 0.40, shape="circle")],
            },
            "P2": {
                "x": 4.0,
                "y": 4.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "CLK", 4.0, 4.0, 0.40, 0.40, shape="circle")],
            },
        }
    )
    # Two 45-degree turns with 0.707 mm chamfer merge into one clean 90-degree arc!
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "CLK",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [3.5, 0.0], [4.0, 0.5], [4.0, 4.0]],
            }
        ],
        vias=[{"id": "v1", "net": "CLK", "x": 2.0, "y": 0.0, "d": 0.30, "h": 0.15}],
        next_id=2,
    )
    new_route, stats = arcify_route(
        board, route, max_radius_mm=3.0, min_radius_mm=0.15, pad_margin_mm=0.20, via_margin_mm=0.20
    )
    assert stats["arcs_created"] == 1
    assert stats["remaining_conflicts"] == 0
    arc = new_route["arcs"][0]
    span = (arc["ea"] - arc["sa"]) % 360.0
    assert span == pytest.approx(90.0, abs=0.5)
    # Arc start must stay strictly past via (x=2.0, r=0.15) + via_margin_mm=0.20 => x >= 2.35!
    assert arc["cx"] >= 2.35 - 1e-3
    assert route_check.check(board, new_route)["summary"]["open_connections"] == 0


def test_padfix_skips_square_pads_and_honors_placements():
    board = _make_board(
        {
            "SQ": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SQNET", 0.0, 0.0, 0.50, 0.50)],
            },
            "R_MOV": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "MOVNET", 0.0, 0.0, 0.60, 1.20)],
            },
            "R_DST": {
                "x": 6.0,
                "y": 3.5,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "MOVNET", 6.0, 3.5, 0.60, 1.20)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t_sq",
                "net": "SQNET",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[0.0, 0.0], [0.5, 0.5], [3.0, 0.5]],
            },
            {
                "id": "t_mov",
                "net": "MOVNET",
                "layer": "TOP",
                "w": 0.12,
                "pts": [[2.0, 3.0], [2.5, 3.5], [6.0, 3.5]],
            },
        ],
        next_id=3,
    )
    placements = {"R_MOV": {"x": 2.0, "y": 3.0, "rot": 0.0, "mirror": False}}
    new_route, stats = padfix_route(
        board, route, placements=placements, min_aspect=1.15, stub_margin_mm=0.05
    )
    assert stats["fixed"] == 1
    assert stats["details"][0]["track_id"] == "t_mov"
    assert new_route["tracks"][0]["pts"] == route["tracks"][0]["pts"]
    assert route_check.check(board, new_route, placements=placements)["summary"]["open_connections"] == 0


# ---------------------------------------------------------------------------
# 3. finalize_route
# ---------------------------------------------------------------------------


def test_finalize_splits_at_bga_zone_and_widens_external_half():
    board = _make_board(
        {
            "U1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("A1", "NET1", 0.0, 0.0, 0.25, 0.25, shape="circle")],
            },
            "R1": {
                "x": 5.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "NET1", 5.0, 0.0, 0.50, 0.50)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "NET1",
                "layer": "TOP",
                "w": 0.090,
                "pts": [[0.0, 0.0], [5.0, 0.0]],
            }
        ],
        next_id=2,
    )
    zones = [{"x0": -2.0, "y0": -2.0, "x1": 2.0, "y1": 2.0, "layers": ["TOP"]}]

    new_route, stats = finalize_route(
        board,
        route,
        zones=zones,
        default_min_width_mm=0.1016,
        inner_width_mm=0.090,
        min_clearance_mm=0.10,
    )

    assert stats["tracks_split"] == 1
    assert len(new_route["tracks"]) == 2
    by_x = sorted(new_route["tracks"], key=lambda tr: tr["pts"][0][0])
    inner_tr, outer_tr = by_x[0], by_x[1]
    assert inner_tr["w"] == pytest.approx(0.090, abs=1e-4)
    assert outer_tr["w"] >= 0.1016 - 1e-6
    # Split point must be near the x=2.0 zone edge (conservatively inset inside).
    assert 1.85 <= inner_tr["pts"][-1][0] <= 2.01
    assert inner_tr["pts"][-1] == outer_tr["pts"][0]
    assert route_check.check(board, new_route)["summary"]["open_connections"] == 0


def test_finalize_respects_clearance_and_pad_escape():
    board = _make_board(
        {
            "U1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "FINE1", 0.0, 0.0, 0.09, 0.25),
                    _pad("2", "FINE2", 0.0, 0.195, 0.09, 0.25),
                ],
            },
            "R1": {
                "x": 3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "FINE1", 3.0, 0.0, 0.50, 0.50)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "FINE1",
                "layer": "TOP",
                "w": 0.090,
                "pts": [[0.0, 0.0], [3.0, 0.0]],
            }
        ],
        next_id=2,
    )
    new_route, stats = finalize_route(
        board,
        route,
        zones=None,
        default_min_width_mm=0.120,
        inner_width_mm=0.090,
        pad_escape_mm=0.35,
        min_clearance_mm=0.10,
    )
    assert stats["pad_escape_kept"] >= 1
    assert len(new_route["tracks"]) == 2
    by_x = sorted(new_route["tracks"], key=lambda tr: tr["pts"][0][0])
    assert by_x[0]["w"] == pytest.approx(0.090, abs=1e-4)
    assert by_x[1]["w"] == pytest.approx(0.120, abs=1e-4)
    assert route_check.check(board, new_route)["summary"]["open_connections"] == 0


# ---------------------------------------------------------------------------
# 4. region_taper
# ---------------------------------------------------------------------------


def test_region_builders_produce_valid_non_self_intersecting_polygons():
    # Dual-via aligned regions (axis-aligned & diagonal).
    vp_regs = make_via_pair_region(
        "PWR_3V3", (1.0, 2.0), (1.45, 2.0), ["TOP", "BOT"], pad_half_mm=0.18, chamfer_mm=0.06
    )
    assert len(vp_regs) == 2
    assert [r["layer"] for r in vp_regs] == ["TOP", "BOT"]
    for reg in vp_regs:
        poly = Polygon(reg["pts"])
        assert poly.is_valid and not poly.is_empty and poly.area > 0.1
        assert poly.contains(Point(1.0, 2.0)) and poly.contains(Point(1.45, 2.0))

    vp_diag = make_via_pair_region("PWR_3V3", (0.0, 0.0), (0.5, 0.5), ["TOP"])
    poly_diag = Polygon(vp_diag[0]["pts"])
    assert poly_diag.is_valid and poly_diag.contains(Point(0.0, 0.0)) and poly_diag.contains(Point(0.5, 0.5))

    # Multi-pad cluster region (triangle + collinear).
    cluster = make_multi_pad_region(
        "PWR_5V", "BOT", [(0.0, 0.0), (0.8, 0.0), (0.4, 0.7)], pad_half_mm=0.25, chamfer_mm=0.06
    )
    poly_cl = Polygon(cluster["pts"])
    assert poly_cl.is_valid and poly_cl.is_simple and poly_cl.area > 0.5
    for pt in [(0.0, 0.0), (0.8, 0.0), (0.4, 0.7)]:
        assert poly_cl.contains(Point(pt))

    collinear = make_multi_pad_region(
        "PWR_5V", "TOP", [(0.0, 0.0), (0.5, 0.0), (1.0, 0.0)], pad_half_mm=0.20, chamfer_mm=0.05
    )
    poly_col = Polygon(collinear["pts"])
    assert poly_col.is_valid and poly_col.contains(Point(0.5, 0.0))

    # C1 smooth tangent taper (both n_arc=8 smooth endcaps and n_arc=0 compact).
    taper = make_c1_taper_region("PWR_CORE", "TOP", (0.0, 0.0), 0.40, (0.60, 0.0), 0.10, n_arc=8)
    poly_t = Polygon(taper["pts"])
    assert poly_t.is_valid and poly_t.is_simple
    assert poly_t.contains(Point(0.0, 0.0)) and poly_t.contains(Point(0.60, 0.0))
    # Bounds must never bulge outside circle radius w1/2 = 0.20.
    _, y0, _, y1 = poly_t.bounds
    assert y0 >= -0.2005 and y1 <= 0.2005

    taper_rev = make_c1_taper_region("PWR_CORE", "TOP", (0.0, 0.0), 0.10, (0.60, 0.0), 0.40, n_arc=6)
    poly_tr = Polygon(taper_rev["pts"])
    assert poly_tr.is_valid and poly_tr.is_simple

    taper_compact = make_c1_taper_region("PWR_CORE", "TOP", (0.0, 0.0), 0.40, (0.60, 0.0), 0.10, n_arc=0)
    poly_tc = Polygon(taper_compact["pts"])
    assert poly_tc.is_valid and poly_tc.is_simple


def test_check_region_clearance_detects_foreign_conflict_and_ignores_same_net():
    board = _make_board(
        {
            "U1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "PWR_3V3", 0.0, 0.0, 0.30, 0.30),
                    _pad("2", "SIG_ADJ", 0.55, 0.0, 0.30, 0.30),
                ],
            }
        }
    )
    route = _empty_route()

    # Region from x=-0.20 to x=+0.35 leaves only 0.05 mm to SIG_ADJ (left edge at 0.40).
    bad_reg = {
        "id": "r_test",
        "net": "PWR_3V3",
        "layer": "TOP",
        "pts": [[-0.20, -0.20], [0.35, -0.20], [0.35, 0.20], [-0.20, 0.20]],
    }
    viols = check_region_clearance(board, route, bad_reg, min_clearance_mm=0.125)
    assert len(viols) == 1
    assert viols[0]["other_net"] == "SIG_ADJ"
    assert viols[0]["distance_mm"] == pytest.approx(0.05, abs=1e-3)
    assert viols[0]["shortfall_mm"] == pytest.approx(0.075, abs=1e-3)

    # Pull right edge back to x=+0.20 -> 0.20 mm clearance >= 0.125 -> 0 violations.
    good_reg = dict(bad_reg, pts=[[-0.20, -0.20], [0.20, -0.20], [0.20, 0.20], [-0.20, 0.20]])
    assert check_region_clearance(board, route, good_reg, min_clearance_mm=0.125) == []


# ---------------------------------------------------------------------------
# 5. gnd_solve (IRON RULE + split island stitching)
# ---------------------------------------------------------------------------


def test_solve_gnd_islands_enforces_owner_authorization_iron_rule():
    board = _make_board(
        {
            "U1": {
                "x": -2.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", -2.0, 0.0, 0.6, 0.6)],
            }
        }
    )
    route = _empty_route()
    snapshot = copy.deepcopy(route)

    with pytest.raises(PermissionError, match="authorize_gnd=True"):
        solve_gnd_islands(board, route)

    with pytest.raises(PermissionError, match="reserved for the board owner"):
        solve_gnd_islands(board, route, authorize_gnd=False)

    assert route == snapshot


def test_gnd_solve_detects_split_island_and_stitches_into_one_component():
    # 2-layer 10x10 mm synthetic board:
    # A full-height TOP signal track at x=0 slices TOP GND pour into Left & Right islands.
    # BOT is a continuous open return layer.
    board = _make_board(
        {
            "U1": {
                "x": -3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", -3.0, 0.0, 0.30, 0.30)],
            },
            "U2": {
                "x": 3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", 3.0, 0.0, 0.30, 0.30)],
            },
            "C_BOT": {
                "x": -3.0,
                "y": 2.0,
                "rot": 0.0,
                "mirror": True,
                "side": "BOT",
                "pads": [_pad("1", "GND", -3.0, 2.0, 0.60, 0.60, layer="BOT")],
            },
        },
        layers=["TOP", "BOT"],
        outline=[[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
    )
    # Existing via connects Left TOP island to BOT pour; Right TOP island (U2.1) is isolated!
    route = _empty_route(
        tracks=[
            {
                "id": "t_split",
                "net": "SIG_WALL",
                "layer": "TOP",
                "w": 0.20,
                "pts": [[0.0, -4.9], [0.0, 4.9]],
            }
        ],
        vias=[
            {"id": "v_left", "net": "GND", "x": -2.0, "y": 0.0, "d": 0.35, "h": 0.20}
        ],
        next_id=2,
    )

    sim_before = simulate_gnd_pours(board, route)
    assert len(sim_before["components"]) == 2
    assert len(sim_before["isolated_islands"]) == 1
    assert sim_before["unconnected_pads"] == ["U2.1"]

    new_route, report = solve_gnd_islands(
        board,
        route,
        authorize_gnd=True,
        via_d=0.35,
        via_h=0.20,
        min_clearance_mm=0.126,
        grid_step_mm=0.10,
    )

    assert report["solved"] is True
    assert report["before"]["components"] == 2
    assert report["before"]["isolated_islands"] == 1
    assert report["after"]["components"] == 1
    assert report["after"]["isolated_islands"] == 0
    assert report["after"]["unconnected_pads"] == []
    assert len(report["vias_added"]) >= 1

    # Verify newly placed via stays strictly clear of SIG_WALL and does not clip U2.1 (0.30x0.30 < 0.35 via).
    sig_wall_geom = LineString([(0.0, -4.9), (0.0, 4.9)]).buffer(0.10, quad_segs=12)
    u2_pad_geom = Polygon(
        [(2.85, -0.15), (3.15, -0.15), (3.15, 0.15), (2.85, 0.15)]
    )
    for v in report["vias_added"]:
        vg = Point(v["x"], v["y"]).buffer(v["d"] / 2.0, quad_segs=16)
        assert vg.distance(sig_wall_geom) >= 0.126 - 1e-4
        # Must not partially bite small 0.30mm pad edge.
        assert not vg.intersects(u2_pad_geom)

    # Confirm via independent re-simulation.
    sim_after = simulate_gnd_pours(board, new_route)
    assert len(sim_after["components"]) == 1
    assert sim_after["isolated_islands"] == []
    assert sim_after["unconnected_pads"] == []


def test_gnd_solve_bootstraps_unseeded_bottom_plane():
    # Neither Left nor Right TOP island has an initial via; solver should stitch both via BOT!
    board = _make_board(
        {
            "U1": {
                "x": -3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", -3.0, 0.0, 0.60, 0.60)],
            },
            "U2": {
                "x": 3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", 3.0, 0.0, 0.60, 0.60)],
            },
        },
        layers=["TOP", "BOT"],
        outline=[[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t_split",
                "net": "SIG_WALL",
                "layer": "TOP",
                "w": 0.20,
                "pts": [[0.0, -4.9], [0.0, 4.9]],
            }
        ],
        next_id=2,
    )

    new_route, report = solve_gnd_islands(board, route, authorize_gnd=True, grid_step_mm=0.10)
    assert report["before"]["components"] == 2
    assert report["solved"] is True
    assert report["after"]["components"] == 1
    assert len(report["vias_added"]) == 2
    assert report["after"]["pour_area_mm2"]["BOT"] > 50.0


def test_gnd_solve_boxed_in_pad_falls_back_to_short_bridge():
    # U2.1 is a tiny 0.25x0.25 pad boxed on 3 sides by foreign tracks so no TOP pour reaches it
    # and no VIPPO fits inside U2.1, leaving an open exit to the east into the MAIN TOP pour.
    board = _make_board(
        {
            "U1": {
                "x": -3.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", -3.0, 0.0, 0.60, 0.60)],
            },
            "U2": {
                "x": 2.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "GND", 2.0, 0.0, 0.18, 0.18)],
            },
        },
        layers=["TOP", "BOT"],
        outline=[[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
    )
    # 3-sided tight U-corridor around U2.1 (2.0, 0.0): walls at y=±0.23 (w=0.08) leave only
    # 0.124mm after 0.128mm pour clearance (< 0.14mm min_neck_mm, so pour cannot enter),
    # while a 0.10mm bridge track at y=0 clears both walls by 0.14mm >= 0.12mm!
    route = _empty_route(
        tracks=[
            {"id": "w_n", "net": "S1", "layer": "TOP", "w": 0.08, "pts": [[1.70, 0.23], [2.50, 0.23]]},
            {"id": "w_s", "net": "S2", "layer": "TOP", "w": 0.08, "pts": [[1.70, -0.23], [2.50, -0.23]]},
            {"id": "w_w", "net": "S3", "layer": "TOP", "w": 0.08, "pts": [[1.70, -0.23], [1.70, 0.23]]},
        ],
        vias=[{"id": "v_main", "net": "GND", "x": -3.0, "y": 0.0, "d": 0.35, "h": 0.20}],
        next_id=2,
    )
    sim_before = simulate_gnd_pours(board, route)
    assert "U2.1" in sim_before["unconnected_pads"]

    new_route, report = solve_gnd_islands(
        board, route, authorize_gnd=True, min_clearance_mm=0.12, grid_step_mm=0.05
    )
    assert report["solved"] is True
    assert report["after"]["components"] == 1
    assert report["after"]["unconnected_pads"] == []
    assert len(report["tracks_added"]) >= 1


# ---------------------------------------------------------------------------
# 6. End-to-end craftsmanship pipeline: padfix -> arcify -> finalize
# ---------------------------------------------------------------------------


def test_end_to_end_padfix_arcify_finalize_pipeline():
    board = _make_board(
        {
            "U1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "DATA0", 0.0, 0.0, 0.50, 1.00)],
            },
            "U2": {
                "x": 5.0,
                "y": 4.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "DATA0", 5.0, 4.0, 0.50, 1.00)],
            },
        }
    )
    route = _empty_route(
        tracks=[
            {
                "id": "t1",
                "net": "DATA0",
                "layer": "TOP",
                "w": 0.090,
                "pts": [[0.0, 0.0], [0.6, 0.6], [5.0, 0.6], [5.0, 4.0]],
            }
        ],
        next_id=2,
    )
    zones = [{"x0": -1.5, "y0": -1.5, "x1": 1.5, "y1": 1.5, "layers": ["TOP"]}]

    r1, st_pf = padfix_route(board, route)
    assert st_pf["fixed"] == 1

    r2, st_arc = arcify_route(board, r1)
    assert st_arc["arcs_created"] >= 1
    assert st_arc["remaining_conflicts"] == 0

    r3, st_fin = finalize_route(board, r2, zones=zones, default_min_width_mm=0.1016, inner_width_mm=0.090)
    assert st_fin["segments_widened"] >= 1
    assert any(tr["w"] >= 0.1016 - 1e-6 for tr in r3["tracks"])
    assert route_check.check(board, r3)["summary"]["open_connections"] == 0
