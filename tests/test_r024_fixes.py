"""Unit tests for Stage 4A R024 fixes:
- A-R024-1: board-level net-less SOLID FILL non-circle milled slot decoding on LAYER_MULTI (12)
            into board["cutouts"] (R, rotated/rounded R, POLY, POLY+ARC), dedupe, and
            keeping footprint-level non-circle FILL out of board["cutouts"].
- A-R024-2: detour-audit CLI --skip-nets defaults to None (auto-skip all ground-plane nets
            via is_gnd_plane_net), honors explicit overrides (including empty --skip-nets),
            and reports gnd_vias_excluded accurately via is_gnd_plane_net.
- A-R024-3: hv-check UNCONFIGURED_LV_NETS_FALLBACK warning, compact pair deduplication with
            raw_violation_count + --verbose, and floating_groups / same_domain_pairs support.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from shapely.geometry import Polygon

from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.hv_creepage import check_hv_isolation
from pcbtwin.cli import main as cli_main
from pcbtwin.core.easyeda import (
    LAYER_BOT,
    LAYER_MULTI,
    LAYER_OUTLINE,
    LAYER_TOP,
    build_from_records,
)

MM_TO_MIL = 1.0 / 0.0254


def _smd_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.8,
    h: float = 0.8,
    layer: str = "TOP",
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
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


def _mm_rect_r(x_mm: float, y_top_mm: float, w_mm: float, h_mm: float, rot: float = 0.0, cr_mm: float = 0.0) -> list:
    return [
        "R",
        x_mm * MM_TO_MIL,
        y_top_mm * MM_TO_MIL,
        w_mm * MM_TO_MIL,
        h_mm * MM_TO_MIL,
        rot,
        cr_mm * MM_TO_MIL,
    ]


# ---------------------------------------------------------------------------
# A-R024-1: Board-level LAYER_MULTI SOLID FILL milled slot decoding
# ---------------------------------------------------------------------------


def test_a_r024_1_layer_multi_fill_slots_and_dedupe() -> None:
    # 60 x 40 mm board centered at (0, 0)
    outline_path = [
        -30.0 * MM_TO_MIL, -20.0 * MM_TO_MIL,
        "L",
        30.0 * MM_TO_MIL, -20.0 * MM_TO_MIL,
        30.0 * MM_TO_MIL, 20.0 * MM_TO_MIL,
        -30.0 * MM_TO_MIL, 20.0 * MM_TO_MIL,
        -30.0 * MM_TO_MIL, -20.0 * MM_TO_MIL,
    ]
    # Duplicate Layer-11 cutout matching one Layer-12 R slot -> must be deduped
    dup_l11_cutout = [
        -1.0 * MM_TO_MIL, 5.0 * MM_TO_MIL,
        "L",
        1.0 * MM_TO_MIL, 5.0 * MM_TO_MIL,
        1.0 * MM_TO_MIL, -15.0 * MM_TO_MIL,
        -1.0 * MM_TO_MIL, -15.0 * MM_TO_MIL,
        -1.0 * MM_TO_MIL, 5.0 * MM_TO_MIL,
    ]
    # Rounded capsule slot via POLY + ARC (1.2 mm wide x 8.0 mm tall centered at x=10, y=0)
    hw = 0.6 * MM_TO_MIL
    cx_arc = 10.0 * MM_TO_MIL
    y_bot = -3.4 * MM_TO_MIL
    y_top = 3.4 * MM_TO_MIL
    poly_arc_slot = [
        cx_arc - hw, y_bot,
        "ARC", 180.0, cx_arc + hw, y_bot,
        "L", cx_arc + hw, y_top,
        "ARC", 180.0, cx_arc - hw, y_top,
        "L", cx_arc - hw, y_bot,
    ]
    # L-shaped POLY isolation slot at x in [-18, -10], y in [4, 14]
    l_poly_slot = [
        -18.0 * MM_TO_MIL, 4.0 * MM_TO_MIL,
        "L",
        -10.0 * MM_TO_MIL, 4.0 * MM_TO_MIL,
        -10.0 * MM_TO_MIL, 5.2 * MM_TO_MIL,
        -16.8 * MM_TO_MIL, 5.2 * MM_TO_MIL,
        -16.8 * MM_TO_MIL, 14.0 * MM_TO_MIL,
        -18.0 * MM_TO_MIL, 14.0 * MM_TO_MIL,
    ]
    pcb_records = [
        ({"type": "LAYER", "id": '["LAYER", 1]'}, {"layerId": LAYER_TOP, "use": True, "layerName": "Top"}),
        ({"type": "LAYER", "id": '["LAYER", 2]'}, {"layerId": LAYER_BOT, "use": True, "layerName": "Bottom"}),
        (
            {"type": "POLY", "id": "out_1"},
            {"layerId": LAYER_OUTLINE, "polyType": "BOARD_OUTLINE", "path": outline_path},
        ),
        (
            {"type": "POLY", "id": "cut_l11"},
            {"layerId": LAYER_OUTLINE, "polyType": "CUTOUT", "path": dup_l11_cutout},
        ),
        # 1. NPTH circle -> MUST go to npth_holes, NOT cutouts
        (
            {"type": "FILL", "id": "npth_1"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", -25.0 * MM_TO_MIL, -15.0 * MM_TO_MIL, 1.5 * MM_TO_MIL]]},
        ),
        # 2. Malformed CIRCLE -> MUST be ignored safely
        (
            {"type": "FILL", "id": "npth_bad"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", 0.0, 0.0]]},
        ),
        # 3. Duplicate of Layer-11 cutout -> MUST be deduped (1 cutout, not 2)
        (
            {"type": "FILL", "id": "slot_dup"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [_mm_rect_r(-1.0, 5.0, 2.0, 20.0)]},
        ),
        # 4. Duplicate of outer board outline -> MUST be ignored
        (
            {"type": "FILL", "id": "slot_outline"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [_mm_rect_r(-30.0, 20.0, 60.0, 40.0)]},
        ),
        # 5. Rotated rounded-corner R slot
        (
            {"type": "FILL", "id": "slot_r_cr"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [_mm_rect_r(20.0, 0.0, 6.0, 1.5, rot=90.0, cr_mm=0.3)]},
        ),
        # 6. L-shaped POLY slot
        (
            {"type": "FILL", "id": "slot_poly"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [l_poly_slot]},
        ),
        # 7. Rounded POLY+ARC slot
        (
            {"type": "FILL", "id": "slot_arc"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [poly_arc_slot]},
        ),
        # 8. Net-attached FILL -> MUST be ignored for cutouts
        (
            {"type": "FILL", "id": "fill_net"},
            {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "GND", "path": [_mm_rect_r(-24.0, 0.0, 2.0, 2.0)]},
        ),
        # 9. Non-SOLID FILL -> MUST be ignored for cutouts
        (
            {"type": "FILL", "id": "fill_hatch"},
            {"layerId": LAYER_MULTI, "fillStyle": "NONE", "netName": "", "path": [_mm_rect_r(-24.0, -5.0, 2.0, 2.0)]},
        ),
        # Component with footprint-level non-circle FILL (sunken cutout graphic) and CIRCLE NPTH
        (
            {"type": "COMPONENT", "id": "c_usb"},
            {"layerId": LAYER_TOP, "x": 0.0, "y": -17.0 * MM_TO_MIL, "angle": 0.0},
        ),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c_usb", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "c_usb", "key": "Footprint", "value": "fp_usb"}),
        # Copper track placed near slot_arc to verify cutout-check catches it
        (
            {"type": "LINE", "id": "t_bad"},
            {"layerId": LAYER_TOP, "netName": "SIG1", "startX": 8.0 * MM_TO_MIL, "startY": 0.0, "endX": 12.0 * MM_TO_MIL, "endY": 0.0, "width": 0.2 * MM_TO_MIL},
        ),
        # HV & LV pads separated by the decoded 2.0 mm Layer-11/12 central slot (air=5.0, cpg>15.0)
        (
            {"type": "COMPONENT", "id": "c_hv"},
            {"layerId": LAYER_TOP, "x": -3.0 * MM_TO_MIL, "y": -5.0 * MM_TO_MIL, "angle": 0.0},
        ),
        ({"type": "ATTR", "id": "a3"}, {"parentId": "c_hv", "key": "Designator", "value": "J_HV"}),
        ({"type": "ATTR", "id": "a4"}, {"parentId": "c_hv", "key": "Footprint", "value": "fp_pad"}),
        ({"type": "PAD_NET", "id": '["PAD_NET", "c_hv", "1"]'}, {"padNet": "HV_BUS"}),
        (
            {"type": "COMPONENT", "id": "c_lv"},
            {"layerId": LAYER_TOP, "x": 3.0 * MM_TO_MIL, "y": -5.0 * MM_TO_MIL, "angle": 0.0},
        ),
        ({"type": "ATTR", "id": "a5"}, {"parentId": "c_lv", "key": "Designator", "value": "J_LV"}),
        ({"type": "ATTR", "id": "a6"}, {"parentId": "c_lv", "key": "Footprint", "value": "fp_pad"}),
        ({"type": "PAD_NET", "id": '["PAD_NET", "c_lv", "1"]'}, {"padNet": "LV_SIG"}),
    ]
    footprints = {
        "fp_usb": {
            "title": "USB-C-SUNKEN",
            "records": [
                # Non-circle footprint FILL MUST stay excluded from board["cutouts"]
                (
                    {"type": "FILL", "id": "fp_pocket"},
                    {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [_mm_rect_r(-4.0, 2.0, 8.0, 4.0)]},
                ),
                # Circle NPTH locating peg MUST still decode to npth_holes
                (
                    {"type": "FILL", "id": "fp_peg"},
                    {"layerId": LAYER_MULTI, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", 3.0 * MM_TO_MIL, 0.0, 0.5 * MM_TO_MIL]]},
                ),
            ],
        },
        "fp_pad": {
            "title": "PAD1",
            "records": [
                (
                    {"type": "PAD", "id": "p1"},
                    {
                        "num": "1",
                        "layerId": LAYER_TOP,
                        "centerX": 0.0,
                        "centerY": 0.0,
                        "defaultPad": {"padType": "RECT", "width": 1.0 * MM_TO_MIL, "height": 1.0 * MM_TO_MIL},
                    },
                ),
            ],
        },
    }

    board = build_from_records(pcb_records, footprints, source="synthetic_r024")
    # Expect exactly 4 unique cutouts: central slot (deduped), rotated rounded R, L-poly, poly+arc
    assert len(board["cutouts"]) == 4, f"Expected 4 cutouts, got {len(board['cutouts'])}"
    assert board["stats"]["cutouts"] == 4
    assert len(board["npth_holes"]) == 2
    assert {h["source"] for h in board["npth_holes"]} == {"board_fill_multi", "footprint_fill_multi"}

    # Rounded capsule area should match rect + circle: 1.2 * 6.8 + pi * 0.6^2 = 9.291 mm^2
    areas = sorted(Polygon(c).buffer(0).area for c in board["cutouts"])
    expected_arc_area = 1.2 * 6.8 + math.pi * (0.6 ** 2)
    assert any(math.isclose(a, expected_arc_area, rel_tol=0.03) for a in areas), f"Areas: {areas}"

    # Verify cutout-check automatically catches t_bad severing the decoded POLY+ARC slot
    cut_rep = check_cutouts(board, None)
    assert cut_rep["ok"] is False
    assert any(f["kind"] == "CUTOUT_SEVERED" and f.get("net") == "SIG1" for f in cut_rep["findings"])

    # Verify hv-check automatically credits the decoded slot without manual slots=
    hv_rep = check_hv_isolation(board, None, hv_nets={"HV_BUS": 800.0}, lv_nets={"LV_SIG"}, grade="basic")
    assert hv_rep["effective_slots"] >= 1
    assert hv_rep["min_creepage_mm"] is not None and hv_rep["min_creepage_mm"] >= 8.0
    assert hv_rep["ok"] is True


# ---------------------------------------------------------------------------
# A-R024-2: detour-audit CLI multi-ground auto-skip & override parity
# ---------------------------------------------------------------------------


def test_a_r024_2_detour_audit_cli_multignd_exclusion(tmp_path: Path, capsys) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]],
        "cutouts": [],
        "comps": {
            "U1": {
                "pkg": "IC",
                "x": -10.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "GND", -10.0, -6.0),
                    _smd_pad("2", "SGND", -10.0, -3.0),
                    _smd_pad("3", "AGND", -10.0, 0.0),
                    _smd_pad("4", "PGND", -10.0, 3.0),
                    _smd_pad("5", "GND_EARTH", -10.0, 6.0),
                    _smd_pad("6", "SIG_DET", -10.0, 12.0),
                ],
            },
            "U2": {
                "pkg": "IC",
                "x": 10.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "GND", 10.0, -6.0),
                    _smd_pad("2", "SGND", 10.0, -3.0),
                    _smd_pad("3", "AGND", 10.0, 0.0),
                    _smd_pad("4", "PGND", 10.0, 3.0),
                    _smd_pad("5", "GND_EARTH", 10.0, 6.0),
                    _smd_pad("6", "SIG_DET", 10.0, 12.0),
                ],
            },
        },
        "tracks": [
            # Meandering ground tracks + a detoured signal track
            {"id": "tg", "layer": "TOP", "net": "GND", "w": 0.3, "pts": [[-10.0, -6.0], [-10.0, -20.0], [10.0, -20.0], [10.0, -6.0]]},
            {"id": "ts", "layer": "TOP", "net": "SGND", "w": 0.3, "pts": [[-10.0, -3.0], [-10.0, -22.0], [10.0, -22.0], [10.0, -3.0]]},
            {"id": "ta", "layer": "TOP", "net": "AGND", "w": 0.3, "pts": [[-10.0, 0.0], [-10.0, -24.0], [10.0, -24.0], [10.0, 0.0]]},
            {"id": "tp", "layer": "TOP", "net": "PGND", "w": 0.3, "pts": [[-10.0, 3.0], [-10.0, -26.0], [10.0, -26.0], [10.0, 3.0]]},
            {"id": "te", "layer": "TOP", "net": "GND_EARTH", "w": 0.3, "pts": [[-10.0, 6.0], [-10.0, -28.0], [10.0, -28.0], [10.0, 6.0]]},
            {"id": "tsig", "layer": "TOP", "net": "SIG_DET", "w": 0.2, "pts": [[-10.0, 12.0], [-10.0, 26.0], [10.0, 26.0], [10.0, 12.0]]},
        ],
        "arcs": [],
        "vias": [
            {"id": "vs1", "net": "SGND", "x": 0.0, "y": -22.0, "d": 0.4, "h": 0.2},
            {"id": "va1", "net": "AGND", "x": 0.0, "y": -24.0, "d": 0.4, "h": 0.2},
            {"id": "vp1", "net": "PGND", "x": 0.0, "y": -26.0, "d": 0.4, "h": 0.2},
            {"id": "ve1", "net": "GND_EARTH", "x": 0.0, "y": -28.0, "d": 0.4, "h": 0.2},
            {"id": "vsig", "net": "SIG_DET", "x": 0.0, "y": 26.0, "d": 0.4, "h": 0.2},
        ],
        "regions": [],
    }
    bp = tmp_path / "board.json"
    bp.write_text(json.dumps(board), encoding="utf-8")

    # 1. Default CLI (no --skip-nets): skips ALL ground-plane nets
    rc_def = cli_main(["detour-audit", str(bp)])
    out_def = json.loads(capsys.readouterr().out)
    assert rc_def == 2
    assert out_def["gnd_vias_excluded"] is True
    assert out_def["total_vias"] == 1
    assert out_def["non_gnd_vias"] == 1
    assert out_def["flagged_nets"] == ["SIG_DET"]

    # 2. Explicit --skip-nets GND: honors override (leaks SGND/AGND/PGND/GND_EARTH)
    rc_gnd = cli_main(["detour-audit", str(bp), "--skip-nets", "GND"])
    out_gnd = json.loads(capsys.readouterr().out)
    assert rc_gnd == 2
    assert out_gnd["gnd_vias_excluded"] is True
    assert out_gnd["total_vias"] == 5
    assert {"SGND", "AGND", "PGND", "GND_EARTH", "SIG_DET"}.issubset(set(out_gnd["flagged_nets"]))

    # 3. Explicit --skip-nets PGND: recognizes PGND as ground plane via is_gnd_plane_net
    rc_pgnd = cli_main(["detour-audit", str(bp), "--skip-nets", "PGND"])
    out_pgnd = json.loads(capsys.readouterr().out)
    assert rc_pgnd == 2
    assert out_pgnd["gnd_vias_excluded"] is True
    assert "PGND" not in out_pgnd["flagged_nets"]
    assert "SGND" in out_pgnd["flagged_nets"]
    assert out_pgnd["total_vias"] == 4

    # 4. Explicit empty --skip-nets: audits ALL nets including GND
    rc_all = cli_main(["detour-audit", str(bp), "--skip-nets"])
    out_all = json.loads(capsys.readouterr().out)
    assert rc_all == 2
    assert out_all["gnd_vias_excluded"] is False
    assert "GND" in out_all["flagged_nets"]


# ---------------------------------------------------------------------------
# A-R024-3: hv-check fallback warning, compact pair dedupe & floating_groups
# ---------------------------------------------------------------------------


def test_a_r024_3_multignd_warning_dedupe_and_verbose(tmp_path: Path, capsys) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-25.0, -25.0], [25.0, -25.0], [25.0, 25.0], [-25.0, 25.0]],
        "cutouts": [],
        "comps": {
            "U1": {
                "pkg": "IC",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "HV_BUS", -10.0, 0.0, 1.0, 1.0),
                    _smd_pad("2", "HV_BUS", -10.0, 4.0, 1.0, 1.0),
                    _smd_pad("3", "HV_BUS", -10.0, 8.0, 1.0, 1.0),
                    _smd_pad("4", "SGND", -7.0, 0.0, 1.0, 1.0),
                    _smd_pad("5", "SGND", -7.5, 4.0, 1.0, 1.0),
                    _smd_pad("6", "SGND", -6.5, 8.0, 1.0, 1.0),
                    _smd_pad("7", "GND", -8.0, -6.0, 1.0, 1.0),
                ],
            }
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    res_def = check_hv_isolation(board, None, hv_nets={"HV_BUS": 400.0}, grade="reinforced")
    res_verb = check_hv_isolation(board, None, hv_nets={"HV_BUS": 400.0}, grade="reinforced", verbose=True)

    # Unconfigured multi-ground run MUST emit structured warning
    warn_codes = {f["code"] for f in res_def["architecture_findings"]}
    assert "UNCONFIGURED_LV_NETS_FALLBACK" in warn_codes
    # Compact pair-deduped default preserves exact worst metrics & raw count
    assert res_def["violations_deduped"] is True
    assert res_def["raw_violation_count"] == len(res_verb["violations"])
    assert len(res_def["violations"]) < res_def["raw_violation_count"]
    assert res_def["grouped_violation_count"] == len(res_def["violations"])
    assert res_def["ok"] is False and res_verb["ok"] is False
    assert res_def["min_clearance_mm"] == res_verb["min_clearance_mm"]
    assert res_def["min_creepage_mm"] == res_verb["min_creepage_mm"]
    assert res_verb["violations_deduped"] is False

    # Worst SGND pair (pin 2 <-> pin 5: 1.5 mm gap) must be the retained representative
    hv_sgnd_clr = [
        v for v in res_def["violations"]
        if {v["net_a"], v["net_b"]} == {"HV_BUS", "SGND"} and v["kind"] == "AIR_CLEARANCE"
    ]
    assert len(hv_sgnd_clr) == 1
    assert math.isclose(hv_sgnd_clr[0]["measured_mm"], 1.5, abs_tol=0.01)
    assert hv_sgnd_clr[0]["pair_violation_count"] == 6

    # CLI flags (--dedupe-pairs / --verbose)
    bp = tmp_path / "hv_board.json"
    cp = tmp_path / "hv_cfg.json"
    op_def = tmp_path / "out_def.json"
    op_verb = tmp_path / "out_verb.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    cp.write_text(json.dumps({"HV_BUS": 400.0}), encoding="utf-8")

    cli_main(["hv-check", str(bp), "--hv-config", str(cp), "--grade", "reinforced", "-o", str(op_def)])
    cli_def = json.loads(capsys.readouterr().out)
    assert cli_def["violations_deduped"] is True
    assert cli_def["raw_violation_count"] == len(res_verb["violations"])
    assert cli_def["violations"] == len(res_def["violations"])

    cli_main(["hv-check", str(bp), "--hv-config", str(cp), "--grade", "reinforced", "--verbose", "-o", str(op_verb)])
    cli_verb = json.loads(capsys.readouterr().out)
    assert cli_verb["violations_deduped"] is False
    assert cli_verb["violations"] == len(res_verb["violations"])


def test_a_r024_3_floating_groups_suppress_local_driver_only(tmp_path: Path, capsys) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-25.0, -25.0], [25.0, -25.0], [25.0, 25.0], [-25.0, 25.0]],
        "cutouts": [],
        "comps": {
            "U_DRV": {
                "pkg": "IC",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "SW_NODE", 0.0, 0.0, 0.6, 0.6),
                    _smd_pad("2", "DRV_HO", 1.0, 0.0, 0.6, 0.6),     # 0.4 mm gap -> same floating domain
                    _smd_pad("3", "BOOT_CAP", 1.0, 1.0, 0.6, 0.6),   # same floating domain
                    _smd_pad("4", "CLAMP_NODE", -1.2, 0.0, 0.6, 0.6),  # 0.6 mm gap -> REAL fault!
                    _smd_pad("5", "HV_BUS", 0.0, -1.5, 0.6, 0.6),    # 0.9 mm gap -> REAL fault!
                    _smd_pad("6", "SGND", 4.0, 0.0, 0.6, 0.6),       # 2.7 mm gap -> REAL fault!
                ],
            }
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    hv_nets = {
        "SW_NODE": 700.0,
        "DRV_HO": 15.0,
        "BOOT_CAP": 15.0,
        "CLAMP_NODE": 400.0,
        "HV_BUS": 400.0,
    }
    lv_nets = {"SGND"}

    res_no_fg = check_hv_isolation(board, None, hv_nets=hv_nets, lv_nets=lv_nets, grade="reinforced")
    pairs_no_fg = {tuple(sorted((v["net_a"], v["net_b"]))) for v in res_no_fg["violations"]}
    assert ("DRV_HO", "SW_NODE") in pairs_no_fg
    assert ("BOOT_CAP", "SW_NODE") in pairs_no_fg

    res_fg = check_hv_isolation(
        board,
        None,
        hv_nets=hv_nets,
        lv_nets=lv_nets,
        grade="reinforced",
        floating_groups=[["SW_NODE", "DRV_HO", "BOOT_CAP"]],
    )
    pairs_fg = {tuple(sorted((v["net_a"], v["net_b"]))) for v in res_fg["violations"]}
    assert ("DRV_HO", "SW_NODE") not in pairs_fg
    assert ("BOOT_CAP", "SW_NODE") not in pairs_fg
    assert ("BOOT_CAP", "DRV_HO") not in pairs_fg
    # True inter-domain faults MUST remain flagged
    assert ("CLAMP_NODE", "SW_NODE") in pairs_fg
    assert ("HV_BUS", "SW_NODE") in pairs_fg
    assert ("HV_BUS", "SGND") in pairs_fg
    assert res_fg["floating_groups_applied"] == 1
    assert res_fg["suppressed_floating_pair_count"] > 0

    # Also verify CLI same_domain_pairs alias + floating gate rail omitted from hv_nets
    bp = tmp_path / "fg_board.json"
    cp = tmp_path / "fg_cfg.json"
    op = tmp_path / "fg_out.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    cp.write_text(
        json.dumps(
            {
                "hv_nets": {"SW_NODE": 700.0, "CLAMP_NODE": 400.0, "HV_BUS": 400.0},
                "lv_nets": ["SGND", "DRV_HO", "BOOT_CAP"],
                "same_domain_pairs": [["SW_NODE", "DRV_HO"], ["SW_NODE", "BOOT_CAP"]],
            }
        ),
        encoding="utf-8",
    )
    cli_main(["hv-check", str(bp), "--hv-config", str(cp), "--grade", "reinforced", "-o", str(op)])
    capsys.readouterr()
    data = json.loads(op.read_text(encoding="utf-8"))
    pairs_cli = {tuple(sorted((v["net_a"], v["net_b"]))) for v in data["violations"]}
    assert ("DRV_HO", "SW_NODE") not in pairs_cli
    assert ("BOOT_CAP", "SW_NODE") not in pairs_cli
    assert ("CLAMP_NODE", "SW_NODE") in pairs_cli
    assert ("HV_BUS", "SW_NODE") in pairs_cli
    assert ("HV_BUS", "SGND") in pairs_cli
