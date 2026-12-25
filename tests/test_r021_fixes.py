"""Unit tests for Stage 4A R021 fixes: hv-check caching/STRtree, embedded outline slots,
tightened discrete-SMD VIP/nibbling audit, and ADC suffix exclusion in POWER_OR_GND_NET_RE.
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

from pcbtwin.checks import hv_creepage as hvc
from pcbtwin.checks._geom import is_power_or_gnd_net
from pcbtwin.checks.hv_creepage import check_hv_isolation, creepage_distance_mm
from pcbtwin.checks.net_audit import scan_craft_defects


def _smd_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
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


def _outline_with_top_slot(width: float, depth: float, *, half_w: float = 15.0, half_h: float = 10.0) -> list[list[float]]:
    hw = width / 2.0
    return [
        [-half_w, -half_h],
        [half_w, -half_h],
        [half_w, half_h],
        [hw, half_h],
        [hw, half_h - depth],
        [-hw, half_h - depth],
        [-hw, half_h],
        [-half_w, half_h],
    ]


def _outline_with_l_slot(width: float = 0.76) -> list[list[float]]:
    # Carves an L-shaped slot from the top edge y=10 down to y=2, then east to x=6
    return [
        [-15.0, -10.0],
        [15.0, -10.0],
        [15.0, 10.0],
        [width, 10.0],
        [width, 2.0 + width],
        [6.0, 2.0 + width],
        [6.0, 2.0],
        [0.0, 2.0],
        [0.0, 10.0],
        [-15.0, 10.0],
    ]


def test_a_r021_1_cached_visibility_graph_matches_exact_dijkstra() -> None:
    """Cached reflex-vertex APSP visibility graph must match brute-force Dijkstra exactly."""
    outline = _outline_with_l_slot(width=1.4)
    outline_pts = [(float(p[0]), float(p[1])) for p in outline]
    obst, surface_tol, old_verts = hvc._build_visibility_context([], outline_pts)
    vg = hvc._VisibilityGraph([], outline=outline_pts)

    test_pairs = [
        ((-3.0, 7.0), (4.0, 7.0)),     # blocked by vertical arm of L-slot
        ((-3.0, 5.0), (7.5, 5.0)),     # blocked by L-slot bend
        ((-10.0, -5.0), (10.0, -5.0)), # clear direct line
        ((2.5, 5.0), (8.0, 1.0)),      # around east tip of L-slot
    ]
    for pa, pb in test_pairs:
        old_d, _old_path = hvc._dijkstra_vis([pa], [pb], old_verts, obst, surface_tol)
        new_d, new_path = vg.point_distance(pa, pb)
        assert math.isclose(new_d, old_d, abs_tol=1e-4), f"Mismatch for {pa}->{pb}: {new_d} vs {old_d}"
        assert len(new_path) >= 2


def test_a_r021_2_embedded_outline_slots_sub_min_vs_effective() -> None:
    """Sub-1.0 mm outline-carved slots must be flagged and bridged for PD2 bare-FR4 creepage,
    while >= 1.2 mm outline-carved slots must remain open and receive creepage credit.
    """
    # Direct creepage_distance_mm checks
    pt_a = (-2.0, 7.0)
    pt_b = (2.0, 7.0)
    straight = math.dist(pt_a, pt_b)

    thin_outline = _outline_with_top_slot(width=0.75, depth=8.0)
    cpg_thin = creepage_distance_mm(pt_a, pt_b, [], outline=thin_outline, min_slot_width_mm=1.0)
    assert math.isclose(cpg_thin, straight, abs_tol=1e-3)

    wide_outline = _outline_with_top_slot(width=1.20, depth=8.0)
    cpg_wide = creepage_distance_mm(pt_a, pt_b, [], outline=wide_outline, min_slot_width_mm=1.0)
    # Path goes (-2,7) -> (-0.6, 2.0) -> (0.6, 2.0) -> (2, 7)
    expected_wide = math.hypot(1.4, 5.0) + 1.20 + math.hypot(1.4, 5.0)
    assert cpg_wide > straight + 7.0
    assert math.isclose(cpg_wide, expected_wide, abs_tol=0.05)

    # Full check_hv_isolation checks (HV pad at (-3, 7), LV pad at (+3, 7), 1x1 mm -> 5.0 mm air gap)
    # At 800 V basic PD2 IIIa: clearance req = 4.25 mm, creepage req = 8.0 mm
    def _make_board(outline: list[list[float]]) -> dict:
        return {
            "layers": ["TOP", "BOT"],
            "outline": outline,
            "cutouts": [],
            "comps": {
                "J_HV": {
                    "pkg": "HDR2",
                    "side": "TOP",
                    "x": -3.0,
                    "y": 7.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [_smd_pad("1", "HV_BUS", -3.0, 7.0, 1.0, 1.0)],
                },
                "J_LV": {
                    "pkg": "HDR2",
                    "side": "TOP",
                    "x": 3.0,
                    "y": 7.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [_smd_pad("1", "LV_3V3", 3.0, 7.0, 1.0, 1.0)],
                },
            },
            "tracks": [],
            "arcs": [],
            "vias": [],
            "regions": [],
        }

    # Sub-minimum 0.75 mm straight slot -> fails PD2 creepage, emits warning, preserves raw distance
    res_thin = check_hv_isolation(
        _make_board(thin_outline), None, hv_nets={"HV_BUS": 800.0}, grade="basic", pollution_degree=2
    )
    assert res_thin["ok"] is False
    assert res_thin["ignored_thin_slots"] == 1
    assert len(res_thin["sub_min_width_slots"]) == 1
    assert res_thin["sub_min_width_slots"][0]["effective_for_creepage"] is False
    assert math.isclose(res_thin["sub_min_width_slots"][0]["width_mm"], 0.75, abs_tol=0.02)
    assert math.isclose(res_thin["min_creepage_mm"], 5.0, abs_tol=0.05)
    assert res_thin["raw_min_creepage_mm"] > 10.0
    assert any(f["code"] == "SUB_MIN_OUTLINE_SLOT" for f in res_thin["architecture_findings"])
    assert any(v["kind"] == "SURFACE_CREEPAGE" for v in res_thin["violations"])

    # Sub-minimum L-shaped 0.76 mm slot -> also detected and bridged cleanly
    res_l = check_hv_isolation(
        _make_board(_outline_with_l_slot(0.76)), None, hv_nets={"HV_BUS": 800.0}, grade="basic", pollution_degree=2
    )
    assert len(res_l["sub_min_width_slots"]) == 1
    assert res_l["sub_min_width_slots"][0]["effective_for_creepage"] is False
    assert math.isclose(res_l["sub_min_width_slots"][0]["width_mm"], 0.76, abs_tol=0.03)
    assert math.isclose(res_l["min_creepage_mm"], 5.0, abs_tol=0.05)
    assert res_l["raw_min_creepage_mm"] > 12.0

    # Effective 1.20 mm straight slot -> properly credited, passes PD2 isolation!
    res_wide = check_hv_isolation(
        _make_board(wide_outline), None, hv_nets={"HV_BUS": 800.0}, grade="basic", pollution_degree=2
    )
    assert res_wide["ok"] is True
    assert res_wide["sub_min_width_slots"] == []
    assert res_wide["ignored_thin_slots"] == 0
    assert len(res_wide["embedded_outline_slots"]) == 1
    assert res_wide["embedded_outline_slots"][0]["effective_for_creepage"] is True
    assert res_wide["min_creepage_mm"] >= 10.0
    assert not any(f["code"] == "SUB_MIN_OUTLINE_SLOT" for f in res_wide["architecture_findings"])


def test_a_r021_3_discrete_smd_drill_in_pad_and_large_pad_exemptions() -> None:
    """Discrete 0805/C0805/SOD-123 pads must never mask drill-in-pad or nibbling vias as INFO,
    while genuine large power/inductor/MOSFET/IC-EP pads keep their exemptions.
    """
    board = {
        "layers": ["TOP", "L2", "BOT"],
        "outline": [[-25.0, -20.0], [25.0, -20.0], [25.0, 20.0], [-25.0, 20.0]],
        "comps": {
            # R0805 with 95.7% overlap (drill fully inside pad, outer ring pokes slightly outside)
            "R1": {
                "pkg": "R0805",
                "x": -15.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("1", "AUX_12V_ADC", -15.0, 0.0, 1.13, 1.38)],
            },
            # C0805 grazing edge overlap (~5%, drill outside)
            "C1": {
                "pkg": "C0805",
                "x": -8.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("2", "3.3V", -8.0, 0.0, 1.41, 1.35)],
            },
            # SOD-123 edge overlap (~36%)
            "D1": {
                "pkg": "SOD-123",
                "x": -1.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("2", "3.3V_EN", -1.0, 0.0, 1.40, 1.27)],
            },
            # Large power inductor pad (2.97 mm^2 >= 2.5 mm^2)
            "L1": {
                "pkg": "IND-SMD_L4.4-W4.2",
                "x": 7.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("1", "SW_5V", 7.0, 0.0, 1.40, 2.12)],
            },
            # Large MOSFET drain tab (6.0 mm^2 >= 2.5 mm^2)
            "Q1": {
                "pkg": "TO-252-2",
                "x": 15.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("2", "VBUS", 15.0, 0.0, 3.00, 2.00)],
            },
            # Compact IC exposed thermal pad (1.3x1.3 = 1.69 mm^2, LFCSP-16 EP)
            "U1": {
                "pkg": "LFCSP-16_L3.0-W3.0-P0.50-BL-EP1.3",
                "x": 7.0,
                "y": -10.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [_smd_pad("17", "GND", 7.0, -10.0, 1.30, 1.30)],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [
            # R1.1: pad x in [-15.565, -14.435]; via at -14.59 (d=0.36 -> ring [-14.77, -14.41] pokes out 0.025mm,
            # drill h=0.20 -> [-14.69, -14.49] strictly inside pad!) -> MUST be HIGH:VIA_IN_PAD_NON_POFV
            {"id": "v_r1", "net": "AUX_12V_ADC", "x": -14.59, "y": 0.0, "d": 0.36, "h": 0.20},
            # C1.2: pad x in [-8.705, -7.295]; via at -7.17 (d=0.36 -> grazing edge overlap, drill outside) -> HIGH:NIBBLING_VIA
            {"id": "v_c1", "net": "3.3V", "x": -7.17, "y": 0.0, "d": 0.36, "h": 0.20},
            # D1.2: pad x in [-1.70, -0.30]; via at -0.25 (d=0.40 -> ~36% overlap, drill half out) -> HIGH:NIBBLING_VIA
            {"id": "v_d1", "net": "3.3V_EN", "x": -0.25, "y": 0.0, "d": 0.40, "h": 0.20},
            # L1.1: large inductor pad edge via (drill near edge, area 2.97 >= 2.5) -> INFO:POWER_PAD_EDGE_VIA
            {"id": "v_l1", "net": "SW_5V", "x": 7.62, "y": 0.0, "d": 0.40, "h": 0.20},
            # Q1.2: MOSFET tab edge via -> INFO:POWER_PAD_EDGE_VIA
            {"id": "v_q1", "net": "VBUS", "x": 16.45, "y": 0.0, "d": 0.50, "h": 0.25},
            # U1.17: compact LFCSP EP thermal via (drill inside EP) -> EXEMPT
            {"id": "v_u1", "net": "GND", "x": 7.45, "y": -10.0, "d": 0.40, "h": 0.20},
        ],
        "regions": [
            ["TOP", "3.3V", [[-10.5, -3.0], [-5.5, -3.0], [-5.5, 3.0], [-10.5, 3.0]], []],
            ["TOP", "AUX_12V_ADC", [[-17.5, -3.0], [-12.5, -3.0], [-12.5, 3.0], [-17.5, 3.0]], []],
        ],
    }

    res = scan_craft_defects(board, None, skip_nets=set())
    vips = [f for f in res["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"]
    nibs = [f for f in res["findings"] if f["kind"] == "NIBBLING_VIA"]
    pows = [f for f in res["findings"] if f["kind"] == "POWER_PAD_EDGE_VIA"]

    assert [tuple(f["ids"])[1] for f in vips] == ["R1.1"]
    assert all(f["severity"] == "HIGH" for f in vips)
    assert {tuple(f["ids"])[1] for f in nibs} == {"C1.2", "D1.2"}
    assert all(f["severity"] == "HIGH" for f in nibs)
    assert {tuple(f["ids"])[1] for f in pows} == {"L1.1", "Q1.2"}
    assert all(f["severity"] == "INFO" for f in pows)
    assert not any("U1.17" in f["ids"] for f in vips + nibs)


def test_a_r021_4_power_or_gnd_net_excludes_adc_suffix() -> None:
    """ADC measurement/sensing suffixes must be excluded from power/ground rail classification."""
    for net in (
        "AUX_12V_ADC",
        "AUX_5V_ADC",
        "VBUS_ADC",
        "VIN_ADC",
        "VDD_3V3_ADC",
        "AVDD_ADC",
        "TEMP_ADC",
        "ISNS_ADC",
        "ADC_3V3_MON",
    ):
        assert is_power_or_gnd_net(net) is False, f"Expected False for {net}"

    for net in ("12V", "5V", "3.3V", "VCC", "VBUS", "HVGND", "GND", "AGND", "DGND", "AGND_ADC", "AVDD", "DVDD"):
        assert is_power_or_gnd_net(net) is True, f"Expected True for {net}"


def test_a_r021_1_and_2_hv_check_scales_under_5s_on_multislot_board() -> None:
    """check_hv_isolation must stay <= 5 s on a dense multi-slot board with rounded corners."""
    # Rounded 4-slot outline (sub-1.0 mm milled slots) + 120 HV x 400 LV primitives
    outline: list[list[float]] = [
        [-38.5, -29.0],
        [-1.5, -29.0],
        [-1.5, -20.0],
        [-0.74, -20.0],
        [-0.74, -29.0],
        [38.5, -29.0],
        [38.5, 29.0],
        [15.48, 29.0],
        [15.48, 24.2],
        [14.72, 24.2],
        [14.72, 29.0],
        [7.26, 29.0],
        [7.26, 24.2],
        [6.50, 24.2],
        [6.50, 29.0],
        [1.14, 29.0],
        [1.14, 19.65],
        [7.30, 19.65],
        [7.30, 18.89],
        [0.38, 18.89],
        [0.38, 29.0],
        [-38.5, 29.0],
    ]
    hv_pads = [
        _smd_pad(str(i + 1), "HV_BUS", 10.0 + (i % 10) * 2.4, -24.0 + (i // 10) * 4.0, 0.8, 0.8, layer="BOT")
        for i in range(120)
    ]
    lv_pads = [
        _smd_pad(str(i + 1), "LV_SIG", -34.0 + (i % 20) * 1.4, -24.0 + (i // 20) * 2.4, 0.6, 0.6, layer="BOT")
        for i in range(400)
    ]
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": outline,
        "cutouts": [],
        "comps": {
            "U_HV": {"pkg": "MOD", "side": "BOT", "x": 0.0, "y": 0.0, "rot": 0.0, "mirror": False, "vrot": 0.0, "pads": hv_pads},
            "U_LV": {"pkg": "MOD", "side": "BOT", "x": 0.0, "y": 0.0, "rot": 0.0, "mirror": False, "vrot": 0.0, "pads": lv_pads},
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    t0 = time.perf_counter()
    res = check_hv_isolation(board, None, hv_nets={"HV_BUS": 2200.0}, grade="reinforced", pollution_degree=2, material_group="IIIa")
    elapsed = time.perf_counter() - t0
    assert elapsed <= 5.0, f"Synthetic multi-slot hv-check took {elapsed:.2f}s (> 5.0s)"
    assert len(res["sub_min_width_slots"]) == 4
    assert res["ignored_thin_slots"] == 4
    assert res["ok"] is False

    # Optional real-board CLI check when caller sets PCBTWIN_R021_BENCH_DIR
    bench_dir = os.environ.get("PCBTWIN_R021_BENCH_DIR")
    if not bench_dir:
        return
    broot = Path(bench_dir)
    cfg = broot / "hv_config_r021.json"
    ref_b = broot / "board_r021_ref.board.json"
    base_b = broot / "board_r021_baseline.board.json"
    if not (cfg.exists() and ref_b.exists() and base_b.exists()):
        return
    kit_root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    for label, bpath, expected_layout_clr in (("ref", ref_b, 3.2844), ("baseline", base_b, 3.1595)):
        t1 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable, "-m", "pcbtwin", "hv-check", str(bpath),
                "--hv-config", str(cfg), "--grade", "reinforced",
                "--pollution-degree", "2", "--material-group", "IIIa",
            ],
            cwd=str(kit_root), env=env, capture_output=True, text=True, timeout=15,
        )
        el = time.perf_counter() - t1
        assert proc.returncode in (0, 2), f"{label} rc={proc.returncode} stderr={proc.stderr}"
        assert el <= 5.0, f"{label} hv-check took {el:.2f}s (> 5.0s)"
        data = json.loads(proc.stdout.strip())
        assert data["embedded_outline_slots"] == 4
        assert data["sub_min_width_slots"] == 4
        assert data["ignored_thin_slots"] == 4
        assert math.isclose(data["min_creepage_mm"], 3.28, abs_tol=1e-3)
        assert math.isclose(data["raw_min_creepage_mm"], 18.3605, abs_tol=1e-3)
        assert math.isclose(data["min_layout_clearance_mm"], expected_layout_clr, abs_tol=1e-3)
        assert data["architecture_warnings"] >= 1
