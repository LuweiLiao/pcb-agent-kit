"""Synthetic unit and CLI tests for drill aspect ratio, raw invalid region polygons, and eccentric via landings."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks._geom import check_region_validity, region_is_raw_valid, region_polygon
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.8,
    h: float = 0.8,
    layer: str = "TOP",
    th: bool = False,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": ["TOP", "L2", "L3", "BOT"] if th else [layer],
        "th": th,
        "hole": 0.35 if th else 0.0,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "circle" if th else "rect",
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _board(
    *,
    comps: dict | None = None,
    tracks: list | None = None,
    arcs: list | None = None,
    vias: list | None = None,
    regions: list | None = None,
    stackup: dict | None = None,
    stackup_layers: list | None = None,
) -> dict:
    bd: dict = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": dict(comps or {}),
        "tracks": list(tracks or []),
        "arcs": list(arcs or []),
        "vias": list(vias or []),
        "regions": list(regions or []),
    }
    if stackup is not None:
        bd["stackup"] = stackup
    if stackup_layers is not None:
        bd["stackup_layers"] = stackup_layers
    return bd


def test_drill_aspect_ratio_thresholds_and_missing_stackup(tmp_path: Path) -> None:
    std_stackup = {
        "total_thickness_mm": 1.60,
        "layers": [
            {"name": "TOP", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0},
            {"name": "Core", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 1.53},
            {"name": "BOT", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0},
        ],
    }
    vias = [
        # 1.60 / 0.15 = 10.667 > 8.0 -> error
        {"id": "v_small15", "net": "SIG_A", "x": -4.0, "y": 0.0, "d": 0.32, "h": 0.15, "l1": "TOP", "l2": "BOT"},
        # 1.60 / 0.18 = 8.889 > 8.0 -> error
        {"id": "v_small18", "net": "SIG_B", "x": -2.0, "y": 0.0, "d": 0.36, "h": 0.18, "l1": "TOP", "l2": "BOT"},
        # 1.60 / 0.20 = 8.000 <= 8.0 -> clean
        {"id": "v_ok20", "net": "SIG_C", "x": 0.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 1.60 / 0.30 = 5.333 <= 8.0 -> clean
        {"id": "v_ok30", "net": "SIG_D", "x": 2.0, "y": 0.0, "d": 0.55, "h": 0.30, "l1": "TOP", "l2": "BOT"},
        # Blind via TOP-L2 with h=0.15 -> skipped (not full through-board thickness)
        {"id": "v_blind", "net": "SIG_E", "x": 4.0, "y": 0.0, "d": 0.32, "h": 0.15, "l1": "TOP", "l2": "L2"},
    ]

    # 1. Default 8:1 threshold catches v_small15 & v_small18 only
    res = check_fab_dfm(_board(vias=vias, stackup=std_stackup), None)
    ar_errs = [v for v in res["violations"] if v["type"] == "DRILL_ASPECT_RATIO"]
    assert [v["id"] for v in ar_errs] == ["via:v_small15", "via:v_small18"]
    assert all(v["severity"] == "error" for v in ar_errs)
    assert res["board_thickness_mm"] == 1.6
    assert res["max_drill_aspect_ratio"] == 8.0
    assert res["max_drill_aspect_ratio_measured"] == 10.667
    assert res["ok"] is False

    # 2. Missing stackup skips gracefully with zero DRILL_ASPECT_RATIO findings
    res_no_stk = check_fab_dfm(_board(vias=vias), None)
    assert res_no_stk["board_thickness_mm"] is None
    assert res_no_stk["max_drill_aspect_ratio_measured"] is None
    assert not any(v["type"] == "DRILL_ASPECT_RATIO" for v in res_no_stk["violations"])

    # 3. stackup_layers fallback works identically
    res_sl = check_fab_dfm(_board(vias=vias, stackup_layers=std_stackup["layers"]), None)
    assert res_sl["board_thickness_mm"] == 1.6
    assert [v["id"] for v in res_sl["violations"] if v["type"] == "DRILL_ASPECT_RATIO"] == [
        "via:v_small15",
        "via:v_small18",
    ]

    # 4. Zero / non-positive thickness skips gracefully
    res_zero = check_fab_dfm(_board(vias=vias, stackup={"total_thickness_mm": 0.0}), None)
    assert res_zero["board_thickness_mm"] is None
    assert not any(v["type"] == "DRILL_ASPECT_RATIO" for v in res_zero["violations"])

    # 5. Custom threshold & disable via CLI
    bp = tmp_path / "ar_board.json"
    op_hi = tmp_path / "ar_hi.json"
    op_off = tmp_path / "ar_off.json"
    bp.write_text(json.dumps(_board(vias=vias, stackup=std_stackup)), encoding="utf-8")
    assert cli_main(["fab-check", str(bp), "--max-drill-aspect-ratio", "10.0", "-o", str(op_hi)]) == 2
    hi_rep = json.loads(op_hi.read_text(encoding="utf-8"))
    assert [v["id"] for v in hi_rep["violations"] if v["type"] == "DRILL_ASPECT_RATIO"] == ["via:v_small15"]

    assert cli_main(["fab-check", str(bp), "--max-drill-aspect-ratio", "0", "-o", str(op_off)]) == 0
    off_rep = json.loads(op_off.read_text(encoding="utf-8"))
    assert off_rep["counts"].get("DRILL_ASPECT_RATIO", 0) == 0


def test_invalid_region_polygon_caught_pre_repair_and_clean_silent() -> None:
    bowtie_pts = [[0.0, 0.0], [4.0, 4.0], [4.0, 0.0], [0.0, 4.0]]
    clean_pts = [[6.0, 0.0], [10.0, 0.0], [10.0, 4.0], [6.0, 4.0]]
    ring_bad = {
        "id": "reg_bad_pwr",
        "layer": "TOP",
        "net": "VDD_TEST",
        "pts": bowtie_pts,
    }
    ring_bad_gnd = {
        "id": "reg_bad_gnd",
        "layer": "BOT",
        "net": "GND",
        "pts": [[-5.0, 0.0], [-1.0, 4.0], [-1.0, 0.0], [-5.0, 4.0]],
    }
    ring_clean = {
        "id": "reg_clean",
        "layer": "TOP",
        "net": "VDD_CLEAN",
        "pts": clean_pts,
    }

    # Direct helper checks + .buffer(0) repair preservation
    ok_bad, reason_bad = check_region_validity(ring_bad)
    assert ok_bad is False
    assert "Self-intersection" in reason_bad
    assert region_is_raw_valid(ring_bad) is False
    assert region_polygon(ring_bad).is_valid is True
    assert not region_polygon(ring_bad).is_empty

    assert check_region_validity(ring_clean) == (True, "Valid Geometry")
    assert region_is_raw_valid(ring_clean) is True

    bd = _board(
        regions=[ring_bad, ring_bad_gnd, ring_clean],
        comps={"R40": {"pkg": "R0603", "pads": [_pad("1", "VDD_CLEAN", 8.0, 2.0)]}},
    )

    # Default (skips GND): flags reg_bad_pwr (LOW), ignores reg_bad_gnd, still catches DEAD_COPPER_ISLAND, clean silent
    rep_def = scan_craft_defects(bd, None)
    inv_def = [f for f in rep_def["findings"] if f["kind"] == "INVALID_REGION_POLYGON"]
    assert [f["ids"] for f in inv_def] == [["reg_bad_pwr"]]
    assert inv_def[0]["severity"] == "LOW"
    assert "Self-intersection" in inv_def[0]["validity_reason"]
    dead_def = [f for f in rep_def["findings"] if f["kind"] == "DEAD_COPPER_ISLAND"]
    assert any("reg_bad_pwr" in f["ids"] for f in dead_def)
    assert not any("reg_clean" in f["ids"] for f in inv_def)

    # With GND included (skip_nets=set()): flags both reg_bad_pwr and reg_bad_gnd
    rep_all = scan_craft_defects(bd, None, skip_nets=set())
    inv_all = sorted(f["ids"][0] for f in rep_all["findings"] if f["kind"] == "INVALID_REGION_POLYGON")
    assert inv_all == ["reg_bad_gnd", "reg_bad_pwr"]


def test_eccentric_via_landing_positive_and_negative_guards() -> None:
    vias = [
        # 1. Grazing track endpoint 0.20 mm off center (d=0.40 -> pad_r=0.20, h=0.20 -> drill_r=0.10, w=0.15) -> FLAG
        {"id": "v_ecc_trk", "net": "SIG_ECC_T", "x": 0.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 2. Grazing arc sweeping at 0.16 mm from center (pad_r=0.20, drill_r=0.10, w=0.15) -> FLAG
        {"id": "v_ecc_arc", "net": "SIG_ECC_A", "x": 5.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 3. Centered track ending at via center -> CLEAN
        {"id": "v_ctr", "net": "SIG_CTR", "x": 10.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 4. Via inside same-net pad with nearby grazing track -> CLEAN
        {"id": "v_pad", "net": "SIG_PAD", "x": -5.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 5. Via inside same-net copper region with nearby grazing track -> CLEAN
        {"id": "v_reg", "net": "PWR_REG", "x": -10.0, "y": 0.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 6. Via covered by a wide same-net bus bar (w=1.20 mm, offset=0.25 mm <= w/2=0.60 mm) -> CLEAN
        {"id": "v_bus", "net": "PWR_BUS", "x": -15.0, "y": 0.0, "d": 0.50, "h": 0.25, "l1": "TOP", "l2": "BOT"},
        # 7. Clean multi-branch landing: one grazing + one centered on same layer -> CLEAN
        {"id": "v_multi", "net": "SIG_MULTI", "x": 0.0, "y": 6.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
        # 8. Subtle off-center track (0.06 mm < drill_r=0.10 mm): silent under default, caught under strict 0.045 mm
        {"id": "v_sub", "net": "SIG_SUB", "x": 5.0, "y": 6.0, "d": 0.40, "h": 0.20, "l1": "TOP", "l2": "BOT"},
    ]
    tracks = [
        {"id": "t_ecc_top", "layer": "TOP", "net": "SIG_ECC_T", "w": 0.15, "pts": [[0.20, 0.0], [2.0, 0.0]]},
        {"id": "t_ecc_bot", "layer": "BOT", "net": "SIG_ECC_T", "w": 0.15, "pts": [[0.0, 0.0], [0.0, -2.0]]},
        {"id": "t_arca_bot", "layer": "BOT", "net": "SIG_ECC_A", "w": 0.15, "pts": [[5.0, 0.0], [5.0, -2.0]]},
        {"id": "t_ctr_top", "layer": "TOP", "net": "SIG_CTR", "w": 0.15, "pts": [[10.0, 0.0], [12.0, 0.0]]},
        {"id": "t_ctr_bot", "layer": "BOT", "net": "SIG_CTR", "w": 0.15, "pts": [[10.0, 0.0], [10.0, -2.0]]},
        {"id": "t_pad_graze", "layer": "TOP", "net": "SIG_PAD", "w": 0.15, "pts": [[-4.80, 0.0], [-3.0, 0.0]]},
        {"id": "t_reg_graze", "layer": "TOP", "net": "PWR_REG", "w": 0.15, "pts": [[-9.80, 0.0], [-8.0, 0.0]]},
        {"id": "t_bus_wide", "layer": "TOP", "net": "PWR_BUS", "w": 1.20, "pts": [[-17.0, 0.25], [-13.0, 0.25]]},
        {"id": "t_multi_g", "layer": "TOP", "net": "SIG_MULTI", "w": 0.15, "pts": [[0.20, 6.0], [2.0, 6.0]]},
        {"id": "t_multi_c", "layer": "TOP", "net": "SIG_MULTI", "w": 0.15, "pts": [[0.0, 6.0], [-2.0, 6.0]]},
        {"id": "t_sub_top", "layer": "TOP", "net": "SIG_SUB", "w": 0.20, "pts": [[5.06, 6.0], [7.0, 6.0]]},
        {"id": "t_sub_bot", "layer": "BOT", "net": "SIG_SUB", "w": 0.20, "pts": [[5.0, 6.0], [5.0, 8.0]]},
    ]
    arcs = [
        # Center at (5.0, 1.16), r=1.00 -> closest approach at (5.0, 0.16), distance = 0.16 mm
        {"id": "a_ecc_top", "layer": "TOP", "net": "SIG_ECC_A", "cx": 5.0, "cy": 1.16, "r": 1.00, "sa": 240.0, "ea": 300.0, "w": 0.15},
    ]
    comps = {
        "U50": {"pkg": "QFN-16", "pads": [_pad("1", "SIG_PAD", -5.0, 0.0, w=1.0, h=1.0, layer="TOP")]},
    }
    regions = [
        {"id": "r_pwr", "layer": "TOP", "net": "PWR_REG", "pts": [[-11.0, -1.0], [-9.0, -1.0], [-9.0, 1.0], [-11.0, 1.0]]},
    ]
    bd = _board(comps=comps, tracks=tracks, arcs=arcs, vias=vias, regions=regions)

    rep_def = scan_craft_defects(bd, None)
    ecc_def = {f["ids"][0]: f for f in rep_def["findings"] if f["kind"] == "ECCENTRIC_VIA_LANDING"}
    assert set(ecc_def.keys()) == {"v_ecc_trk", "v_ecc_arc"}
    assert ecc_def["v_ecc_trk"]["severity"] == "INFO"
    assert ecc_def["v_ecc_trk"]["drill_edge_margin_mm"] < 0.0
    assert abs(ecc_def["v_ecc_arc"]["offset_mm"] - 0.16) < 0.005

    # Strict threshold mode catches subtle 0.06 mm offset too, while keeping centered/pad/region/bus/multi clean
    rep_strict = scan_craft_defects(bd, None, eccentric_via_min_mm=0.045)
    ecc_strict = {f["ids"][0] for f in rep_strict["findings"] if f["kind"] == "ECCENTRIC_VIA_LANDING"}
    assert ecc_strict == {"v_ecc_trk", "v_ecc_arc", "v_sub"}
