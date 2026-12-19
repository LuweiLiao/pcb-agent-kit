"""Regression unit tests for R003 pcbtwin fixes (A1, A2, A3, A4)."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from pcbtwin.checks.clearance import check_clearance
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import _is_power_or_gnd, check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects, scan_detour_audit
from pcbtwin.core import easyeda, route_check

_KIT_ROOT = Path(__file__).resolve().parents[1]
_RAW_OSHWHUB = (
    Path(os.environ["PCBTWIN_OSHWHUB_DIR"])
    if os.environ.get("PCBTWIN_OSHWHUB_DIR")
    else Path(__file__).resolve().parents[3] / "raw_oshwhub"
)


def _line(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def _rect_ring(x0: float, y0: float, x1: float, y1: float) -> list:
    return [x0, y0, "L", x1, y0, x1, y1, x0, y1, x0, y0]


def _smd_pad(pin: str, net: str, ax: float, ay: float, w: float, h: float, *, layer: str = "TOP", shape: str = "rect") -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "hole": 0.0,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": shape,
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _empty_board(layers: list[str] | None = None) -> dict:
    return {
        "layers": layers or ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30, -30], [30, -30], [30, 30], [-30, 30]],
        "comps": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


# ===========================================================================
# A1: EasyEDA Pro thermal-relief spokes (fill=False, strokeWidth>0)
# ===========================================================================


def test_a1_thermal_relief_spokes_connect_gnd_and_handle_arcs_and_zero_width(tmp_path: Path) -> None:
    # Board outline 0..1000 mil -> center (500, 500) mil = (12.7, 12.7) mm
    # Solid GND pour at 10*mil scale covers x=600..900, y=200..800 mil (i.e. 60..90, 20..80)
    # GND pad sits isolated inside a 100-mil clearance cutout around (500, 500) mil,
    # connected to the solid copper solely via a fill=False, strokeWidth=1 spoke!
    pcb_doc = [
        _line("DOCHEAD", "dh_pcb", 1, {"docType": "PCB", "uuid": "pcb_spoke"}),
        _line("META", "meta_pcb", 2, {"title": "SpokeTest"}),
        _line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _line("LAYER", '["LAYER",15]', 4, {"layerId": 15, "layerType": "SIGNAL", "layerName": "In1", "use": True}),
        _line("LAYER", '["LAYER",2]', 5, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True}),
        _line("POLY", "bo", 6, {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": _rect_ring(0, 0, 1000, 1000)}),
        # Pad 1 (anchor via directly into solid pour at x=750, y=500 mil) and Pad 2 (isolated at x=500, y=500 mil)
        _line("FOOTPRINT", "dummy", 7, {}),
        _line("COMPONENT", "c1", 8, {"layerId": 1, "x": 500.0, "y": 500.0, "angle": 0.0}),
        _line("ATTR", "a1d", 9, {"parentId": "c1", "key": "Designator", "value": "U1"}),
        _line("ATTR", "a1f", 10, {"parentId": "c1", "key": "Footprint", "value": "fp_2p"}),
        _line("PAD_NET", "pn1", 11, {"componentId": "c1", "padNum": "1", "netName": "GND"}),
        _line("PAD_NET", "pn2", 12, {"componentId": "c1", "padNum": "2", "netName": "GND"}),
        _line(
            "POUR",
            "p1",
            13,
            {
                "layerId": 1,
                "netName": "GND",
                "pourType": {"pourType": "SOLID", "fineness": 8},
                "path": [_rect_ring(400, 200, 900, 800)],
            },
        ),
        _line(
            "POURED",
            '["POURED","p1"]',
            14,
            {
                "pourFill": [
                    {
                        "id": "solid0",
                        "fill": True,
                        "strokeWidth": 0,
                        "path": [_rect_ring(60, 20, 90, 80)],
                    },
                    {
                        "id": "spoke_ok",
                        "fill": False,
                        "strokeWidth": 1,
                        "path": [[50, 50, "L", 62, 50]],
                    },
                    {
                        "id": "spoke_zero",
                        "fill": False,
                        "strokeWidth": 0,
                        "path": [[50, 50, "L", 62, 52]],
                    },
                    {
                        "id": "spoke_arc",
                        "fill": False,
                        "strokeWidth": 1.25,
                        "path": [[65, 30, "ARC", 90, 70, 35]],
                    },
                ]
            },
        ),
        # Spoke-only pour (1*mil scale) to confirm scale fallback
        _line(
            "POUR",
            "p2",
            15,
            {
                "layerId": 15,
                "netName": "GND",
                "pourType": "SOLID",
                "path": [_rect_ring(100, 100, 200, 200)],
            },
        ),
        _line(
            "POURED",
            '["POURED","p2"]',
            16,
            {
                "pourFill": [
                    {
                        "id": "ring_spoke",
                        "fill": False,
                        "strokeWidth": 10,
                        "path": [["CIRCLE", 150, 150, 20]],
                    }
                ]
            },
        ),
    ]
    fp_doc = [
        _line("DOCHEAD", "dh_fp", 1, {"docType": "FOOTPRINT", "uuid": "fp_2p"}),
        _line("META", "meta_fp", 2, {"title": "FP_2P"}),
        _line(
            "PAD",
            "fp1",
            3,
            {
                "layerId": 1,
                "num": "1",
                "centerX": 250.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 40.0, "height": 40.0},
            },
        ),
        _line(
            "PAD",
            "fp2",
            4,
            {
                "layerId": 1,
                "num": "2",
                "centerX": 0.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 40.0, "height": 40.0},
            },
        ),
    ]
    epro2 = tmp_path / "spoke_test.epro2"
    with zipfile.ZipFile(epro2, "w") as zf:
        zf.writestr("proj.epru", "\n".join(fp_doc + pcb_doc) + "\n")

    board = easyeda.build(epro2)
    # 1 linear spoke + sampled arc segments (>1) + 24 circle ring segments; zero-width ignored
    assert board["stats"]["thermal_spokes_decoded"] >= 1 + 2 + 24
    # Spoke width on 10*mil pour: 1 * 10 * 0.0254 = 0.254 mm
    top_spokes = [t for t in board["tracks"] if t[0] == "TOP" and abs(t[6] - 0.254) < 1e-4]
    assert len(top_spokes) == 1
    assert abs(top_spokes[0][2] - 0.0) < 1e-3
    assert abs(top_spokes[0][4] - 120.0 * easyeda.MIL) < 1e-3
    # Arc spoke width: 1.25 * 10 * 0.0254 = 0.3175 mm
    arc_spokes = [t for t in board["tracks"] if t[0] == "TOP" and abs(t[6] - 0.3175) < 1e-4]
    assert len(arc_spokes) >= 2
    # Spoke-only circle pour on L2 (10*mil default): 24 closed edges
    l2_spokes = [t for t in board["tracks"] if t[0] == "L2"]
    assert len(l2_spokes) == 24
    # Connectivity: U1.2 reaches solid pour via decoded thermal spoke -> 0 GND rats!
    ck = route_check.check(board, None)
    assert len(ck["rats_gnd"]) == 0
    assert len(ck["rats"]) == 0


@pytest.mark.skipif(not _RAW_OSHWHUB.exists(), reason="raw_oshwhub fixtures unavailable")
def test_a1_oshwhub_glob_thermal_spokes_smoke() -> None:
    files = sorted(_RAW_OSHWHUB.glob("*.epro2"))
    if not files:
        pytest.skip("no .epro2 files present")
    decoded_total = 0
    for fpath in files:
        board = easyeda.build(fpath, pcb_index=0)
        assert "thermal_spokes_decoded" in board["stats"]
        decoded_total += int(board["stats"]["thermal_spokes_decoded"])
        # Every decoded spoke track has positive width and valid layer
        for t in board["tracks"]:
            assert t[0] in board["layers"]
            assert float(t[6]) > 0.0
    assert decoded_total > 0


# ===========================================================================
# A2: Non-POFV SMD VIA_IN_PAD_NON_POFV gating & exemptions
# ===========================================================================


def test_a2_via_in_pad_non_pofv_detection_and_exemptions(tmp_path: Path) -> None:
    board = _empty_board()
    board["comps"] = {
        "C1": {"pkg": "C0402", "x": 0.0, "y": 0.0, "pads": [_smd_pad("1", "GND", -0.5, 0.0, 0.79, 0.54), _smd_pad("2", "VCC", 0.5, 0.0, 0.79, 0.54)]},
        "C9": {"pkg": "C0603_ALT", "x": 5.0, "y": 0.0, "pads": [_smd_pad("2", "VCC", 5.0, 0.0, 0.80, 0.90)]},
        "U1": {"pkg": "QFN-48_L7.0-W7.0-P0.50-EP4.0", "x": -10.0, "y": 0.0, "pads": [_smd_pad("49", "GND", -10.0, 0.0, 4.0, 4.0), _smd_pad("12", "SIG_A", -13.0, 0.0, 0.55, 0.55)]},
        "U2": {"pkg": "HVSON-8_L3.0-W3.0-P0.65-BL-EP", "x": -10.0, "y": 10.0, "pads": [_smd_pad("9", "GND", -10.0, 10.0, 2.4, 1.6)]},
        "U3": {"pkg": "QFN20_3X3", "x": 0.0, "y": 10.0, "pads": [_smd_pad("0", "GND", 0.0, 10.0, 1.6, 1.6)]},
        "U4": {"pkg": "TFBGA-64_L5.0-W5.0", "x": 10.0, "y": 10.0, "pads": [_smd_pad("A1", "SIG_B", 10.0, 10.0, 0.35, 0.35, shape="circle")]},
        "J1": {"pkg": "USB-C-SMD_16P", "x": 10.0, "y": 0.0, "pads": [_smd_pad("0", "GND", 10.0, 0.0, 1.0, 1.64)]},
        "_FREE_PADS": {"pkg": "FREE_PADS", "x": 0.0, "y": 0.0, "pads": [_smd_pad("TP1", "SIG_T", 15.0, 0.0, 0.90, 0.90, shape="circle")]},
    }
    board["vias"] = [
        {"id": "v_c1", "net": "VCC", "x": 0.5, "y": 0.0, "d": 0.40, "h": 0.20},          # MUST FLAG
        {"id": "v_c9", "net": "VCC", "x": 5.0, "y": 0.0, "d": 0.45, "h": 0.20},          # MUST FLAG
        {"id": "v_u1_sig", "net": "SIG_A", "x": -13.0, "y": 0.0, "d": 0.35, "h": 0.15},  # MUST FLAG
        {"id": "v_u1_ep", "net": "GND", "x": -10.5, "y": 0.5, "d": 0.45, "h": 0.20},    # EXEMPT (large EP)
        {"id": "v_u2_ep", "net": "GND", "x": -10.0, "y": 10.0, "d": 0.45, "h": 0.20},   # EXEMPT (HVSON-8 EP)
        {"id": "v_u3_ep", "net": "GND", "x": 0.0, "y": 10.0, "d": 0.40, "h": 0.20},     # EXEMPT (QFN20 pin 0 EP)
        {"id": "v_bga", "net": "SIG_B", "x": 10.0, "y": 10.0, "d": 0.30, "h": 0.15},    # EXEMPT (TFBGA)
        {"id": "v_usb_sh", "net": "GND", "x": 10.0, "y": 0.0, "d": 0.45, "h": 0.20},    # EXEMPT (USB shield pin 0)
        {"id": "v_tp", "net": "SIG_T", "x": 15.0, "y": 0.0, "d": 0.45, "h": 0.20},      # EXEMPT (bare TP1)
    ]
    res = scan_craft_defects(board, None, skip_nets=set())
    vips = [f for f in res["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"]
    assert len(vips) == 3
    flagged_pads = {tuple(f["ids"])[1] for f in vips}
    assert flagged_pads == {"C1.2", "C9.2", "U1.12"}
    assert all(f["severity"] == "HIGH" for f in vips)
    assert res["defect_total"] == 3

    # Partial pad exemption
    res_part = scan_craft_defects(board, None, skip_nets=set(), pofv_pads={"C1.2", "U1.12"})
    vips_part = [f for f in res_part["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"]
    assert [tuple(f["ids"])[1] for f in vips_part] == ["C9.2"]

    # Full POFV opt-in via CLI
    bpath = tmp_path / "vip.json"
    bpath.write_text(json.dumps(board), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pcbtwin", "audit", str(bpath), "--skip-nets", "--allow-pofv"],
        cwd=str(_KIT_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["total"] == 0
    assert out["defect_total"] == 0


# ===========================================================================
# A3: diff-check (auto-pairing, Type-C same-face, stub precision, bulge, vias)
#     & detour-audit Type-C A/B short-bridge handling
# ===========================================================================


def test_a3_auto_detect_diff_pairs_patterns_and_exclusions() -> None:
    nets = [
        "D+", "D-",
        "SER_D+", "SER_D-",
        "USB_DP", "USB_DM",
        "PC_USB_DP", "PC_USB_DN",
        "USB_DP1", "USB_DN1",
        "USB_RXP1", "USB_RXN1",
        "TX1_P", "TX1_N",
        "CANH", "CANL",
        "HDMI_TX0P", "HDMI_TX0N",
        "BDP", "BDM",
        # Must NOT auto-pair:
        "XTAL_P", "XTAL_N",
        "XTAL_32K_P", "XTAL_32K_N",
        "IA", "IA+",
        "TX_RX", "RX_TX",
    ]
    pairs = set(auto_detect_diff_pairs(nets))
    expected = {
        ("D+", "D-"),
        ("SER_D+", "SER_D-"),
        ("USB_DP", "USB_DM"),
        ("PC_USB_DP", "PC_USB_DN"),
        ("USB_DP1", "USB_DN1"),
        ("USB_RXP1", "USB_RXN1"),
        ("TX1_P", "TX1_N"),
        ("CANH", "CANL"),
        ("HDMI_TX0P", "HDMI_TX0N"),
        ("BDP", "BDM"),
    }
    assert pairs == expected


def test_a3_diff_check_typec_cross_face_stub_precision_decoupling_and_vias(tmp_path: Path) -> None:
    board = _empty_board()
    board["comps"] = {
        "J1": {
            "pkg": "USB-C-16P",
            "x": -10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("A6", "D+", -10.0, 0.5, 0.3, 1.2),
                _smd_pad("B6", "D+", -11.0, 0.5, 0.3, 1.2),
                _smd_pad("A7", "D-", -10.0, -0.5, 0.3, 1.2),
                _smd_pad("B7", "D-", -11.0, -0.5, 0.3, 1.2),
            ],
        },
        "U1": {
            "pkg": "IC",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "D+", 10.0, 0.5, 0.3, 0.8),
                _smd_pad("2", "D-", 10.0, -0.5, 0.3, 0.8),
            ],
        },
    }
    # Cross-face launch trap: D+ launches from A6 (-10, 0.5) to U1.1 (10, 0.5) [len=20.0]
    # while D- launches from B7 (-11, -0.5) to U1.2 (10, -0.5) [len=21.0]
    # Plus D+ has a localized outer bulge on L3 and 1 extra via!
    # Wait: make D+ length 21.0 via a 1.0-mm bulge? Better: A6->RX=21.0, B6->RX=22.0; B7->RX=21.0, A7->RX=22.0
    board["tracks"] = [
        # D+ A6<->B6 bridge
        ["TOP", "D+", -11.0, 0.5, -10.0, 0.5, 0.15],
        # D+ launches at A6 (-10, 0.5) with localized bulge going up to y=2.0 on L3 (length +1.0 total? exact bulge!)
        ["TOP", "D+", -10.0, 0.5, -9.0, 0.5, 0.15],
        ["L3", "D+", -9.0, 0.5, -2.0, 0.5, 0.15],
        ["L3", "D+", -2.0, 0.5, -2.0, 1.9, 0.15],   # +1.4 up (bulge!)
        ["L3", "D+", -2.0, 1.9, 2.0, 1.9, 0.15],
        ["L3", "D+", 2.0, 1.9, 2.0, 0.5, 0.15],     # +1.4 down -> extra = 2.8 mm, total A6->RX = 22.8 mm
        ["L3", "D+", 2.0, 0.5, 9.0, 0.5, 0.15],
        ["TOP", "D+", 9.0, 0.5, 10.0, 0.5, 0.15],
        # D- B7<->A7 bridge
        ["TOP", "D-", -11.0, -0.5, -10.0, -0.5, 0.15],
        # D- launches at B7 (-11, -0.5), routed tightly parallel to D+ (y=0.15 -> edge gap 0.20 mm)
        # with an explicit 0.020 mm pad-entry stub to ensure it is NOT dropped!
        # B7->RX = 0.65 + 20.0 + 0.65 + 0.98 + 0.02 = 22.30 mm; add +0.50 via left step to hit 22.80 mm
        ["TOP", "D-", -11.0, -0.5, -11.0, 0.15, 0.15],
        ["L3", "D-", -11.0, 0.15, 9.0, 0.15, 0.15],
        ["L3", "D-", 9.0, 0.15, 9.0, -0.5, 0.15],
        ["TOP", "D-", 9.0, -0.5, 9.98, -0.5, 0.15],
        ["TOP", "D-", 9.98, -0.5, 10.0, -0.5, 0.15],
    ]
    board["vias"] = [
        {"id": "vp1", "net": "D+", "x": -9.0, "y": 0.5, "d": 0.4, "h": 0.2},
        {"id": "vp2", "net": "D+", "x": 9.0, "y": 0.5, "d": 0.4, "h": 0.2},
        {"id": "vp_extra", "net": "D+", "x": 5.0, "y": 0.5, "d": 0.4, "h": 0.2},
        {"id": "vn1", "net": "D-", "x": -11.0, "y": 0.15, "d": 0.4, "h": 0.2},
        {"id": "vn2", "net": "D-", "x": 9.0, "y": -0.5, "d": 0.4, "h": 0.2},
    ]

    rep = check_diff_pairs(board, None)
    assert rep["ok"] is False
    assert rep["pair_count"] == 1
    pr = rep["pairs"][0]
    assert pr["is_typec_dual_face"] is True
    tc = pr["typec"]
    assert tc["cross_face_launch"] is True
    assert tc["launch_p"] == "A6" and tc["launch_n"] == "B7"
    # D- path from B7: 0.65 + 20.0 + 0.65 + 0.98 + 0.02 = 22.3000 mm exact!
    assert abs(tc["len_b7_mm"] - 22.3) < 1e-3
    assert abs(tc["len_a7_mm"] - 23.3) < 1e-3
    assert abs(tc["len_a6_mm"] - 22.8) < 1e-3
    assert abs(tc["len_b6_mm"] - 23.8) < 1e-3
    assert abs(tc["skew_a6_a7_mm"] - (-0.5)) < 1e-3 or abs(tc["skew_b6_b7_mm"] - 1.5) < 1e-3
    assert abs(tc["skew_b6_b7_mm"] - 1.5) < 1e-3
    kinds = {f["kind"] for f in rep["findings"]}
    assert {"CROSS_FACE_USB_LAUNCH", "DIFF_SKEW", "DIFF_DECOUPLED", "DIFF_VIA_ASYMMETRY"} <= kinds

    # CLI smoke test
    bpath = tmp_path / "diff.json"
    bpath.write_text(json.dumps(board), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "pcbtwin", "diff-check", str(bpath)],
        cwd=str(_KIT_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    cli_out = json.loads(proc.stdout.strip())
    assert cli_out["pair_count"] == 1
    assert cli_out["summary"]["CROSS_FACE_USB_LAUNCH"] == 1


def test_a3_detour_audit_exempts_compact_typec_bridge_but_flags_real_detour() -> None:
    board = _empty_board()
    board["comps"] = {
        "J1": {
            "pkg": "USB-C-16P",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _smd_pad("A6", "DP_OK", 0.0, 0.0, 0.3, 1.2),
                _smd_pad("B6", "DP_OK", 1.2, 0.0, 0.3, 1.2),
                _smd_pad("A7", "DN_BAD", 0.0, -5.0, 0.3, 1.2),
                _smd_pad("B7", "DN_BAD", 1.2, -5.0, 0.3, 1.2),
            ],
        },
        "U1": {
            "pkg": "IC",
            "x": 8.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "DP_OK", 8.0, 0.0, 0.3, 0.8),
                _smd_pad("2", "DN_BAD", 8.0, -5.0, 0.3, 0.8),
            ],
        },
    }
    board["tracks"] = [
        # DP_OK: compact A6/B6 loop on TOP (4.4 mm) -> via -> clean L3 trunk (9.6 mm) -> total 14.0 vs MST 8.0 (1.75x, extra 6.0)
        # Compact bridge stub = 4.4 mm (<= 5.5 mm), u_turns=0, pretzels=0, trunk = 9.6 / 6.8 = 1.412x < 1.65 -> EXEMPT!
        ["TOP", "DP_OK", 0.0, 0.0, 0.0, 1.6, 0.15],
        ["TOP", "DP_OK", 0.0, 1.6, 1.2, 1.6, 0.15],
        ["TOP", "DP_OK", 1.2, 1.6, 1.2, 0.0, 0.15],
        ["L3", "DP_OK", 1.2, 0.0, 4.0, 0.0, 0.15],
        ["L3", "DP_OK", 4.0, 0.0, 4.0, 1.4, 0.15],
        ["L3", "DP_OK", 4.0, 1.4, 8.0, 1.4, 0.15],
        ["L3", "DP_OK", 8.0, 1.4, 8.0, 0.0, 0.15],
        # DN_BAD: compact bridge + huge extra 14-mm detour bulge -> MUST STAY FLAGGED!
        ["TOP", "DN_BAD", 0.0, -5.0, 0.0, -3.5, 0.15],
        ["TOP", "DN_BAD", 0.0, -3.5, 1.2, -3.5, 0.15],
        ["TOP", "DN_BAD", 1.2, -3.5, 1.2, -5.0, 0.15],
        ["L3", "DN_BAD", 1.2, -5.0, 1.2, -12.0, 0.15],
        ["L3", "DN_BAD", 1.2, -12.0, 8.0, -12.0, 0.15],
        ["L3", "DN_BAD", 8.0, -12.0, 8.0, -5.0, 0.15],
    ]
    board["vias"] = [
        {"id": "vp1", "net": "DP_OK", "x": 1.2, "y": 0.0, "d": 0.4, "h": 0.2},
        {"id": "vp2", "net": "DP_OK", "x": 8.0, "y": 0.0, "d": 0.4, "h": 0.2},
        {"id": "vn1", "net": "DN_BAD", "x": 1.2, "y": -5.0, "d": 0.4, "h": 0.2},
        {"id": "vn2", "net": "DN_BAD", "x": 8.0, "y": -5.0, "d": 0.4, "h": 0.2},
    ]
    # Wait: total DP_OK = 4.4 (bridge) + 2.8 + 1.4 + 4.0 + 1.4 = 14.0 mm, MST = 8.0 mm, ratio = 1.75, extra = 6.0
    # Trunk = 9.6 / 6.8 = 1.412 < 1.65 -> exempt!
    rep = scan_detour_audit(board, None)
    by_net = {r["net"]: r for r in rep["nets"]}
    assert by_net["DP_OK"]["typec_ab_bridge"] is True
    assert by_net["DP_OK"]["typec_ab_bridge_exempt"] is True
    assert by_net["DP_OK"]["flagged"] is False
    assert by_net["DN_BAD"]["flagged"] is True


# ===========================================================================
# A4: fab_dfm suffixed power/ground net regex
# ===========================================================================


def test_a4_fab_dfm_suffixed_power_gnd_nets_and_loop_classification() -> None:
    for pwr in (
        "GND", "PGND", "AGND", "PGND_PWR", "AGND_ADC",
        "VCC", "VCC_5V", "VDD", "VDD_SPI", "VDD_3V3",
        "VSS", "VSS_ANA", "VBUS", "VBUS_IN",
        "AVCC_3V3", "AVDD_1V8", "DVDD_1V2",
    ):
        assert _is_power_or_gnd(pwr, set()) is True, f"{pwr} should be classified as power/gnd"

    for sig in ("SPICLK", "GPIO10", "USB_DP", "VBUS_EN", "VBUS_MON_D", "VDD_EN", "VCC_SENSE"):
        assert _is_power_or_gnd(sig, set()) is False, f"{sig} should remain a signal net"

    board = _empty_board()
    board["tracks"] = [
        # Closed single-layer loop on VDD_SPI -> MUST be ignored as power loop
        ["TOP", "VDD_SPI", 0.0, 0.0, 4.0, 0.0, 0.3],
        ["TOP", "VDD_SPI", 4.0, 0.0, 4.0, 4.0, 0.3],
        ["TOP", "VDD_SPI", 4.0, 4.0, 0.0, 4.0, 0.3],
        ["TOP", "VDD_SPI", 0.0, 4.0, 0.0, 0.0, 0.3],
        # Closed single-layer loop on SIG_LOOP -> MUST still be flagged!
        ["L3", "SIG_LOOP", 10.0, 0.0, 14.0, 0.0, 0.15],
        ["L3", "SIG_LOOP", 14.0, 0.0, 14.0, 4.0, 0.15],
        ["L3", "SIG_LOOP", 14.0, 4.0, 10.0, 4.0, 0.15],
        ["L3", "SIG_LOOP", 10.0, 4.0, 10.0, 0.0, 0.15],
    ]
    res = check_fab_dfm(board, None)
    loops = [v for v in res["violations"] if v["type"] == "REDUNDANT_TRACE_LOOP"]
    assert len(loops) == 1
    assert loops[0]["net"] == "SIG_LOOP"


def test_a3_diff_check_masks_discrete_passive_endpoint_breakout_but_flags_mid_trunk_bulge() -> None:
    """Discrete 0603 AC-cap endpoints (1.53 mm apart) must not false-trigger DIFF_DECOUPLED,
    while a mid-trunk balloon excursion still triggers DIFF_DECOUPLED."""
    board = _empty_board()
    board["comps"] = {
        "J1": {
            "pkg": "CONN",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "TX1_P", 0.0, 0.25, 0.3, 0.8),
                _smd_pad("2", "TX1_N", 0.0, -0.25, 0.3, 0.8),
            ],
        },
        "C1": {"pkg": "C0603", "x": 12.0, "y": 0.80, "pads": [_smd_pad("1", "TX1_P", 12.0, 0.80, 0.8, 0.9)]},
        "C2": {"pkg": "C0603", "x": 12.0, "y": -0.80, "pads": [_smd_pad("1", "TX1_N", 12.0, -0.80, 0.8, 0.9)]},
    }
    # Clean tightly coupled trunk (center sep 0.35 mm -> edge gap 0.15 mm) with short breakout to C1/C2 (1.60 mm apart)
    board["tracks"] = [
        ["TOP", "TX1_P", 0.0, 0.25, 1.0, 0.175, 0.20],
        ["TOP", "TX1_P", 1.0, 0.175, 10.8, 0.175, 0.20],
        ["TOP", "TX1_P", 10.8, 0.175, 12.0, 0.80, 0.20],
        ["TOP", "TX1_N", 0.0, -0.25, 1.0, -0.175, 0.20],
        ["TOP", "TX1_N", 1.0, -0.175, 10.8, -0.175, 0.20],
        ["TOP", "TX1_N", 10.8, -0.175, 12.0, -0.80, 0.20],
    ]
    clean_rep = check_diff_pairs(board, None)
    assert clean_rep["ok"] is True
    assert clean_rep["finding_count"] == 0

    # Now add a real mid-trunk balloon bulge at x=4..7 (y=+1.4 mm -> edge gap > 1.3 mm)
    board["tracks"] = [
        ["TOP", "TX1_P", 0.0, 0.25, 1.0, 0.175, 0.20],
        ["TOP", "TX1_P", 1.0, 0.175, 4.0, 0.175, 0.20],
        ["TOP", "TX1_P", 4.0, 0.175, 4.0, 1.40, 0.20],
        ["TOP", "TX1_P", 4.0, 1.40, 7.0, 1.40, 0.20],
        ["TOP", "TX1_P", 7.0, 1.40, 7.0, 0.175, 0.20],
        ["TOP", "TX1_P", 7.0, 0.175, 10.8, 0.175, 0.20],
        ["TOP", "TX1_P", 10.8, 0.175, 12.0, 0.80, 0.20],
        ["TOP", "TX1_N", 0.0, -0.25, 1.0, -0.175, 0.20],
        ["TOP", "TX1_N", 1.0, -0.175, 10.8, -0.175, 0.20],
        ["TOP", "TX1_N", 10.8, -0.175, 12.0, -0.80, 0.20],
    ]
    bad_rep = check_diff_pairs(board, None)
    assert bad_rep["ok"] is False
    assert "DIFF_DECOUPLED" in {f["kind"] for f in bad_rep["findings"]}

