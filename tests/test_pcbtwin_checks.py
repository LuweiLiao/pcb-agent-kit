"""Unit tests for pcbtwin.checks (net_audit, hv_creepage, body_3d) and pcbtwin.sync (adsync)."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from PIL import Image

from pcbtwin.checks import (
    check_b2b_mate,
    check_body_collisions,
    check_hv_isolation,
    creepage_distance_mm,
    iec60664_limits_mm,
    ipc2221_clearance_mm,
    load_body_polygons,
    render_net_montage,
    scan_craft_defects,
    scan_detour_audit,
    transform_body_to_board,
)
from pcbtwin.sync import (
    AltiumSyncAdapter,
    canonical_arc_key,
    canonical_region_key,
    canonical_track_key,
    canonical_via_key,
    detect_user_overrides,
    load_override_manifest,
    plan_writeback,
    save_override_manifest,
    verify_readback,
)


def _make_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.6,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    th: bool = False,
    hole: float = 0.0,
    lx: float | None = None,
    ly: float | None = None,
    arot: float = 0.0,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": ["TOP", "L2", "L3", "BOT"] if th else [layer],
        "th": th,
        "hole": hole,
        "ax": ax,
        "ay": ay,
        "arot": arot,
        "shape": shape,
        "w": w,
        "h": h,
        "lx": ax if lx is None else lx,
        "ly": ay if ly is None else ly,
        "lrot": 0.0,
    }


def _make_base_board(comps: dict | None = None, *, layers: list[str] | None = None) -> dict:
    return {
        "units": "mm",
        "origin_mil": [1000.0, 2000.0],
        "outline": [[-20.0, -15.0], [20.0, -15.0], [20.0, 15.0], [-20.0, 15.0]],
        "cutouts": [],
        "layers": layers or ["TOP", "L2", "L3", "BOT"],
        "layer_info": [
            {"name": "TOP", "ad_no": 1, "ad_name": "TopLayer"},
            {"name": "L2", "ad_no": 2, "ad_name": "MidLayer1"},
            {"name": "L3", "ad_no": 3, "ad_name": "MidLayer2"},
            {"name": "BOT", "ad_no": 32, "ad_name": "BottomLayer"},
        ],
        "comps": comps or {},
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
        "compregions": [],
    }


# ===========================================================================
# 1. net_audit: scan_craft_defects & render_net_montage
# ===========================================================================


class TestNetAudit:
    def test_catches_acute_junction_and_passes_orthogonal_t(self) -> None:
        board = _make_base_board()
        route = {
            "tracks": [
                # 45-deg Y-junction meeting straight trunk interior on SIG_Y -> ACUTE_JUNCTION
                {"id": "t1", "net": "SIG_Y", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [10.0, 0.0]]},
                {"id": "t2", "net": "SIG_Y", "layer": "TOP", "w": 0.15, "pts": [[5.0, 0.0], [7.0, 2.0]]},
                # Clean 90-deg orthogonal T-junction on SIG_T -> should NOT trigger ACUTE_JUNCTION
                {"id": "t3", "net": "SIG_T", "layer": "TOP", "w": 0.15, "pts": [[0.0, 5.0], [10.0, 5.0]]},
                {"id": "t4", "net": "SIG_T", "layer": "TOP", "w": 0.15, "pts": [[5.0, 5.0], [5.0, 8.0]]},
            ],
            "vias": [],
            "regions": [],
        }

        res = scan_craft_defects(board, route)
        acute = [f for f in res["findings"] if f["kind"] == "ACUTE_JUNCTION"]
        assert len(acute) == 1
        assert acute[0]["net"] == "SIG_Y"
        assert math.isclose(acute[0]["x"], 5.0, abs_tol=0.02)
        assert math.isclose(acute[0]["y"], 0.0, abs_tol=0.02)
        assert res["summary"]["ACUTE_JUNCTION"] == 1
        assert res["total"] >= 1

    def test_catches_nibbling_via_but_allows_centered_vippo_and_clean_outside(self) -> None:
        board = _make_base_board(
            comps={
                "U1": {
                    "pkg": "QFN",
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [
                        _make_pad("1", "PWR_A", 0.0, 0.0, w=1.0, h=0.6),
                        _make_pad("2", "SIG_BGA", 5.0, 0.0, w=0.28, h=0.28, shape="circle"),
                        _make_pad("3", "PWR_BIG", 10.0, 0.0, w=1.2, h=1.2),
                    ],
                }
            }
        )
        route = {
            "tracks": [],
            "vias": [
                # Nibbling via right on the right edge of U1.1 (pad right edge is x=0.50)
                {"id": "v_nib", "net": "PWR_A", "x": 0.50, "y": 0.0, "d": 0.30, "h": 0.15},
                # Clean outside via far from U1.1
                {"id": "v_out", "net": "PWR_A", "x": -1.50, "y": 0.0, "d": 0.30, "h": 0.15},
                # Centered VIPPO on small circular BGA pad U1.2 -> allowed!
                {"id": "v_bga", "net": "SIG_BGA", "x": 5.0, "y": 0.0, "d": 0.30, "h": 0.15},
                # Fully enclosed VIPPO inside large pad U1.3 -> allowed!
                {"id": "v_in", "net": "PWR_BIG", "x": 10.1, "y": 0.0, "d": 0.30, "h": 0.15},
            ],
            "regions": [],
        }

        res = scan_craft_defects(board, route)
        nib = [f for f in res["findings"] if f["kind"] == "NIBBLING_VIA"]
        assert len(nib) == 1
        assert nib[0]["net"] == "PWR_A"
        assert "v_nib" in nib[0]["ids"]

    def test_catches_width_bulge_and_clears_with_taper_region(self) -> None:
        board = _make_base_board()
        # Wide 0.60 mm track ending into narrow 0.20 mm track (ratio 3.0 >= 1.6)
        route_unmitigated = {
            "tracks": [
                {"id": "t_wide", "net": "VDD_5V", "layer": "TOP", "w": 0.60, "pts": [[0.0, 0.0], [4.0, 0.0]]},
                {"id": "t_thin", "net": "VDD_5V", "layer": "TOP", "w": 0.20, "pts": [[4.0, 0.0], [8.0, 0.0]]},
                # Continuous wide trunk with narrow T-tap from interior -> no cap bulge!
                {"id": "t_trunk", "net": "VDD_3V3", "layer": "TOP", "w": 0.60, "pts": [[0.0, 4.0], [8.0, 4.0]]},
                {"id": "t_tap", "net": "VDD_3V3", "layer": "TOP", "w": 0.20, "pts": [[4.0, 4.0], [4.0, 7.0]]},
            ],
            "vias": [],
            "regions": [],
        }
        res_bad = scan_craft_defects(board, route_unmitigated)
        bulges = [f for f in res_bad["findings"] if f["kind"] == "WIDTH_BULGE"]
        assert len(bulges) == 1
        assert bulges[0]["net"] == "VDD_5V"

        # Adding a C1 taper solid copper Region covering the transition eliminates WIDTH_BULGE
        route_tapered = dict(
            route_unmitigated,
            regions=[
                {
                    "id": "r_taper",
                    "net": "VDD_5V",
                    "layer": "TOP",
                    "pts": [[3.6, -0.30], [4.4, -0.10], [4.4, 0.10], [3.6, 0.30]],
                }
            ],
        )
        res_clean = scan_craft_defects(board, route_tapered)
        assert res_clean["summary"].get("WIDTH_BULGE", 0) == 0

    def test_catches_v_spike_z_kink_false_90_cap_and_asymmetric_dual_via(self) -> None:
        board = _make_base_board()
        route = {
            "tracks": [
                # Chamfered V-spike (diag up-right -> short 0.2mm horizontal bridge -> diag down-right)
                {
                    "id": "t_vspike",
                    "net": "SIG_V",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [[0.0, 0.0], [2.0, 2.0], [2.2, 2.0], [4.2, 0.0]],
                },
                # Short Z-kink (opposite-sign 45-deg turns with 0.2mm bridge)
                {
                    "id": "t_zkink",
                    "net": "SIG_Z",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [[0.0, 4.0], [2.0, 4.0], [2.15, 4.15], [4.0, 4.15]],
                },
                # False 90-deg cap (H -> tiny 0.15mm 45-deg bevel -> V)
                {
                    "id": "t_cap90",
                    "net": "SIG_C",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [[0.0, 8.0], [2.0, 8.0], [2.10, 8.10], [2.10, 10.0]],
                },
                # Asymmetric dual-via power transition (trunk hits only v1; v2 hangs off one side)
                {"id": "t_p1", "net": "VIN", "layer": "TOP", "w": 0.40, "pts": [[-8.0, 0.0], [-4.0, 0.0]]},
                {"id": "t_p2", "net": "VIN", "layer": "L3", "w": 0.40, "pts": [[-4.0, 0.0], [-4.0, -4.0]]},
            ],
            "vias": [
                {"id": "v_p1", "net": "VIN", "x": -4.0, "y": 0.0, "d": 0.30, "h": 0.15},
                {"id": "v_p2", "net": "VIN", "x": -4.0, "y": 0.50, "d": 0.30, "h": 0.15},
            ],
            "regions": [],
        }

        res = scan_craft_defects(board, route)
        assert res["summary"].get("V_SPIKE", 0) >= 1
        assert res["summary"].get("Z_KINK", 0) >= 1
        assert res["summary"].get("FALSE_90_CAP", 0) >= 1
        assert res["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1

    def test_asymmetric_hangoff_vs_symmetric_dual_via_and_sharp_v_spike(self) -> None:
        board = _make_base_board()
        # Both vias connected on TOP & L3, but v2 hangs off +Y side of trunk on y=0
        route_asym = {
            "tracks": [
                {"id": "t1", "net": "VBUS", "layer": "TOP", "w": 0.40, "pts": [[0.0, 0.0], [4.0, 0.0], [4.0, 0.45]]},
                {"id": "t2", "net": "VBUS", "layer": "L3", "w": 0.40, "pts": [[4.0, 0.45], [4.0, 0.0], [8.0, 0.0]]},
                # Sharp unchamfered diagonal V-spike
                {"id": "t3", "net": "SIG_SHARP", "layer": "TOP", "w": 0.15, "pts": [[0.0, 5.0], [2.0, 7.0], [4.0, 5.0]]},
            ],
            "vias": [
                {"id": "v1", "net": "VBUS", "x": 4.0, "y": 0.0, "d": 0.30, "h": 0.15},
                {"id": "v2", "net": "VBUS", "x": 4.0, "y": 0.45, "d": 0.30, "h": 0.15},
            ],
            "regions": [],
        }
        res_asym = scan_craft_defects(board, route_asym)
        assert res_asym["summary"].get("ASYMMETRIC_DUAL_VIA", 0) >= 1
        assert res_asym["summary"].get("V_SPIKE", 0) >= 1

        # Symmetric dual vias straddling y=0 centerline with symmetric solid Region -> CLEAN
        route_sym = {
            "tracks": [
                {"id": "t1", "net": "VBUS", "layer": "TOP", "w": 0.40, "pts": [[0.0, 0.0], [4.0, 0.0]]},
                {"id": "t2", "net": "VBUS", "layer": "L3", "w": 0.40, "pts": [[4.0, 0.0], [8.0, 0.0]]},
            ],
            "vias": [
                {"id": "v1", "net": "VBUS", "x": 4.0, "y": -0.225, "d": 0.30, "h": 0.15},
                {"id": "v2", "net": "VBUS", "x": 4.0, "y": 0.225, "d": 0.30, "h": 0.15},
            ],
            "regions": [
                {"id": "r1", "net": "VBUS", "layer": "TOP", "pts": [[3.6, -0.45], [4.4, -0.45], [4.4, 0.45], [3.6, 0.45]]},
                {"id": "r2", "net": "VBUS", "layer": "L3", "pts": [[3.6, -0.45], [4.4, -0.45], [4.4, 0.45], [3.6, 0.45]]},
            ],
        }
        res_sym = scan_craft_defects(board, route_sym)
        assert res_sym["summary"].get("ASYMMETRIC_DUAL_VIA", 0) == 0

    def test_render_net_montage_writes_valid_png(self, tmp_path: Path) -> None:
        board = _make_base_board(
            comps={
                "R1": {
                    "pkg": "R0603",
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [
                        _make_pad("1", "SPI_CLK", -1.0, 0.0),
                        _make_pad("2", "SPI_MOSI", 1.0, 0.0),
                    ],
                },
                "R2": {
                    "pkg": "R0603",
                    "side": "TOP",
                    "x": 8.0,
                    "y": 4.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [
                        _make_pad("1", "SPI_CLK", 7.0, 4.0),
                        _make_pad("2", "SPI_MOSI", 9.0, 4.0),
                    ],
                },
            }
        )
        route = {
            "tracks": [
                {"id": "t1", "net": "SPI_CLK", "layer": "TOP", "w": 0.15, "pts": [[-1.0, 0.0], [3.0, 0.0], [7.0, 4.0]]},
                {"id": "t2", "net": "SPI_MOSI", "layer": "BOT", "w": 0.15, "pts": [[1.0, 0.0], [5.0, 0.0], [9.0, 4.0]]},
            ],
            "arcs": [
                {"id": "a1", "net": "SPI_CLK", "layer": "TOP", "cx": 3.0, "cy": 1.0, "r": 1.0, "sa": 270.0, "ea": 315.0, "w": 0.15}
            ],
            "vias": [
                {"id": "v1", "net": "SPI_MOSI", "x": 1.0, "y": 0.0, "d": 0.30, "h": 0.15},
            ],
            "regions": [
                {"id": "r1", "net": "SPI_CLK", "layer": "TOP", "pts": [[-1.3, -0.3], [-0.7, -0.3], [-0.7, 0.3], [-1.3, 0.3]]},
            ],
        }

        written = render_net_montage(board, route, tmp_path, cols=2, rows=2, tile_px=240)
        assert len(written) == 1
        png_path = Path(written[0])
        assert png_path.exists()
        assert png_path.stat().st_size > 1000
        with Image.open(png_path) as img:
            assert img.format == "PNG"
            assert img.width == 480
            assert img.height > 240
            # Verify image is not blank (contains multiple colors)
            extrema = img.getextrema()
            assert any(hi > lo for lo, hi in extrema)

    def test_scan_detour_audit_flags_long_detour_and_u_turns_but_passes_clean_direct(self) -> None:
        board = _make_base_board(
            comps={
                "U1": {
                    "pkg": "QFN",
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [
                        _make_pad("1", "DIRECT_SIG", 0.0, 0.0),
                        _make_pad("2", "DIRECT_SIG", 10.0, 0.0),
                        _make_pad("3", "DETOUR_SIG", 0.0, 2.0),
                        _make_pad("4", "DETOUR_SIG", 10.0, 2.0),
                        _make_pad("5", "UTURN_SIG", 0.0, -4.0),
                        _make_pad("6", "UTURN_SIG", 4.0, -4.0),
                    ],
                }
            }
        )
        route = {
            "tracks": [
                # Direct clean trace: actual = 10.0 mm, MST = 10.0 mm -> ratio 1.0 -> CLEAN
                {"id": "t_dir", "net": "DIRECT_SIG", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [10.0, 0.0]]},
                # Huge 2.6x detour: actual = 26.0 mm, MST = 10.0 mm, extra = 16.0 mm (>=6mm, ratio >=1.65) -> FLAGGED
                {
                    "id": "t_det",
                    "net": "DETOUR_SIG",
                    "layer": "L3",
                    "w": 0.15,
                    "pts": [[0.0, 2.0], [0.0, 10.0], [10.0, 10.0], [10.0, 2.0]],
                },
                # Chamfered 45-deg U-turn with 3.5 mm vertical legs -> U_TURN flagged
                {
                    "id": "t_uturn",
                    "net": "UTURN_SIG",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [
                        [0.0, -4.0],
                        [0.0, -8.0],
                        [0.5, -8.5],
                        [3.5, -8.5],
                        [4.0, -8.0],
                        [4.0, -4.0],
                    ],
                },
            ],
            "vias": [
                {"id": "v1", "net": "DETOUR_SIG", "x": 0.0, "y": 2.0, "d": 0.30, "h": 0.15},
                {"id": "v2", "net": "DETOUR_SIG", "x": 10.0, "y": 2.0, "d": 0.30, "h": 0.15},
            ],
            "regions": [],
        }

        res = scan_detour_audit(board, route)
        assert res["ok"] is False
        assert res["total_nets"] == 3
        assert res["total_vias"] == 2
        flagged_by_net = {r["net"]: r for r in res["flagged"]}
        assert "DIRECT_SIG" not in flagged_by_net
        assert "DETOUR_SIG" in flagged_by_net
        assert "DETOUR_RATIO" in flagged_by_net["DETOUR_SIG"]["reasons"]
        assert "U_TURN" in flagged_by_net["DETOUR_SIG"]["reasons"]
        assert math.isclose(flagged_by_net["DETOUR_SIG"]["detour_ratio"], 2.6, abs_tol=0.01)
        assert flagged_by_net["DETOUR_SIG"]["via_count"] == 2
        assert "UTURN_SIG" in flagged_by_net
        assert "U_TURN" in flagged_by_net["UTURN_SIG"]["reasons"]
        assert len(flagged_by_net["UTURN_SIG"]["u_turns"]) == 1

        # Clean shortened route passes with ok == True
        clean_route = {
            "tracks": [
                {"id": "t1", "net": "DIRECT_SIG", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [10.0, 0.0]]},
                {"id": "t2", "net": "DETOUR_SIG", "layer": "TOP", "w": 0.15, "pts": [[0.0, 2.0], [10.0, 2.0]]},
                {"id": "t3", "net": "UTURN_SIG", "layer": "TOP", "w": 0.15, "pts": [[0.0, -4.0], [4.0, -4.0]]},
            ],
            "vias": [],
            "regions": [],
        }
        res_clean = scan_detour_audit(board, clean_route)
        assert res_clean["ok"] is True
        assert res_clean["flagged_count"] == 0
        assert res_clean["total_vias"] == 0


# ===========================================================================
# 2. hv_creepage: IPC-2221B, IEC 60664-1, slot-aware creepage & HV isolation
# ===========================================================================


class TestHVCreepage:
    def test_ipc2221_and_iec60664_standards(self) -> None:
        # IPC-2221B B2 external uncoated at 1000 V -> 5.0 mm
        assert math.isclose(ipc2221_clearance_mm(1000.0), 5.0, abs_tol=1e-4)
        # Internal B1 is strictly tighter than external uncoated B2
        assert ipc2221_clearance_mm(500.0, internal=True) == 0.25
        assert ipc2221_clearance_mm(500.0, coated=True) == 0.80
        assert ipc2221_clearance_mm(500.0) == 2.50

        # IEC 60664-1 PD2 Material Group IIIa basic vs reinforced
        lim_800 = iec60664_limits_mm(800.0, grade="basic", pollution_degree=2, material_group="IIIa")
        assert math.isclose(lim_800["creepage_mm"], 8.0, abs_tol=1e-3)
        assert lim_800["clearance_mm"] <= lim_800["creepage_mm"]
        assert lim_800["min_slot_width_mm"] == 1.0

        lim_1000_reinf = iec60664_limits_mm(1000.0, grade="reinforced", pollution_degree=2, material_group="IIIa")
        assert math.isclose(lim_1000_reinf["creepage_mm"], 20.0, abs_tol=1e-3)

    def test_creepage_distance_routes_around_milled_slot(self) -> None:
        pt_a = (-3.0, 0.0)
        pt_b = (3.0, 0.0)
        straight = math.dist(pt_a, pt_b)
        assert math.isclose(straight, 6.0, abs_tol=1e-6)

        # Effective 2 mm wide milled slot blocking the direct path: x in [-1, 1], y in [-4, 4]
        slot = [(-1.0, -4.0), (1.0, -4.0), (1.0, 4.0), (-1.0, 4.0)]
        cpg = creepage_distance_mm(pt_a, pt_b, [slot])
        # Analytical shortest path around y=4: (-3,0)->(-1,4)->(1,4)->(3,0)
        expected = math.hypot(2.0, 4.0) + 2.0 + math.hypot(2.0, 4.0)
        assert cpg > straight + 4.0
        assert math.isclose(cpg, expected, abs_tol=0.05)

        # Sub-1 mm slot (< PD2 minimum 1.0 mm) must be ignored
        thin_slot = [(-0.2, -4.0), (0.2, -4.0), (0.2, 4.0), (-0.2, 4.0)]
        assert math.isclose(creepage_distance_mm(pt_a, pt_b, [thin_slot]), straight, abs_tol=1e-4)

        # Edge-breaking notch slot with board outline forces routing around the interior end only
        outline = [(-10.0, -10.0), (10.0, -10.0), (10.0, 5.0), (-10.0, 5.0)]
        notch_slot = [(-1.0, -2.0), (1.0, -2.0), (1.0, 6.0), (-1.0, 6.0)]
        cpg_notch = creepage_distance_mm((-3.0, 3.0), (3.0, 3.0), [notch_slot], outline=outline)
        expected_notch = math.hypot(2.0, 5.0) + 2.0 + math.hypot(2.0, 5.0)
        assert math.isclose(cpg_notch, expected_notch, abs_tol=0.08)

    def test_check_hv_isolation_fails_without_slot_and_passes_with_slot(self) -> None:
        # HV pad at (-3, 0) and LV pad at (+3, 0), each 1x1 mm -> edge-to-edge = 5.0 mm
        # At 800 V basic PD2 IIIa: air clearance req = 4.25 mm (passes!), creepage req = 8.0 mm (fails without slot!)
        board = _make_base_board(
            comps={
                "J_HV": {
                    "pkg": "HDR2",
                    "side": "TOP",
                    "x": -3.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [_make_pad("1", "HV_BUS", -3.0, 0.0, w=1.0, h=1.0)],
                },
                "J_LV": {
                    "pkg": "HDR2",
                    "side": "TOP",
                    "x": 3.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [_make_pad("1", "LV_3V3", 3.0, 0.0, w=1.0, h=1.0)],
                },
            }
        )

        res_no_slot = check_hv_isolation(board, None, hv_nets={"HV_BUS": 800.0}, grade="basic")
        assert res_no_slot["ok"] is False
        assert math.isclose(res_no_slot["min_clearance_mm"], 5.0, abs_tol=0.05)
        assert math.isclose(res_no_slot["min_creepage_mm"], 5.0, abs_tol=0.05)
        assert any(v["kind"] == "SURFACE_CREEPAGE" for v in res_no_slot["violations"])

        # Add a 2 mm wide x 8 mm tall milled isolation slot between HV and LV pads
        iso_slot = [(-1.0, -4.0), (1.0, -4.0), (1.0, 4.0), (-1.0, 4.0)]
        res_with_slot = check_hv_isolation(
            board,
            None,
            hv_nets={"HV_BUS": 800.0},
            grade="basic",
            slots=[iso_slot],
        )
        assert res_with_slot["ok"] is True
        assert res_with_slot["effective_slots"] == 1
        assert res_with_slot["min_creepage_mm"] >= 8.0
        assert res_with_slot["violations"] == []

        # Inner-layer violation: HV track on L2 too close to LV track on L2
        route_inner_bad = {
            "tracks": [
                {"id": "th", "net": "HV_BUS", "layer": "L2", "w": 0.2, "pts": [[-2.0, 0.0], [-0.2, 0.0]]},
                {"id": "tl", "net": "LV_3V3", "layer": "L2", "w": 0.2, "pts": [[0.2, 0.0], [2.0, 0.0]]},
            ]
        }
        res_inner = check_hv_isolation(
            board,
            route_inner_bad,
            hv_nets={"HV_BUS": 800.0},
            grade="basic",
            slots=[iso_slot],
        )
        assert res_inner["ok"] is False
        assert any(v["kind"] == "INNER_CLEARANCE" and v["layer"] == "L2" for v in res_inner["violations"])


# ===========================================================================
# 3. body_3d: load_body_polygons, transform_body_to_board, check_body_collisions
# ===========================================================================


class TestBody3D:
    def test_load_body_polygons_supports_altium_and_generic_json(self, tmp_path: Path) -> None:
        altium_fp = {
            "result": {
                "name": "MOD_DCDC",
                "body_models": [
                    {"x1": -12.5, "y1": -12.5, "x2": 12.5, "y2": 12.5, "overall_height_mm": 10.5}
                ],
            }
        }
        generic_fp = {
            "name": "C0603",
            "bodies": [
                {"pts": [[-0.8, -0.4], [0.8, -0.4], [0.8, 0.4], [-0.8, 0.4]], "z_min": 0.0, "z_max": 0.8}
            ],
        }
        (tmp_path / "mod.json").write_text(json.dumps(altium_fp), encoding="utf-8")
        (tmp_path / "c0603.json").write_text(json.dumps(generic_fp), encoding="utf-8")

        db = load_body_polygons(tmp_path)
        assert "MOD_DCDC" in db and "C0603" in db
        assert len(db["MOD_DCDC"][0]["pts"]) == 4
        assert db["MOD_DCDC"][0]["z_max"] == 10.5
        assert db["C0603"][0]["z_max"] == 0.8

    def test_transform_body_to_board_matches_mirror_and_vrot(self) -> None:
        comp_top = {"x": 10.0, "y": 5.0, "rot": 90.0, "mirror": False, "vrot": 90.0, "side": "TOP"}
        pts_top = transform_body_to_board(comp_top, [(2.0, 1.0)])
        # R(90) @ (2, 1) = (-1, 2) -> (9, 7)
        assert pts_top == [(9.0, 7.0)]

        # Bottom component mirrors local X then rotates by vrot = -rot = 270 deg
        comp_bot = {"x": 10.0, "y": 5.0, "rot": 90.0, "mirror": True, "vrot": 270.0, "side": "BOT"}
        pts_bot = transform_body_to_board(comp_bot, [(2.0, 1.0)])
        # sx*lx = -2, ly = 1; R(270) @ (-2, 1) = (1, 2) -> (11, 7)
        assert pts_bot == [(11.0, 7.0)]

    def test_check_body_collisions_same_side_vs_opposite_side_and_z_clearance(self) -> None:
        board = _make_base_board(
            comps={
                "U_MOD": {
                    "pkg": "PWR_MODULE_BIG",
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [],
                },
                # Capacitor tucked under U_MOD's true 3D body overhang on TOP -> COLLISION!
                "C_TOP": {
                    "pkg": "CAP_0805",
                    "side": "TOP",
                    "x": 11.5,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [],
                },
                # Identical capacitor at the exact same XY but on BOT -> NO collision!
                "C_BOT": {
                    "pkg": "CAP_0805",
                    "side": "BOT",
                    "x": 11.5,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": True,
                    "vrot": 0.0,
                    "pads": [],
                },
                # Low-profile resistor on TOP beneath an elevated flange (tested separately below)
                "R_LOW": {
                    "pkg": "RES_LOW",
                    "side": "TOP",
                    "x": -11.5,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [],
                },
            }
        )
        body_db = {
            "PWR_MODULE_BIG": [
                # Core body on right side sits on PCB (z: 0..10 mm), extending to x=+12.5 mm
                {"x1": 0.0, "y1": -6.0, "x2": 12.5, "y2": 6.0, "z_min": 0.0, "z_max": 10.0},
                # Elevated heatsink flange on left side (z: 4..10 mm) clearing R_LOW (z: 0..0.6 mm)
                {"x1": -12.5, "y1": -6.0, "x2": 0.0, "y2": 6.0, "z_min": 4.0, "z_max": 10.0},
            ],
            "CAP_0805": [
                {"x1": -1.0, "y1": -0.6, "x2": 1.0, "y2": 0.6, "z_min": 0.0, "z_max": 1.2}
            ],
            "RES_LOW": [
                {"x1": -0.8, "y1": -0.4, "x2": 0.8, "y2": 0.4, "z_min": 0.0, "z_max": 0.6}
            ],
        }

        res = check_body_collisions(board, body_db, clearance_mm=0.254)
        assert res["ok"] is False
        assert res["checked_comps"] == 4
        assert len(res["collisions"]) == 1
        col = res["collisions"][0]
        assert {col["ref_a"], col["ref_b"]} == {"U_MOD", "C_TOP"}
        assert col["side"] == "TOP"
        assert col["overlap_mm2"] > 0.5

        # Moving C_TOP outside the overhang clears the collision
        res_fixed = check_body_collisions(
            board,
            body_db,
            placements={"C_TOP": {"x": 15.0, "y": 0.0}},
            clearance_mm=0.254,
        )
        assert res_fixed["ok"] is True
        assert res_fixed["collisions"] == []

        # Flipping C_TOP to BOT at same XY clears U_MOD (TOP) and now collides with C_BOT (BOT)
        res_flipped = check_body_collisions(
            board,
            body_db,
            placements={"C_TOP": {"flip": True}},
            clearance_mm=0.254,
        )
        assert res_flipped["ok"] is False
        assert len(res_flipped["collisions"]) == 1
        assert {res_flipped["collisions"][0]["ref_a"], res_flipped["collisions"][0]["ref_b"]} == {"C_TOP", "C_BOT"}
        assert res_flipped["collisions"][0]["side"] == "BOT"

        # Flipping C_TOP to BOT with a Y shift clears both U_MOD and C_BOT
        res_flipped_clear = check_body_collisions(
            board,
            body_db,
            placements={"C_TOP": {"flip": True, "y": 4.0}},
            clearance_mm=0.254,
        )
        assert res_flipped_clear["ok"] is True

        # Excluding C_TOP skips it cleanly
        res_excl = check_body_collisions(
            board,
            body_db,
            exclude_refs={"C_TOP"},
            clearance_mm=0.254,
        )
        assert res_excl["ok"] is True


# ===========================================================================
# 4. sync/adsync: canonical keys, overrides, plan_writeback, verify_readback
# ===========================================================================


class TestAdSync:
    def test_canonical_keys_invariance(self) -> None:
        # Order-independent track endpoints
        k1 = canonical_track_key("TOP", "SIG1", 1.000, 2.000, 5.000, 2.000, 0.15)
        k2 = canonical_track_key("TOP", "SIG1", 5.001, 2.000, 0.999, 2.000, 0.15)
        assert k1 == k2

        # Via quantization
        assert canonical_via_key("PWR", 3.0, 4.0, 0.30, 0.15) == canonical_via_key(
            "PWR", 3.001, 3.999, 0.30, 0.15
        )

        # Arc angles are preserved (distinct 45-deg arcs at same center/radius do NOT collide)
        a1 = canonical_arc_key("TOP", "SIG1", 0.0, 0.0, 1.0, 0.0, 45.0, 0.15)
        a2 = canonical_arc_key("TOP", "SIG1", 0.0, 0.0, 1.0, 45.0, 90.0, 0.15)
        a1_wrap = canonical_arc_key("TOP", "SIG1", 0.0, 0.0, 1.0, 360.0, 405.0, 0.15)
        assert a1 != a2
        assert a1 == a1_wrap

        # Region cyclic shift & reversal invariance
        rect = [(0.0, 0.0), (2.0, 0.0), (2.0, 1.0), (0.0, 1.0)]
        rect_shifted = [(2.0, 0.0), (2.0, 1.0), (0.0, 1.0), (0.0, 0.0)]
        rect_reversed = list(reversed(rect)) + [rect[-1]]
        assert (
            canonical_region_key("TOP", "PWR", rect)
            == canonical_region_key("TOP", "PWR", rect_shifted)
            == canonical_region_key("TOP", "PWR", rect_reversed)
        )

    def test_detect_overrides_plan_writeback_gnd_guard_and_verify_readback(self, tmp_path: Path) -> None:
        baseline_board = _make_base_board()
        baseline_board["tracks"] = [
            ["TOP", "SIG_A", 0.0, 0.0, 5.0, 0.0, 0.15],
            ["TOP", "SIG_USER", 0.0, 2.0, 5.0, 2.0, 0.15],
            ["TOP", "GND", 0.0, -5.0, 5.0, -5.0, 0.30],
        ]
        baseline_board["vias"] = [
            [5.0, 0.0, 0.30, 0.15, "SIG_A", "TOP", "BOT"],
        ]

        # Simulate user manually rerouting SIG_USER in Altium Designer
        live_board = json.loads(json.dumps(baseline_board))
        live_board["tracks"] = [
            ["TOP", "SIG_A", 0.0, 0.0, 5.0, 0.0, 0.15],
            # User moved SIG_USER from y=2.0 to y=3.0 and added a vertical stub
            ["TOP", "SIG_USER", 0.0, 3.0, 5.0, 3.0, 0.15],
            ["TOP", "SIG_USER", 5.0, 3.0, 5.0, 4.0, 0.15],
            ["TOP", "GND", 0.0, -5.0, 5.0, -5.0, 0.30],
        ]

        # 1. Detect user overrides -> SIG_USER must be frozen
        overrides = detect_user_overrides(baseline_board, live_board)
        assert overrides["frozen_nets"] == ["SIG_USER"]
        assert len(overrides["user_added"]["tracks"]) == 2
        assert len(overrides["user_deleted"]["tracks"]) == 1

        # Round-trip override.json persistence
        ov_path = save_override_manifest(overrides, tmp_path / "override.json")
        assert load_override_manifest(ov_path)["frozen_nets"] == ["SIG_USER"]

        # 2. Target route attempts to update SIG_A, overwrite SIG_USER, and modify GND
        target_route = {
            "tracks": [
                {"id": "t_a", "net": "SIG_A", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [2.54, 0.0], [5.08, 2.54]]},
                {"id": "t_u", "net": "SIG_USER", "layer": "TOP", "w": 0.15, "pts": [[0.0, 2.0], [5.0, 2.0]]},
                {"id": "t_g", "net": "GND", "layer": "TOP", "w": 0.30, "pts": [[0.0, -6.0], [5.0, -6.0]]},
            ],
            "vias": [
                {"id": "v_a", "net": "SIG_A", "x": 5.08, "y": 2.54, "d": 0.30, "h": 0.15},
            ],
            "arcs": [
                {"id": "a_a", "net": "SIG_A", "layer": "TOP", "cx": 2.54, "cy": 1.0, "r": 1.0, "sa": 270.0, "ea": 315.0, "w": 0.15},
            ],
            "regions": [
                {"id": "r_a", "net": "SIG_A", "layer": "TOP", "pts": [[4.5, 2.0], [5.5, 2.0], [5.5, 3.0], [4.5, 3.0]]},
            ],
        }

        # Default plan: freezes SIG_USER and refuses GND!
        plan_default = plan_writeback(live_board, target_route, overrides=overrides)
        assert plan_default["skipped_frozen_nets"] == ["SIG_USER"]
        assert plan_default["skipped_gnd"] is True

        all_planned_nets = {
            item["net"]
            for key in (
                "add_tracks", "del_tracks",
                "add_vias", "del_vias",
                "add_arcs", "del_arcs",
                "add_regions", "del_regions",
            )
            for item in plan_default[key]
        }
        assert "SIG_USER" not in all_planned_nets
        assert "GND" not in all_planned_nets
        assert all_planned_nets == {"SIG_A"}
        assert len(plan_default["add_tracks"]) == 2
        assert len(plan_default["del_tracks"]) == 1
        assert len(plan_default["add_vias"]) == 1
        assert len(plan_default["del_vias"]) == 1
        assert len(plan_default["add_arcs"]) == 1
        assert len(plan_default["add_regions"]) == 1

        # Verify Altium absolute mil conversion: origin_mil=[1000, 2000], 2.54 mm = 100.0 mil
        t_first = next(t for t in plan_default["add_tracks"] if math.isclose(t["x1"], 0.0))
        assert math.isclose(t_first["x1_mil"], 1000.0, abs_tol=1e-3)
        assert math.isclose(t_first["y1_mil"], 2000.0, abs_tol=1e-3)
        assert math.isclose(t_first["x2_mil"], 1100.0, abs_tol=1e-3)
        assert t_first["ad_layer"] == "TopLayer"

        # With authorize_gnd=True: GND IS planned, SIG_USER STILL frozen!
        plan_gnd_ok = plan_writeback(
            live_board,
            target_route,
            overrides=overrides,
            authorize_gnd=True,
        )
        assert plan_gnd_ok["skipped_gnd"] is False
        assert plan_gnd_ok["skipped_frozen_nets"] == ["SIG_USER"]
        assert any(t["net"] == "GND" for t in plan_gnd_ok["add_tracks"])
        assert any(t["net"] == "GND" for t in plan_gnd_ok["del_tracks"])
        assert not any(t["net"] == "SIG_USER" for t in plan_gnd_ok["add_tracks"])

        # 3. Adapter guard: refuses live mutation without confirm=True, works with confirm=True
        calls: list[tuple[str, dict]] = []

        def mock_caller(tool_name: str, args: dict) -> dict:
            calls.append((tool_name, args))
            return {"ok": True}

        adapter = AltiumSyncAdapter(mock_caller)
        with pytest.raises(RuntimeError):
            adapter.apply_plan(plan_default, confirm=False)
        log = adapter.apply_plan(plan_default, confirm=True, backup_path="backup.PcbDoc")
        assert log["added"]["tracks"] == 2
        assert log["deleted"]["tracks"] == 1
        assert calls[0][0] == "pcb_save_copy_as"

        # 4. verify_readback: exact match (with reversed endpoints & tiny 0.003 mm jitter) -> diff == (0, 0)
        readback_exact = _make_base_board()
        readback_exact["tracks"] = [
            ["TOP", "SIG_A", 2.542, 0.0, 0.0, 0.0, 0.15],
            ["TOP", "SIG_A", 5.08, 2.54, 2.54, 0.0, 0.15],
        ]
        readback_exact["vias"] = [[5.08, 2.54, 0.30, 0.15, "SIG_A", "TOP", "BOT"]]
        readback_exact["arcs"] = [["TOP", "SIG_A", 2.54, 1.0, 1.0, 270.0, 315.0, 0.15]]
        readback_exact["regions"] = [
            ["TOP", "SIG_A", [[5.5, 3.0], [4.5, 3.0], [4.5, 2.0], [5.5, 2.0]], []]
        ]

        ver_ok = verify_readback(target_route, readback_exact, nets={"SIG_A"}, tol_mm=0.01)
        assert ver_ok["ok"] is True
        assert ver_ok["diff"] == (0, 0)
        assert ver_ok["missing"] == []
        assert ver_ok["extra"] == []

        # Mismatch: drop the arc and add an unexpected extra track -> diff == (1, 1)
        readback_bad = json.loads(json.dumps(readback_exact))
        readback_bad["arcs"] = []
        readback_bad["tracks"].append(["TOP", "SIG_A", 10.0, 10.0, 12.0, 10.0, 0.15])

        ver_bad = verify_readback(target_route, readback_bad, nets={"SIG_A"}, tol_mm=0.01)
        assert ver_bad["ok"] is False
        assert ver_bad["diff"] == (1, 1)
        assert len(ver_bad["missing"]) == 1 and ver_bad["missing"][0]["kind"] == "arc"
        assert len(ver_bad["extra"]) == 1 and ver_bad["extra"][0]["kind"] == "track"

    def test_incremental_replace_nets_and_bin_edge_readback(self) -> None:
        live_board = _make_base_board()
        live_board["tracks"] = [
            ["TOP", "NET_1", 0.0, 0.0, 4.0, 0.0, 0.15],
            ["TOP", "NET_KEEP", 0.0, 5.0, 4.0, 5.0, 0.15],
        ]
        # Incremental single-net edit: only replaces NET_1; NET_KEEP must not be deleted
        inc_route = {
            "replace_nets": ["NET_1"],
            "tracks": [
                {"id": "t1", "net": "NET_1", "layer": "TOP", "w": 0.15, "pts": [[0.0, 0.0], [1.004, 0.0], [4.0, 0.0]]}
            ],
            "vias": [],
        }
        plan = plan_writeback(live_board, inc_route)
        assert all(t["net"] == "NET_1" for t in plan["add_tracks"])
        assert all(t["net"] == "NET_1" for t in plan["del_tracks"])

        # Bin-edge jitter: 1.004 vs 1.006 straddles 0.01 mm quantization boundary (diff = 0.002 <= 0.01)
        readback_jitter = _make_base_board()
        readback_jitter["tracks"] = [
            ["TOP", "NET_1", 0.0, 0.0, 1.006, 0.0, 0.15],
            ["TOP", "NET_1", 1.006, 0.0, 4.0, 0.0, 0.15],
        ]
        ver = verify_readback(inc_route, readback_jitter, nets={"NET_1"}, tol_mm=0.01)
        assert ver["ok"] is True
        assert ver["diff"] == (0, 0)


# ===========================================================================
# 5. Pretzel ('ma-hua') short-span branch tortuosity & 3D B2B pad mating
# ===========================================================================


class TestPretzelAndB2BMate:
    def test_detour_audit_catches_short_pretzel_branch_and_ignores_collinear_splits(self) -> None:
        board = _make_base_board(
            comps={
                "U1": {
                    "pkg": "QFN",
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "vrot": 0.0,
                    "pads": [
                        _make_pad("1", "VDD_3V3A", 0.0, 0.0),
                        _make_pad("2", "VDD_3V3A", 4.0, 0.0),
                        _make_pad("3", "CLEAN_45", 0.0, 5.0),
                        _make_pad("4", "CLEAN_45", 4.0, 6.0),
                    ],
                }
            }
        )
        # VDD_3V3A: only 4.0 mm pad-to-pad (extra < 6.0 mm, shallow legs < 2.0 mm -> slips past
        # pure DETOUR_RATIO and U_TURN), yet weaves an S-curve pretzel with >=2 reversals & >225 deg turn.
        # CLEAN_45: clean 45-deg Z-jog split into 8 collinear sub-segments by EDA intersection splitting.
        route = {
            "tracks": [
                {
                    "id": "t_pretzel",
                    "net": "VDD_3V3A",
                    "layer": "L3",
                    "w": 0.20,
                    "pts": [
                        [0.0, 0.0],
                        [0.8, 0.8],
                        [1.4, 0.8],
                        [2.0, -0.6],
                        [2.6, -0.6],
                        [3.3, 0.7],
                        [4.0, 0.0],
                    ],
                },
                {"id": "c1", "net": "CLEAN_45", "layer": "TOP", "w": 0.15, "pts": [[0.0, 5.0], [0.5, 5.0], [1.0, 5.0], [1.5, 5.0]]},
                {"id": "c2", "net": "CLEAN_45", "layer": "TOP", "w": 0.15, "pts": [[1.5, 5.0], [2.0, 5.5], [2.5, 6.0]]},
                {"id": "c3", "net": "CLEAN_45", "layer": "TOP", "w": 0.15, "pts": [[2.5, 6.0], [3.2, 6.0], [4.0, 6.0]]},
            ],
            "vias": [],
            "arcs": [],
            "regions": [],
        }
        rep = scan_detour_audit(board, route)
        assert rep["ok"] is False
        flagged_by_net = {r["net"]: r for r in rep["flagged"]}
        assert "VDD_3V3A" in flagged_by_net
        assert "PRETZEL" in flagged_by_net["VDD_3V3A"]["reasons"]
        assert len(flagged_by_net["VDD_3V3A"]["pretzels"]) == 1
        assert "CLEAN_45" not in flagged_by_net

    def test_b2b_mate_passes_aligned_dual_headers_and_catches_y_mirror_short(self) -> None:
        # Build a 2-connector dual-row B2B pair (8 pins each, 0.40 mm pitch along Y, rows at +-1.60 mm on base
        # receptacle vs +-1.30 mm on mate plug — realistic 0.30 mm radial pad offset!)
        pin_nets_c1 = ["SIG_1", "SIG_2", "GND", "VDD_5V_IN", "VDD_5V_IN", "GND", "USB_DP", "USB_DM"]
        pin_nets_c2 = ["ETH_TXP", "ETH_TXN", "GND", "+3V3_CORE", "GND", "ETH_MDIO", "CAN1_TX", "CAN1_RX"]

        def _dual_row_pads(nets: list[str], cx: float, cy: float, half_row: float, *, mirror_y: bool = False) -> list[dict]:
            pads = []
            for idx, net in enumerate(nets, 1):
                row_idx = (idx - 1) // 2
                side = -1.0 if (idx % 2 == 1) else 1.0
                py_off = (-0.6 + row_idx * 0.4) * (-1.0 if mirror_y else 1.0)
                pads.append(_make_pad(str(idx), net, cx + side * half_row, cy + py_off, w=0.6, h=0.22))
            return pads

        base_ok = _make_base_board(
            comps={
                "CN1": {"pkg": "B2B_8P_REC", "side": "TOP", "x": 15.0, "y": 0.0, "rot": 90.0, "mirror": False, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c1, 15.0, 0.0, 1.60)},
                "CN2": {"pkg": "B2B_8P_REC", "side": "TOP", "x": -15.0, "y": 0.0, "rot": 90.0, "mirror": False, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c2, -15.0, 0.0, 1.60)},
            }
        )
        # Mate board has shifted origin (+5, +10), bottom plugs with narrower 1.30 mm row half-span, TOP-up mount
        mate_board = _make_base_board(
            comps={
                "CN3": {"pkg": "B2B_8P_PLUG", "side": "BOT", "x": 20.0, "y": 10.0, "rot": 90.0, "mirror": True, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c1, 20.0, 10.0, 1.30)},
                "CN2": {"pkg": "B2B_8P_PLUG", "side": "BOT", "x": -10.0, "y": 10.0, "rot": 90.0, "mirror": True, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c2, -10.0, 10.0, 1.30)},
            }
        )

        res_ok = check_b2b_mate(base_ok, mate_board, [("CN1", "CN3"), ("CN2", "CN2")], mount="top-to-bottom")
        assert res_ok["ok"] is True
        assert res_ok["total_pins_checked"] == 16
        assert res_ok["max_pitch_err_mm"] < 0.001
        assert res_ok["violation_count"] == 0

        # Now simulate stale Y-mirrored footprint on base CN1/CN2 (exact 5V<->GND dead-short bug!)
        base_mirrored = _make_base_board(
            comps={
                "CN1": {"pkg": "B2B_8P_REC_OLD", "side": "TOP", "x": 15.0, "y": 0.0, "rot": 90.0, "mirror": False, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c1, 15.0, 0.0, 1.60, mirror_y=True)},
                "CN2": {"pkg": "B2B_8P_REC_OLD", "side": "TOP", "x": -15.0, "y": 0.0, "rot": 90.0, "mirror": False, "vrot": 0.0, "pads": _dual_row_pads(pin_nets_c2, -15.0, 0.0, 1.60, mirror_y=True)},
            }
        )
        res_bad = check_b2b_mate(base_mirrored, mate_board, [("CN1", "CN3"), ("CN2", "CN2")], mount="top-to-bottom")
        assert res_bad["ok"] is False
        kinds = {v["kind"] for v in res_bad["violations"]}
        assert "GND_SHORT_MISMATCH" in kinds
