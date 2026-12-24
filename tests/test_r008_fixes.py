"""Synthetic unit tests for cross-board craft, DFM, and audit fixes.

Zero board-specific identifiers, chip names, coordinates, or local paths.
"""
from __future__ import annotations

from copy import deepcopy

import pytest

from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.craft.arcify import arcify_route
from pcbtwin.craft.padfix import _pad_acute_notches, padfix_route


def _smd_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    rot: float = 0.0,
    mask_exp: float | None = None,
) -> dict:
    pad: dict = {
        "pin": pin,
        "net": net,
        "ax": ax,
        "ay": ay,
        "w": w,
        "h": h,
        "layer": layer,
        "shape": shape,
        "rot": rot,
        "th": False,
        "hole": 0.0,
    }
    if mask_exp is not None:
        pad["mask_exp"] = mask_exp
    return pad


# ---------------------------------------------------------------------------
# A1: padfix incremental craft-defect regression guards & oval/ellipse skip
# ---------------------------------------------------------------------------


def test_a1_pad_acute_notches_skips_oval_and_ellipse_pads() -> None:
    # Matches net_audit PAD_ACUTE_NOTCH semantics: rounded oval/ellipse caps are skipped.
    from pcbtwin.craft._geom import extract_pads

    for shape in ("circle", "round", "oval", "ellipse"):
        board = {
            "layers": ["TOP", "BOT"],
            "comps": {
                "U_OVAL": {
                    "pkg": "SOT",
                    "x": 0.0,
                    "y": 0.0,
                    "pads": [_smd_pad("1", "NET_A", 0.0, 0.0, 0.35, 1.60, shape=shape)],
                }
            },
        }
        pad = extract_pads(board)[0]
        assert _pad_acute_notches([[0.0, 0.2], [1.4, 1.6]], 0.18, pad) == []


def test_a1_padfix_blocks_new_false_90_cap_and_end_hook_and_bad_corner() -> None:
    # Elongated pad where a diagonal exit would otherwise be dog-legged or shifted
    # into a short 45-deg cap (FALSE_90_CAP) / END_HOOK / cross-track BAD_CORNER.
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-5.0, -5.0], [10.0, -5.0], [10.0, 5.0], [-5.0, 5.0]],
        "comps": {
            "P_SRC": {
                "pkg": "R0603",
                "x": 0.0,
                "y": 0.0,
                "pads": [_smd_pad("1", "SIG_X", 0.0, 0.0, 0.80, 1.20)],
            },
            "P_DST": {
                "pkg": "R0603",
                "x": 3.0,
                "y": 0.0,
                "pads": [_smd_pad("1", "SIG_X", 3.0, 0.0, 0.80, 1.20)],
            },
        },
    }
    # Diagonal segment exits P_SRC and connects to an orthogonal vertical stub at (1.0, 0.72)
    # whose corner rewrite with a second track could otherwise form a cross-track BAD_CORNER.
    route = {
        "tracks": [
            {
                "id": "t_diag",
                "net": "SIG_X",
                "layer": "TOP",
                "w": 0.15,
                "pts": [[0.0, 0.0], [0.75, 0.65], [1.80, 0.65]],
            },
            {
                "id": "t_leg",
                "net": "SIG_X",
                "layer": "TOP",
                "w": 0.15,
                "pts": [[1.80, 0.65], [3.0, 0.0]],
            },
        ]
    }
    orig_route = deepcopy(route)
    before = scan_craft_defects(board, route, skip_nets=set())
    fixed, _stats = padfix_route(board, route, min_clearance_mm=0.10)
    after = scan_craft_defects(board, fixed, skip_nets=set())

    assert route == orig_route
    guarded = (
        "BAD_CORNER",
        "END_HOOK",
        "FALSE_90_CAP",
        "Z_KINK",
        "V_SPIKE",
        "ACUTE_JUNCTION",
        "PAD_ACUTE_NOTCH",
    )
    for kind in guarded:
        assert after["summary"].get(kind, 0) <= before["summary"].get(kind, 0), (
            f"padfix regressed {kind}: {before['summary'].get(kind, 0)} -> {after['summary'].get(kind, 0)}"
        )


def test_a1_padfix_guards_cross_track_90_deg_corner() -> None:
    # A 45-deg exit meeting a separate track on the same net: shifting the exit
    # straight horizontally to meet a vertical segment creates a cross-track BAD_CORNER.
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-5.0, -5.0], [10.0, -5.0], [10.0, 5.0], [-5.0, 5.0]],
        "comps": {
            "P1": {
                "pkg": "R0603",
                "x": 0.0,
                "y": 0.0,
                "pads": [_smd_pad("1", "SIG_T", 0.0, 0.0, 0.60, 1.40)],
            },
        },
    }
    route = {
        "tracks": [
            {
                "id": "t_main",
                "net": "SIG_T",
                "layer": "TOP",
                "w": 0.16,
                "pts": [[0.0, 0.0], [0.80, 0.80]],
            },
            {
                "id": "t_vert",
                "net": "SIG_T",
                "layer": "TOP",
                "w": 0.16,
                "pts": [[0.80, 0.80], [0.80, 3.00]],
            },
        ]
    }
    before = scan_craft_defects(board, route, skip_nets=set())
    fixed, _stats = padfix_route(board, route, min_clearance_mm=0.10)
    after = scan_craft_defects(board, fixed, skip_nets=set())

    assert after["summary"].get("BAD_CORNER", 0) <= before["summary"].get("BAD_CORNER", 0)
    assert after["summary"].get("FALSE_90_CAP", 0) <= before["summary"].get("FALSE_90_CAP", 0)
    assert after["summary"].get("END_HOOK", 0) <= before["summary"].get("END_HOOK", 0)


# ---------------------------------------------------------------------------
# A2: arcify supports both dict-format and compact-list board vias/tracks/arcs
# ---------------------------------------------------------------------------


def test_a2_arcify_supports_dict_and_compact_via_formats() -> None:
    base_comps = {
        "A": {"pkg": "R0603", "x": 0.0, "y": 0.0, "pads": [_smd_pad("1", "NET_S", 0.0, 0.0, 0.5, 0.5)]},
        "B": {"pkg": "R0603", "x": 6.0, "y": 3.0, "pads": [_smd_pad("1", "NET_S", 6.0, 3.0, 0.5, 0.5)]},
    }
    board_dict = {
        "layers": ["TOP", "BOT"],
        "outline": [[-2, -2], [8, -2], [8, 5], [-2, 5]],
        "comps": base_comps,
        "tracks": [
            {"id": "bt0", "net": "NET_OTH", "layer": "TOP", "w": 0.2, "pts": [[-1, 3], [2, 3]]}
        ],
        "arcs": [
            {"id": "ba0", "net": "NET_OTH", "layer": "TOP", "cx": 2.0, "cy": 2.5, "r": 0.5, "sa": 90.0, "ea": 180.0, "w": 0.2}
        ],
        "vias": [
            {"id": "bv0", "net": "NET_S", "x": 6.0, "y": 3.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"}
        ],
        "regions": [],
    }
    board_list = {
        "layers": ["TOP", "BOT"],
        "outline": [[-2, -2], [8, -2], [8, 5], [-2, 5]],
        "comps": base_comps,
        "tracks": [["TOP", "NET_OTH", -1.0, 3.0, 2.0, 3.0, 0.2]],
        "arcs": [["TOP", "NET_OTH", 2.0, 2.5, 0.5, 90.0, 180.0, 0.2]],
        "vias": [[6.0, 3.0, 0.40, 0.20, "NET_S", "TOP", "BOT"]],
        "regions": [],
    }
    route = {
        "tracks": [
            {
                "id": "t0",
                "net": "NET_S",
                "layer": "TOP",
                "w": 0.20,
                "pts": [[0.0, 0.0], [2.5, 0.0], [5.0, 2.5], [6.0, 3.0]],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }

    res_dict, st_dict = arcify_route(board_dict, route)
    res_list, st_list = arcify_route(board_list, route)
    assert st_dict["arcs_created"] == st_list["arcs_created"]
    assert len(res_dict["arcs"]) == len(res_list["arcs"])
    assert len(res_dict["tracks"]) == len(res_list["tracks"])


# ---------------------------------------------------------------------------
# A3: fab_dfm preserves per-pad metadata when pin strings collide
# ---------------------------------------------------------------------------


def test_a3_fab_dfm_duplicate_pin_names_preserve_individual_metadata() -> None:
    # Two pads in the same synthetic group share pin string "38".
    # Pad #0 has mask_exp=0.0 (no sliver with pad #1 on NET_B at gap=0.12 mm);
    # Pad #1 has mask_exp=0.10 (overwrites key "FREE.38" in old code -> false MASK_OVERLAP!).
    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-5, -5], [10, -5], [10, 5], [-5, 5]],
        "comps": {
            "_FREE_PADS": {
                "pkg": "FREE",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("38", "NET_A", 0.0, 0.0, 0.60, 0.60, mask_exp=0.0),
                    _smd_pad("38", "NET_C", 5.0, 0.0, 0.60, 0.60, mask_exp=0.10),
                ],
            },
            "R_NB": {
                "pkg": "R0603",
                "x": 0.72,
                "y": 0.0,
                "pads": [_smd_pad("1", "NET_B", 0.72, 0.0, 0.60, 0.60, mask_exp=0.0)],
            },
        },
    }
    report = check_fab_dfm(board, min_mask_web_mm=0.10)
    mask_viols = [v for v in report["violations"] if v["type"] in ("MASK_OVERLAP", "MASK_SLIVER")]
    # Gap between NET_A (x=[-0.3, 0.3]) and NET_B (x=[0.42, 1.02]) is 0.12 mm; with exp_a=0.0, exp_b=0.0
    # mask_web = 0.12 >= 0.10 -> zero mask violations!
    assert mask_viols == []


# ---------------------------------------------------------------------------
# A4: ASYMMETRIC_DUAL_VIA BGA dog-bone separation & single-layer power island
# ---------------------------------------------------------------------------


def test_a4_bga_080_pitch_dogbones_are_not_clustered_as_dual_via() -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-5, -5], [10, -5], [10, 5], [-5, 5]],
        "tracks": [
            {"id": "t0", "net": "IO_SIG", "layer": "TOP", "w": 0.15, "pts": [[-2.0, 0.0], [0.0, 0.0]]},
            {"id": "t1", "net": "IO_SIG", "layer": "BOT", "w": 0.15, "pts": [[0.0, 0.0], [0.80, 0.0], [1.60, 0.0]]},
            {"id": "t2", "net": "IO_SIG", "layer": "L3", "w": 0.15, "pts": [[0.80, 0.0], [3.0, 0.0]]},
        ],
        "vias": [
            {"id": "v_bga0", "net": "IO_SIG", "x": 0.0, "y": 0.0, "d": 0.36, "h": 0.20},
            {"id": "v_bga1", "net": "IO_SIG", "x": 0.80, "y": 0.0, "d": 0.36, "h": 0.20},
            {"id": "v_bga2", "net": "IO_SIG", "x": 1.60, "y": 0.0, "d": 0.36, "h": 0.20},
        ],
        "regions": [],
    }
    res = scan_craft_defects(board, None, skip_nets=set())
    assert res["summary"].get("ASYMMETRIC_DUAL_VIA", 0) == 0


def test_a4_single_layer_power_island_exempts_shared_tap_but_flags_unlinked_and_split() -> None:
    # 1) Valid dual-via cluster on a power net tied by ONE shared L4 solid power island -> exempt
    board_island_ok = {
        "layers": ["TOP", "L2", "L3", "L4", "BOT"],
        "outline": [[-5, -5], [10, -5], [10, 5], [-5, 5]],
        "tracks": [
            {"id": "t_top1", "net": "VBAT", "layer": "TOP", "w": 0.35, "pts": [[-2.0, 0.0], [0.0, 0.0], [0.65, 0.0]]},
            {"id": "t_bot", "net": "VBAT", "layer": "BOT", "w": 0.35, "pts": [[0.65, 0.0], [3.0, 0.0]]},
        ],
        "vias": [
            {"id": "v1", "net": "VBAT", "x": 0.0, "y": 0.0, "d": 0.36, "h": 0.20},
            {"id": "v2", "net": "VBAT", "x": 0.65, "y": 0.0, "d": 0.36, "h": 0.20},
        ],
        "regions": [
            {"id": "r_l4", "net": "VBAT", "layer": "L4", "pts": [[-0.5, -0.5], [1.15, -0.5], [1.15, 0.5], [-0.5, 0.5]]}
        ],
    }
    assert scan_craft_defects(board_island_ok, None)["summary"].get("ASYMMETRIC_DUAL_VIA", 0) == 0

    # 2) Same geometry in TWO DISCONNECTED L4 islands -> MUST still flag HIGH!
    board_split_islands = deepcopy(board_island_ok)
    board_split_islands["regions"] = [
        {"id": "r_l4a", "net": "VBAT", "layer": "L4", "pts": [[-0.4, -0.4], [0.25, -0.4], [0.25, 0.4], [-0.4, 0.4]]},
        {"id": "r_l4b", "net": "VBAT", "layer": "L4", "pts": [[0.4, -0.4], [1.05, -0.4], [1.05, 0.4], [0.4, 0.4]]},
    ]
    res_split = scan_craft_defects(board_split_islands, None)
    assert res_split["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1
    assert any(f["severity"] == "HIGH" for f in res_split["findings"] if f["kind"] == "ASYMMETRIC_DUAL_VIA")

    # 3) Non-power signal net with only 1 shared region -> MUST still flag HIGH!
    board_sig = deepcopy(board_island_ok)
    for t in board_sig["tracks"]:
        t["net"] = "SIG_CTRL"
    for v in board_sig["vias"]:
        v["net"] = "SIG_CTRL"
    board_sig["regions"][0]["net"] = "SIG_CTRL"
    res_sig = scan_craft_defects(board_sig, None)
    assert res_sig["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1

    # 4) Co-located power dual vias with NO shared region -> MUST still flag HIGH!
    board_noreg = deepcopy(board_island_ok)
    board_noreg["regions"] = []
    res_noreg = scan_craft_defects(board_noreg, None)
    assert res_noreg["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1


# ---------------------------------------------------------------------------
# NONBUG-1: PROHIBIT ["COPPER"] enforces pour exclusion only (not track/via)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("prohibit_types,expect_err", [
    (["COPPER"], False),
    (["FILL", "COPPER", "PLANE"], False),
    (["TRACK", "COPPER"], True),
])
def test_nonbug1_prohibit_copper_means_pour_only(prohibit_types: list[str], expect_err: bool) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "keepouts": [
            {
                "id": "ko_test",
                "layer": "MULTI",
                "prohibit_types": prohibit_types,
                "pts": [[-2, -2], [2, -2], [2, 2], [-2, 2]],
            }
        ],
        "tracks": [
            {"id": "t_in", "net": "SIG_A", "layer": "L3", "w": 0.20, "pts": [[-5, 0], [5, 0]]}
        ],
        "vias": [
            {"id": "v_in", "net": "SIG_A", "x": 0.0, "y": 0.0, "d": 0.36, "h": 0.20}
        ],
        "regions": [],
    }
    rep = check_fab_dfm(board)
    ko_hits = [v for v in rep["violations"] if v["type"] in ("COPPER_IN_KEEPOUT", "VIA_IN_KEEPOUT")]
    assert bool(ko_hits) is expect_err


# ---------------------------------------------------------------------------
# A6: dict-via "drill" key respected across checks, craft, and sync helpers
# ---------------------------------------------------------------------------


def test_a6_dict_via_drill_key_measured_accurately() -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "vias": [
            {"id": "v_drill", "net": "SIG_D", "x": 0.0, "y": 0.0, "d": 0.36, "drill": 0.20}
        ],
        "tracks": [],
        "regions": [],
    }
    rep = check_fab_dfm(board, min_via_drill=0.15, min_annular_ring=0.075)
    assert rep["min_via_drill_measured_mm"] == pytest.approx(0.20, abs=1e-6)
    assert rep["min_annular_ring_measured_mm"] == pytest.approx(0.080, abs=1e-6)
    # Tighter annular-ring limit (0.090 mm) MUST fail on true 0.080 mm ring (not falsely pass as 0.105 mm).
    rep_strict = check_fab_dfm(board, min_via_drill=0.15, min_annular_ring=0.090)
    assert rep_strict["counts"].get("MIN_ANNULAR_RING") == 1
