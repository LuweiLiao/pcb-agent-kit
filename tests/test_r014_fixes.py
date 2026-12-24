"""Generic regression tests for R014 pcbtwin fixes (A-R014-1..5)."""
from __future__ import annotations

import math

from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.diff_pair import check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.checks.stackup import audit_stackup
from pcbtwin.core.easyeda import build_from_records


def _rect_outline_records(w_mil: float = 1000.0, h_mil: float = 800.0) -> list[tuple[dict, dict]]:
    return [
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerId": 1, "layerName": "Top", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",15]'}, {"layerId": 15, "layerName": "Inner1", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",16]'}, {"layerId": 16, "layerName": "Inner2", "use": True}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerId": 2, "layerName": "Bottom", "use": True}),
        (
            {"type": "POLY", "id": "ol1"},
            {
                "layerId": 11,
                "path": [0, 0, "L", w_mil, 0, "L", w_mil, h_mil, "L", 0, h_mil, "L", 0, 0],
            },
        ),
    ]


def test_board_level_multi_npth_extraction_and_cutout_check():
    # Two board-level circular net-less SOLID FILL holes on layer 12 (one duplicated in footprint),
    # plus one non-circle shape and one netted FILL that must be ignored.
    pcb_records = _rect_outline_records(1200.0, 1000.0) + [
        (
            {"type": "COMPONENT", "id": "c1"},
            {"x": 200.0, "y": 200.0, "angle": 0, "layerId": 1},
        ),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c1", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "af1"}, {"parentId": "c1", "key": "Footprint", "value": "fp_hole"}),
        (
            {"type": "FILL", "id": "h_dup"},
            {"layerId": 12, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", 200.0, 200.0, 40.0]]},
        ),
        (
            {"type": "FILL", "id": "h_board"},
            {"layerId": 12, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", 1000.0, 800.0, 59.055]]},
        ),
        (
            {"type": "FILL", "id": "h_netted"},
            {"layerId": 12, "fillStyle": "SOLID", "netName": "GND", "path": [["CIRCLE", 600.0, 500.0, 50.0]]},
        ),
        (
            {"type": "FILL", "id": "h_slot"},
            {
                "layerId": 12,
                "fillStyle": "SOLID",
                "netName": "",
                "path": [[500, 100, "L", 700, 100, "L", 700, 160, "L", 500, 160, "L", 500, 100]],
            },
        ),
    ]
    footprints = {
        "fp_hole": {
            "title": "FP_WITH_NPTH",
            "records": [
                ({"type": "CANVAS", "id": "cv"}, {"originX": 0.0, "originY": 0.0}),
                (
                    {"type": "FILL", "id": "fh1"},
                    {"layerId": 12, "fillStyle": "SOLID", "netName": "", "path": [["CIRCLE", 0.0, 0.0, 40.0]]},
                ),
            ],
        }
    }
    board = build_from_records(pcb_records, footprints, source="synth_npth")
    holes = board.get("npth_holes") or []
    assert len(holes) == 2
    assert board["stats"]["npth_holes"] == 2
    sources = sorted(h["source"] for h in holes)
    assert sources == ["board_fill_multi", "footprint_fill_multi"]
    bh = next(h for h in holes if h["source"] == "board_fill_multi")
    assert math.isclose(bh["dia"], 3.0, abs_tol=0.01)
    assert bh["ref"] == "h_board"

    # Inject a copper track infringing the board-level NPTH hole; cutout-check must catch it.
    board["tracks"].append(["TOP", "SIG", bh["x"] - 2.0, bh["y"], bh["x"] + 2.0, bh["y"], 0.2])
    rep = check_cutouts(board, None, min_npth_clearance_mm=0.35, check_outline=False)
    assert not rep["ok"]
    assert any(f["kind"] in ("NPTH_SEVERED", "NPTH_CLEARANCE") for f in rep["findings"])


def test_diff_split_layer_detection_and_x_swap_exemption():
    def _base_board(tracks: list) -> dict:
        return {
            "layers": ["TOP", "L2", "L3", "BOT"],
            "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
            "comps": {
                "U1": {
                    "pkg": "IC",
                    "pads": [
                        {"pin": "1", "net": "SIG_P", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": 0.2, "w": 0.3, "h": 0.3},
                        {"pin": "2", "net": "SIG_N", "layers": ["TOP"], "th": False, "ax": -4.0, "ay": -0.2, "w": 0.3, "h": 0.3},
                    ],
                },
                "U2": {
                    "pkg": "IC",
                    "pads": [
                        {"pin": "1", "net": "SIG_P", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": 0.2, "w": 0.3, "h": 0.3},
                        {"pin": "2", "net": "SIG_N", "layers": ["TOP"], "th": False, "ax": 4.0, "ay": -0.2, "w": 0.3, "h": 0.3},
                    ],
                },
            },
            "nets": {"SIG_P": [], "SIG_N": []},
            "tracks": tracks,
            "arcs": [],
            "vias": [],
            "regions": [],
        }

    # 1. Decoupled split-layer bridge (BOT vs L3, laterally offset 0.5 mm, non-crossing)
    b_split = _base_board([
        ["TOP", "SIG_P", -4.0, 0.2, -1.0, 0.2, 0.15],
        ["TOP", "SIG_N", -4.0, -0.2, -1.0, -0.2, 0.15],
        ["BOT", "SIG_P", -1.0, 0.2, 0.0, 0.2, 0.15],
        ["L3", "SIG_N", -1.0, -0.3, 0.8, -0.3, 0.15],
        ["TOP", "SIG_P", 0.0, 0.2, 4.0, 0.2, 0.15],
        ["TOP", "SIG_N", 0.8, -0.3, 4.0, -0.2, 0.15],
    ])
    res_split = check_diff_pairs(b_split, None, pairs=[("SIG_P", "SIG_N")])
    split_findings = [f for f in res_split["findings"] if f["kind"] == "DIFF_SPLIT_LAYER"]
    assert len(split_findings) == 2
    assert all(f["severity"] == "HIGH" for f in split_findings)
    assert {f["layer"] for f in split_findings} == {"BOT", "L3"}

    # 2. Compact transverse X-swap crossover (<= 2.0 mm, single-point intersection) is exempt
    b_xswap = _base_board([
        ["TOP", "SIG_P", -4.0, 0.2, -0.6, 0.2, 0.15],
        ["TOP", "SIG_N", -4.0, -0.2, -0.6, -0.2, 0.15],
        ["BOT", "SIG_P", -0.6, 0.2, 0.6, -0.2, 0.15],
        ["L3", "SIG_N", -0.6, -0.2, 0.6, 0.2, 0.15],
        ["TOP", "SIG_P", 0.6, -0.2, 4.0, 0.2, 0.15],
        ["TOP", "SIG_N", 0.6, 0.2, 4.0, -0.2, 0.15],
    ])
    res_xswap = check_diff_pairs(b_xswap, None, pairs=[("SIG_P", "SIG_N")])
    assert not any(f["kind"] == "DIFF_SPLIT_LAYER" for f in res_xswap["findings"])

    # 3. Long crossing split-layer run (> 2.0 mm) MUST still trigger DIFF_SPLIT_LAYER
    b_long_cross = _base_board([
        ["TOP", "SIG_P", -4.0, 0.2, -1.5, 0.2, 0.15],
        ["TOP", "SIG_N", -4.0, -0.2, -1.5, -0.2, 0.15],
        ["BOT", "SIG_P", -1.5, 0.2, 1.5, -0.2, 0.15],
        ["L3", "SIG_N", -1.5, -0.2, 1.5, 0.2, 0.15],
        ["TOP", "SIG_P", 1.5, -0.2, 4.0, 0.2, 0.15],
        ["TOP", "SIG_N", 1.5, 0.2, 4.0, -0.2, 0.15],
    ])
    res_long = check_diff_pairs(b_long_cross, None, pairs=[("SIG_P", "SIG_N")])
    assert any(f["kind"] == "DIFF_SPLIT_LAYER" and f["severity"] == "HIGH" for f in res_long["findings"])

    # 4. Same-layer wide detour (both legs on TOP) must NOT trigger DIFF_SPLIT_LAYER
    b_same = _base_board([
        ["TOP", "SIG_P", -4.0, 0.2, 0.0, 2.0, 0.15],
        ["TOP", "SIG_P", 0.0, 2.0, 4.0, 0.2, 0.15],
        ["TOP", "SIG_N", -4.0, -0.2, 4.0, -0.2, 0.15],
    ])
    res_same = check_diff_pairs(b_same, None, pairs=[("SIG_P", "SIG_N")])
    assert not any(f["kind"] == "DIFF_SPLIT_LAYER" for f in res_same["findings"])


def test_slotted_th_pad_capsule_metadata_and_drill_to_drill():
    pcb_records = _rect_outline_records(1000.0, 800.0) + [
        (
            {"type": "COMPONENT", "id": "c1"},
            {"x": 500.0, "y": 400.0, "angle": 0, "layerId": 1},
        ),
        ({"type": "ATTR", "id": "a1"}, {"parentId": "c1", "key": "Designator", "value": "J1"}),
        ({"type": "ATTR", "id": "af1"}, {"parentId": "c1", "key": "Footprint", "value": "fp_slot"}),
        (
            {"type": "COMPONENT", "id": "c2"},
            {"x": 300.0, "y": 400.0, "angle": 0, "layerId": 2},
        ),
        ({"type": "ATTR", "id": "a2"}, {"parentId": "c2", "key": "Designator", "value": "J2"}),
        ({"type": "ATTR", "id": "af2"}, {"parentId": "c2", "key": "Footprint", "value": "fp_slot"}),
    ]
    footprints = {
        "fp_slot": {
            "title": "FP_SLOT",
            "records": [
                ({"type": "CANVAS", "id": "cv"}, {"originX": 0.0, "originY": 0.0}),
                (
                    {"type": "PAD", "id": "p1"},
                    {
                        "num": "S1",
                        "layerId": 12,
                        "centerX": 0.0,
                        "centerY": 0.0,
                        "padAngle": 0,
                        "relativeAngle": 90,
                        "hole": {"holeType": "SLOT", "width": 60.0, "height": 24.0},
                        "defaultPad": {"padType": "OVAL", "width": 44.0, "height": 80.0},
                    },
                ),
            ],
        }
    }
    board = build_from_records(pcb_records, footprints, source="synth_slot")
    pad = board["comps"]["J1"]["pads"][0]
    assert math.isclose(pad["hole"], 60.0 * 0.0254, abs_tol=0.001)
    assert pad["hole_shape"] == "slot"
    assert math.isclose(pad["slot_length"], 1.524, abs_tol=0.001)
    assert math.isclose(pad["slot_width"], 0.6096, abs_tol=0.001)
    assert math.isclose(pad["slot_rot"], 90.0, abs_tol=0.01)

    pad_mir = board["comps"]["J2"]["pads"][0]
    assert pad_mir["hole_shape"] == "slot"
    assert math.isclose(pad_mir["slot_rot"], 90.0, abs_tol=0.01)

    # Lateral via: 0.62 mm clear of capsule flank (slot_width/2 = 0.3048, via_r = 0.15 -> center dx = 1.075).
    # Legacy circular hole=1.524 (r=0.762) would falsely report edge_gap = 0.163 < 0.20!
    b_ok = {
        "layers": ["TOP", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {"J1": {"pkg": "CONN", "side": "TOP", "x": 0.0, "y": 0.0, "pads": [{**pad, "ax": 0.0, "ay": 0.0, "net": "SHD"}]}},
        "tracks": [],
        "arcs": [],
        "vias": [[1.075, 0.0, 0.50, 0.30, "SIG", "TOP", "BOT"]],
        "regions": [],
    }
    rep_ok = check_fab_dfm(b_ok, None, min_hole_gap_mm=0.20, min_mask_web_mm=0.0, min_pad_edge_mm=0.0, min_trace_width_mm=0.0, min_via_drill=0.0, min_annular_ring=0.0)
    assert not any(v["type"] == "DRILL_TO_DRILL" for v in rep_ok["violations"])

    # End-cap via: 0.10 mm clear of vertical slot end-cap (slot_length/2 = 0.762, via_r = 0.15 -> dy = 1.012).
    b_bad = {**b_ok, "vias": [[0.0, 1.012, 0.50, 0.30, "SIG", "TOP", "BOT"]]}
    rep_bad = check_fab_dfm(b_bad, None, min_hole_gap_mm=0.20, min_mask_web_mm=0.0, min_pad_edge_mm=0.0, min_trace_width_mm=0.0, min_via_drill=0.0, min_annular_ring=0.0)
    d2d = [v for v in rep_bad["violations"] if v["type"] == "DRILL_TO_DRILL"]
    assert len(d2d) == 1
    assert d2d[0]["severity"] == "error"
    assert d2d[0]["hole_shape_b"] == "slot" or d2d[0]["hole_shape_a"] == "slot"


def test_dead_copper_island_and_power_plane_fragmented():
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "U1": {
                "pkg": "IC",
                "pads": [
                    {"pin": "1", "net": "VDD_CORE", "layers": ["TOP"], "th": False, "ax": -5.0, "ay": 0.0, "w": 0.4, "h": 0.4},
                    {"pin": "2", "net": "VDD_CORE", "layers": ["TOP"], "th": False, "ax": 5.0, "ay": 0.0, "w": 0.4, "h": 0.4},
                ],
            }
        },
        "tracks": [],
        "arcs": [],
        "vias": [
            [-5.0, 0.0, 0.4, 0.2, "VDD_CORE", "TOP", "BOT"],
            [5.0, 0.0, 0.4, 0.2, "VDD_CORE", "TOP", "BOT"],
        ],
        "regions": [
            # Two touching regions sharing the via at (-5, 0) -> single connected island (clean)
            ["L3", "VDD_CORE", [[-6.0, -1.0], [-4.0, -1.0], [-4.0, 1.0], [-6.0, 1.0]], []],
            ["L3", "VDD_CORE", [[-4.05, -1.0], [-2.5, -1.0], [-2.5, 1.0], [-4.05, 1.0]], []],
            # Separate connected island at (+5, 0) -> triggers INFO POWER_PLANE_FRAGMENTED, NOT dead
            ["L3", "VDD_CORE", [[4.0, -1.0], [6.0, -1.0], [6.0, 1.0], [4.0, 1.0]], []],
            # Floating zero-contact power island -> HIGH DEAD_COPPER_ISLAND
            ["L3", "VDD_CORE", [[-1.0, 3.0], [1.0, 3.0], [1.0, 5.0], [-1.0, 5.0]], []],
            # Floating zero-contact GND island -> MED DEAD_COPPER_ISLAND only when GND included
            ["L3", "GND", [[-1.0, -5.0], [1.0, -5.0], [1.0, -3.0], [-1.0, -3.0]], []],
        ],
    }
    rep_def = scan_craft_defects(board, None)
    dead_def = [f for f in rep_def["findings"] if f["kind"] == "DEAD_COPPER_ISLAND"]
    assert len(dead_def) == 1
    assert dead_def[0]["net"] == "VDD_CORE"
    assert dead_def[0]["severity"] == "HIGH"
    assert math.isclose(dead_def[0]["area_mm2"], 4.0, abs_tol=0.05)

    frag_def = [f for f in rep_def["findings"] if f["kind"] == "POWER_PLANE_FRAGMENTED"]
    assert len(frag_def) == 1
    assert frag_def[0]["severity"] == "INFO"
    assert frag_def[0]["island_count"] == 3

    rep_gnd = scan_craft_defects(board, None, skip_nets=set())
    dead_gnd = [f for f in rep_gnd["findings"] if f["kind"] == "DEAD_COPPER_ISLAND"]
    assert len(dead_gnd) == 2
    assert {f["net"]: f["severity"] for f in dead_gnd} == {"VDD_CORE": "HIGH", "GND": "MED"}


def test_stackup_missing_dk_warning():
    st_missing = {
        "source": "synth",
        "format": "easyeda-layer-phys",
        "copper_layer_count": 4,
        "total_thickness_mm": 1.6,
        "layers": [
            {"name": "TOP", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"name": "PP1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.2, "dk": None},
            {"name": "L2", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"name": "CORE", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 1.06, "dk": 0.0},
            {"name": "L3", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
            {"name": "PP2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.2, "dk": 4.2},
            {"name": "BOT", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0, "dk": None},
        ],
    }
    res_m = audit_stackup(st_missing)
    assert res_m["ok"] is True
    mdk = [f for f in res_m["findings"] if f["code"] == "MISSING_DK"]
    assert len(mdk) == 1
    assert mdk[0]["severity"] == "warning"
    assert mdk[0]["layers"] == ["PP1", "CORE"]
    assert mdk[0]["fallback_dk"] == 4.2

    st_ok = {
        **st_missing,
        "layers": [
            {**r, "dk": 4.2} if r["kind"] == "dielectric" else r for r in st_missing["layers"]
        ],
    }
    res_ok = audit_stackup(st_ok)
    assert not any(f["code"] == "MISSING_DK" for f in res_ok["findings"])
