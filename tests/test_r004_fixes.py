"""Regression unit tests for R004 pcbtwin fixes (A1-A6)."""
from __future__ import annotations

import json
import math
import zipfile
from pathlib import Path

from pcbtwin.checks._geom import effective_pad_geoms, is_power_or_gnd_net
from pcbtwin.checks.clearance import check_clearance
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import _DEFAULT_POWER_GND_RE, _is_power_or_gnd, check_fab_dfm
from pcbtwin.checks.net_audit import (
    _POWER_NET_RE,
    _detect_pretzel_branches,
    _is_power_net_name,
    scan_detour_audit,
)
from pcbtwin.core import easyeda, route_check
from pcbtwin.craft._geom import extract_pads


def _line(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def _rect_ring(x0: float, y0: float, x1: float, y1: float) -> list:
    return [x0, y0, "L", x1, y0, x1, y1, x0, y1, x0, y0]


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
        "outline": [[-40, -40], [40, -40], [40, 40], [-40, 40]],
        "comps": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


# ===========================================================================
# A1: Native POLYGON pad parsing (footprint-local coords) & geometry checks
# ===========================================================================


def test_a1_polygon_pad_uses_canvas_origin_and_supports_rotation_and_mirror(tmp_path: Path) -> None:
    # Build a synthetic T-shaped pad in footprint-local coords with non-zero CANVAS origin (10, 20) mil.
    # Shifted by CANVAS origin (10, 20), local shape is:
    #   vertical stem: x in [0, 40], y in [-40, 40]
    #   narrow tongue: x in [40, 100], y in [-10, 10]
    # Concave empty notches sit at x in [45, 95], y in [15, 38] and [-38, -15] (INSIDE bbox!).
    # Pad centerX/centerY is intentionally asymmetric (30, 20) to prove we subtract CANVAS origin, not pad center.
    ox_mil, oy_mil = 10.0, 20.0
    t_path = [
        ox_mil + 0.0, oy_mil + 40.0, "L",
        ox_mil + 40.0, oy_mil + 40.0,
        ox_mil + 40.0, oy_mil + 10.0,
        ox_mil + 100.0, oy_mil + 10.0,
        ox_mil + 100.0, oy_mil - 10.0,
        ox_mil + 40.0, oy_mil - 10.0,
        ox_mil + 40.0, oy_mil - 40.0,
        ox_mil + 0.0, oy_mil - 40.0,
        ox_mil + 0.0, oy_mil + 40.0,
    ]
    fp_doc = [
        _line("DOCHEAD", "dh_fp", 1, {"docType": "FOOTPRINT", "uuid": "fp_tpad"}),
        _line("META", "meta_fp", 2, {"title": "TPAD_TEST"}),
        _line("CANVAS", "cv_fp", 3, {"originX": ox_mil, "originY": oy_mil}),
        _line(
            "PAD",
            "p1",
            4,
            {
                "num": "2",
                "layerId": 1,
                "centerX": ox_mil + 30.0,
                "centerY": oy_mil + 0.0,
                "padAngle": 0.0,
                "defaultPad": {"padType": "POLYGON", "path": t_path},
            },
        ),
    ]
    # Board outline centered at (0, 0) mil -> ox=0, oy=0 mm.
    # Place U1 on TOP rotated 180 deg at (0, 0): local (+x, +y) -> (-x, -y)
    # Place U2 on BOT rotated 90 deg at (200 mil, 0 mil): mir flips y -> (+lx, -ly) then R(+90) -> (+ly, +lx)
    # Also include a free PCB POLYGON pad already in PCB mil coords centered at (-400, 0).
    free_path = [-420.0, -20.0, "L", -380.0, -20.0, -380.0, 0.0, -400.0, 20.0, -420.0, 20.0, -420.0, -20.0]
    pcb_doc = [
        _line("DOCHEAD", "dh_pcb", 1, {"docType": "PCB", "uuid": "pcb_poly"}),
        _line("META", "meta_pcb", 2, {"title": "PolyBoard"}),
        _line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _line("LAYER", '["LAYER",2]', 4, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True}),
        _line("POLY", "bo", 5, {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": _rect_ring(-1000, -1000, 1000, 1000)}),
        _line("COMPONENT", "c1", 6, {"layerId": 1, "x": 0.0, "y": 0.0, "angle": 180.0}),
        _line("ATTR", "a1d", 7, {"parentId": "c1", "key": "Designator", "value": "U1"}),
        _line("ATTR", "a1f", 8, {"parentId": "c1", "key": "Footprint", "value": "fp_tpad"}),
        _line("PAD_NET", '["PAD_NET","c1","2"]', 9, {"padNet": "PWR"}),
        _line("COMPONENT", "c2", 10, {"layerId": 2, "x": 400.0, "y": 0.0, "angle": 90.0}),
        _line("ATTR", "a2d", 11, {"parentId": "c2", "key": "Designator", "value": "U2"}),
        _line("ATTR", "a2f", 12, {"parentId": "c2", "key": "Footprint", "value": "fp_tpad"}),
        _line("PAD_NET", '["PAD_NET","c2","2"]', 13, {"padNet": "PWR2"}),
        _line(
            "PAD",
            "fp1",
            14,
            {
                "num": "9",
                "layerId": 12,
                "centerX": -400.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "netName": "GND",
                "defaultPad": {"padType": "POLYGON", "path": free_path},
            },
        ),
    ]
    epro = tmp_path / "poly_test.epro2"
    with zipfile.ZipFile(epro, "w") as zf:
        zf.writestr("project.epru", "\n".join(fp_doc + pcb_doc))

    board = easyeda.build(epro)
    u1_p2 = board["comps"]["U1"]["pads"][0]
    assert "poly" in u1_p2 and len(u1_p2["poly"]) >= 8
    # Backwards-compatible bbox fields preserved
    assert u1_p2["shape"] == "rect"
    assert abs(u1_p2["w"] - 100.0 * easyeda.MIL) < 1e-3
    assert abs(u1_p2["h"] - 80.0 * easyeda.MIL) < 1e-3

    # U1 rotated 180 deg at (0,0): local notch (+75, +28) mil -> (-75, -28) mil = (-1.905, -0.7112) mm
    # This point is INSIDE the rectangular bbox but ~0.46 mm away from real tongue (y=-0.254) and stem (x=-1.016)!
    notch_pt = (-75.0 * easyeda.MIL, -28.0 * easyeda.MIL)
    board_notch = dict(board)
    board_notch["vias"] = [[notch_pt[0], notch_pt[1], 0.30, 0.15, "GND", "TOP", "BOT"]]
    clr_notch = check_clearance(board_notch, None, min_clearance_mm=0.10)
    assert clr_notch["short_count"] == 0 and clr_notch["ok"] is True

    # Real tongue point (-75, 0) mil = (-1.905, 0.0) mm MUST short!
    tongue_pt = (-75.0 * easyeda.MIL, 0.0)
    board_hit = dict(board)
    board_hit["vias"] = [[tongue_pt[0], tongue_pt[1], 0.30, 0.15, "GND", "TOP", "BOT"]]
    clr_hit = check_clearance(board_hit, None, min_clearance_mm=0.10)
    assert clr_hit["short_count"] >= 1 and clr_hit["ok"] is False

    # Bottom mirrored + 90 deg rotated U2:
    # Local (+100, 0) mil -> (+100, 0) -> R(+90) -> (0, +100) mil -> board (10.16, 2.54) mm
    # Local (+75, +28) mil -> mirror y -> (+75, -28) -> R(+90) -> (+28, +75) mil -> board (10.8712, 1.905) mm
    u2_p2 = board["comps"]["U2"]["pads"][0]
    assert "poly" in u2_p2
    u2_ys = [p[1] for p in u2_p2["poly"]]
    assert max(u2_ys) > 2.50  # tongue tip reaches +2.54 mm
    u2_notch = ((400.0 + 28.0) * easyeda.MIL, 75.0 * easyeda.MIL)
    board_u2_notch = dict(board)
    board_u2_notch["vias"] = [[u2_notch[0], u2_notch[1], 0.30, 0.15, "GND", "TOP", "BOT"]]
    assert check_clearance(board_u2_notch, None, min_clearance_mm=0.10)["short_count"] == 0

    # Free PCB POLYGON pad preserved in board-mm coords
    free_pad = board["comps"]["_FREE_PADS"]["pads"][0]
    assert "poly" in free_pad and len(free_pad["poly"]) == 5

    # route_check respects concave notch (not connected) vs tongue (connected)
    assert route_check._in_pad(u1_p2, notch_pt, tol=0.05) is False
    assert route_check._in_pad(u1_p2, tongue_pt, tol=0.0) is True

    # Placement overrides transform polygon vertices identically in checks._geom, route_check, and craft._geom
    ov = {"U1": {"x": 5.0, "y": -3.0, "rot": 0.0, "mirror": False}}
    g_chk = next(p for p in effective_pad_geoms(board, ov) if p["id"] == "U1.2")
    g_crf = next(p for p in extract_pads(board, ov) if p["ref"] == "U1")
    rc_pads = route_check.effective_pads(board, ov)["PWR"]
    assert abs(g_chk["g"].area - g_crf["g"].area) < 1e-4
    # Rotating U1 back from 180 -> 0 puts tongue on +x side around x = +5 + 2.54 = +7.54
    assert max(pt[0] for pt in g_chk["poly"]) > 7.4
    assert max(pt[0] for pt in rc_pads[0]["poly"]) > 7.4


# ===========================================================================
# A2: diff-check auto-pairing for *_TP/*_TN, *_RP/*_RN (no false TP1/TP2)
# ===========================================================================


def test_a2_auto_detect_ethernet_and_tr_pairs_without_testpoint_false_positives() -> None:
    nets = [
        "MDI_TP", "MDI_TN",
        "MDI_RP", "MDI_RN",
        "ETH_TP", "ETH_TN",
        "LAN_TP", "LAN_TN",
        "PHY_TP", "PHY_TN",
        "MDI0_TP", "MDI0_TN",
        "SGMII_RP0", "SGMII_RN0",
        "TXP", "TXN",
        "RXP", "RXN",
        "TP1", "TP2", "TP3",
        "SPI_TP",  # no SPI_TN partner -> must not pair
        "USB_DP", "USB_DM",
    ]
    pairs = {tuple(sorted(p)) for p in auto_detect_diff_pairs(nets)}
    expected = {
        tuple(sorted(p))
        for p in [
            ("MDI_TP", "MDI_TN"),
            ("MDI_RP", "MDI_RN"),
            ("ETH_TP", "ETH_TN"),
            ("LAN_TP", "LAN_TN"),
            ("PHY_TP", "PHY_TN"),
            ("MDI0_TP", "MDI0_TN"),
            ("SGMII_RP0", "SGMII_RN0"),
            ("TXP", "TXN"),
            ("RXP", "RXN"),
            ("USB_DP", "USB_DM"),
        ]
    }
    assert pairs == expected


# ===========================================================================
# A3: Universal dual-face Type-C (numeric 5/6/7/8 + alphanumeric A6/B6/A7/B7)
# ===========================================================================


def _make_numeric_typec_board(*, secondary_asym: bool = True, cross_face: bool = False, pkg: str = "USB-C-SMD_TYPE-C-6P") -> dict:
    board = _empty_board()
    board["comps"] = {
        "U1": {
            "pkg": "QFN-32",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "USB_DP", -0.25, 0.0, 0.25, 0.5),
                _smd_pad("2", "USB_DM", 0.25, 0.0, 0.25, 0.5),
            ],
        },
        "USB1": {
            "pkg": pkg,
            "x": 0.0,
            "y": 15.0,
            "pads": [
                _smd_pad("8", "USB_DP", -0.75, 15.0, 0.3, 0.6),
                _smd_pad("7", "USB_DM", -0.25, 15.0, 0.3, 0.6),
                _smd_pad("6", "USB_DP", 0.25, 15.0, 0.3, 0.6),
                _smd_pad("5", "USB_DM", 0.75, 15.0, 0.3, 0.6),
            ],
        },
    }
    if cross_face:
        # DP launches to pin 8 (-0.75), DM launches to pin 5 (+0.75) -> cross-face launch!
        board["tracks"] = [
            ["TOP", "USB_DP", -0.25, 0.0, -0.75, 15.0, 0.15],
            ["TOP", "USB_DP", -0.75, 15.0, -0.75, 16.0, 0.15],
            ["TOP", "USB_DP", -0.75, 16.0, 0.25, 16.0, 0.15],
            ["TOP", "USB_DP", 0.25, 16.0, 0.25, 15.0, 0.15],
            ["TOP", "USB_DM", 0.25, 0.0, 0.75, 15.0, 0.15],
            ["TOP", "USB_DM", 0.75, 15.0, 0.75, 16.0, 0.15],
            ["TOP", "USB_DM", 0.75, 16.0, -0.25, 16.0, 0.15],
            ["TOP", "USB_DM", -0.25, 16.0, -0.25, 15.0, 0.15],
        ]
    elif secondary_asym:
        # Primary face (8, 7) balanced (~15.00 mm), secondary face (6, 5) asymmetric:
        # 8->6 U-loop (+3.0 mm) vs 7->5 short T-bridge (+1.0 mm) -> secondary skew ~ +2.0 mm!
        board["tracks"] = [
            ["TOP", "USB_DP", -0.25, 0.0, -0.25, 14.0, 0.15],
            ["TOP", "USB_DP", -0.25, 14.0, -0.75, 14.0, 0.15],
            ["TOP", "USB_DP", -0.75, 14.0, -0.75, 15.0, 0.15],
            ["TOP", "USB_DP", -0.75, 15.0, -0.75, 16.0, 0.15],
            ["TOP", "USB_DP", -0.75, 16.0, 0.25, 16.0, 0.15],
            ["TOP", "USB_DP", 0.25, 16.0, 0.25, 15.0, 0.15],
            ["TOP", "USB_DM", 0.25, 0.0, 0.25, 14.0, 0.15],
            ["TOP", "USB_DM", 0.25, 14.0, -0.25, 14.0, 0.15],
            ["TOP", "USB_DM", -0.25, 14.0, -0.25, 15.0, 0.15],
            ["TOP", "USB_DM", 0.25, 14.0, 0.75, 14.0, 0.15],
            ["TOP", "USB_DM", 0.75, 14.0, 0.75, 15.0, 0.15],
        ]
    else:
        # Symmetric balanced non-shorting dual-face bridge (both faces identical length, zero copper overlap)
        board["tracks"] = [
            ["TOP", "USB_DP", -0.25, 0.0, -0.25, 13.5, 0.15],
            ["TOP", "USB_DP", -0.25, 13.5, -0.75, 14.0, 0.15],
            ["TOP", "USB_DP", -0.75, 14.0, -0.75, 15.0, 0.15],
            ["TOP", "USB_DP", -0.75, 15.0, -0.75, 15.4, 0.15],
            ["TOP", "USB_DP", -0.75, 15.4, 0.25, 15.4, 0.15],
            ["TOP", "USB_DP", 0.25, 15.4, 0.25, 15.0, 0.15],
            ["TOP", "USB_DM", 0.25, 0.0, 0.25, 13.5, 0.15],
            ["TOP", "USB_DM", 0.25, 13.5, -0.25, 14.0, 0.15],
            ["TOP", "USB_DM", -0.25, 14.0, -0.25, 15.0, 0.15],
            ["TOP", "USB_DM", -0.25, 14.5, 0.25, 14.5, 0.15],
            ["TOP", "USB_DM", 0.25, 14.5, 0.25, 14.1, 0.15],
            ["TOP", "USB_DM", 0.25, 14.1, 0.50, 14.1, 0.15],
            ["TOP", "USB_DM", 0.50, 14.1, 0.50, 14.5, 0.15],
            ["TOP", "USB_DM", 0.50, 14.5, 0.75, 14.5, 0.15],
            ["TOP", "USB_DM", 0.75, 14.5, 0.75, 15.0, 0.15],
        ]
    return board


def test_a3_numeric_typec_dual_face_skew_and_cross_face_detection() -> None:
    # Asymmetric secondary face caught
    b_asym = _make_numeric_typec_board(secondary_asym=True)
    rep_asym = check_diff_pairs(b_asym, None)
    pr = rep_asym["pairs"][0]
    assert pr["is_typec_dual_face"] is True
    assert pr["typec"]["pin_mode"] == "numeric"
    assert abs(pr["typec"]["primary_face_skew_mm"]) < 0.05
    assert abs(pr["typec"]["secondary_face_skew_mm"]) > 1.5
    assert pr["typec"]["stub_p_mm"] > 2.5
    assert pr["typec"]["stub_n_mm"] > 1.0
    assert any(f["kind"] == "DIFF_SKEW" and f["severity"] == "HIGH" for f in rep_asym["findings"])

    # Cross-face launch caught
    b_cross = _make_numeric_typec_board(cross_face=True)
    rep_cross = check_diff_pairs(b_cross, None)
    assert any(f["kind"] == "CROSS_FACE_USB_LAUNCH" and f["severity"] == "HIGH" for f in rep_cross["findings"])

    # Symmetric balanced numeric Type-C passes
    b_ok = _make_numeric_typec_board(secondary_asym=False, cross_face=False)
    rep_ok = check_diff_pairs(b_ok, None)
    assert rep_ok["ok"] is True
    assert rep_ok["findings"] == []

    # Non-Type-C package with numeric 5/6/7/8 pins is NOT classified as dual-face Type-C
    b_hdr = _make_numeric_typec_board(secondary_asym=False, pkg="PIN-HDR-1x8")
    rep_hdr = check_diff_pairs(b_hdr, None)
    assert rep_hdr["pairs"][0]["is_typec_dual_face"] is False


# ===========================================================================
# A4: DIFF_DECOUPLED same-component wide-pitch termination capsule masking
# ===========================================================================


def test_a4_wide_pitch_same_comp_termination_masked_but_mid_trunk_caught() -> None:
    def _build_rj45_board(*, with_mid_bulge: bool) -> dict:
        b = _empty_board()
        b["comps"] = {
            "U1": {
                "pkg": "QFN-32",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "MDI_RP", 0.0, 0.25, 0.3, 0.3),
                    _smd_pad("2", "MDI_RN", 0.0, -0.25, 0.3, 0.3),
                ],
            },
            "J1": {
                "pkg": "RJ45-MAG",
                "x": 20.0,
                "y": 0.0,
                "pads": [
                    # Fixed wide pitch 4.58 mm (simulating pins 3 & 6 straddling 4 & 5)
                    _smd_pad("3", "MDI_RP", 20.0, 2.29, 0.9, 0.9),
                    _smd_pad("6", "MDI_RN", 20.0, -2.29, 0.9, 0.9),
                ],
            },
        }
        if with_mid_bulge:
            b["tracks"] = [
                ["TOP", "MDI_RP", 0.0, 0.25, 7.0, 0.25, 0.15],
                ["TOP", "MDI_RP", 7.0, 0.25, 9.0, 2.25, 0.15],
                ["TOP", "MDI_RP", 9.0, 2.25, 11.0, 2.25, 0.15],
                ["TOP", "MDI_RP", 11.0, 2.25, 13.0, 0.25, 0.15],
                ["TOP", "MDI_RP", 13.0, 0.25, 17.5, 0.25, 0.15],
                ["TOP", "MDI_RP", 17.5, 0.25, 20.0, 2.29, 0.15],
                ["TOP", "MDI_RN", 0.0, -0.25, 17.5, -0.25, 0.15],
                ["TOP", "MDI_RN", 17.5, -0.25, 20.0, -2.29, 0.15],
            ]
        else:
            b["tracks"] = [
                ["TOP", "MDI_RP", 0.0, 0.25, 17.2, 0.25, 0.15],
                ["TOP", "MDI_RP", 17.2, 0.25, 20.0, 2.29, 0.15],
                ["TOP", "MDI_RN", 0.0, -0.25, 17.2, -0.25, 0.15],
                ["TOP", "MDI_RN", 17.2, -0.25, 20.0, -2.29, 0.15],
            ]
        return b

    clean_rep = check_diff_pairs(_build_rj45_board(with_mid_bulge=False), None)
    assert not any(f["kind"] == "DIFF_DECOUPLED" for f in clean_rep["findings"])

    bulge_rep = check_diff_pairs(_build_rj45_board(with_mid_bulge=True), None)
    assert any(f["kind"] == "DIFF_DECOUPLED" for f in bulge_rep["findings"])


# ===========================================================================
# A5: detour-audit PRETZEL weave ratio floor & solid region tie-line exemption
# ===========================================================================


def test_a5_pretzel_ratio_floor_region_exemption_and_numeric_typec_bridge() -> None:
    # Low-ratio (branch_ratio ~ 1.22 < 1.35) gentle zigzag -> NOT a PRETZEL
    low_ratio_track = {
        "layer": "L3",
        "net": "SIG_LOW",
        "w": 0.15,
        "pts": [
            (0.0, 0.0), (10.0, 0.0), (10.0, 3.0), (20.0, 3.0),
            (20.0, 0.0), (30.0, 0.0), (30.0, 3.0), (40.0, 3.0),
        ],
    }
    assert _detect_pretzel_branches([low_ratio_track]) == []

    # High-ratio tight weave outside any region -> MUST be flagged as PRETZEL
    tight_weave_track = {
        "layer": "TOP",
        "net": "SIG_WEAVE",
        "w": 0.15,
        "pts": [
            (0.0, 0.0), (0.0, 2.0), (1.0, 2.0), (1.0, 0.0),
            (2.0, 0.0), (2.0, 2.0), (3.0, 2.0), (3.0, 0.0),
        ],
    }
    assert len(_detect_pretzel_branches([tight_weave_track])) == 1

    # Same tight weave wholly inside same-layer same-net solid copper region -> exempted
    same_region = [{"layer": "TOP", "net": "D3V3", "pts": [(-1.0, -1.0), (4.0, -1.0), (4.0, 3.0), (-1.0, 3.0)], "holes": []}]
    assert _detect_pretzel_branches([tight_weave_track], regions=same_region) == []

    # Numeric-pin Type-C compact dual-face short bridge recognized & exempted in detour-audit
    b_tc = _empty_board()
    b_tc["comps"] = {
        "U1": {"pkg": "QFN-16", "x": 8.0, "y": 0.0, "pads": [_smd_pad("1", "DP_NUM", 8.0, 0.0, 0.3, 0.5)]},
        "USB1": {
            "pkg": "USB-C-SMD_TYPE-C-6P",
            "x": 0.6,
            "y": 0.0,
            "pads": [
                _smd_pad("8", "DP_NUM", 0.0, 0.0, 0.3, 0.6),
                _smd_pad("6", "DP_NUM", 1.2, 0.0, 0.3, 0.6),
            ],
        },
    }
    # Compact bridge on TOP = 4.4 mm (<= 5.5 mm); clean L3 trunk = 9.6 mm (vs MST_single=6.8 -> 1.412x < 1.65);
    # Total = 14.0 mm vs MST = 8.0 mm -> ratio = 1.75x >= 1.65, extra = 6.0 mm >= 6.0.
    b_tc["tracks"] = [
        ["TOP", "DP_NUM", 0.0, 0.0, 0.0, 1.6, 0.15],
        ["TOP", "DP_NUM", 0.0, 1.6, 1.2, 1.6, 0.15],
        ["TOP", "DP_NUM", 1.2, 1.6, 1.2, 0.0, 0.15],
        ["L3", "DP_NUM", 1.2, 0.0, 4.0, 0.0, 0.15],
        ["L3", "DP_NUM", 4.0, 0.0, 4.0, 1.4, 0.15],
        ["L3", "DP_NUM", 4.0, 1.4, 8.0, 1.4, 0.15],
        ["L3", "DP_NUM", 8.0, 1.4, 8.0, 0.0, 0.15],
    ]
    b_tc["vias"] = [
        {"id": "vp1", "net": "DP_NUM", "x": 1.2, "y": 0.0, "d": 0.4, "h": 0.2},
        {"id": "vp2", "net": "DP_NUM", "x": 8.0, "y": 0.0, "d": 0.4, "h": 0.2},
    ]
    da = scan_detour_audit(b_tc, None)
    row = next(r for r in da["nets"] if r["net"] == "DP_NUM")
    assert row["typec_ab_bridge"] is True
    assert row["typec_ab_bridge_exempt"] is True
    assert row["flagged"] is False


# ===========================================================================
# A6: Unified power/ground net classification across fab_dfm and net_audit
# ===========================================================================


def test_a6_unified_power_gnd_regex_and_loop_filtering() -> None:
    assert _DEFAULT_POWER_GND_RE is _POWER_NET_RE
    positives = [
        "D3V3", "A3V3", "M3V3", "P3V3", "V3P3", "V1P8", "LDO_3V3",
        "VDD3V3", "VDD10", "UP_VBUS", "VSYS", "VBAT", "AVDD", "DVDD",
        "VCC", "+5V", "GND", "AGND", "DGND", "PGND_PWR", "3V3_DIG", "PWR_3V3",
    ]
    negatives = [
        "D3V3_EN", "D3V3_PG", "D3V3_FB", "D3V3_SENSE", "D3V3_DET",
        "D3V3_FAULT", "D3V3_OK", "D3V3_MON", "D3V3_INT", "D3V3_RST",
        "VBUS_MON_D", "VDD_EN", "VCC_SENSE", "NRST", "USB_HS_DP", "MDI_TP",
    ]
    for net in positives:
        assert is_power_or_gnd_net(net) is True, net
        assert _is_power_or_gnd(net, set()) is True, net
        assert _is_power_net_name(net) is True, net
    for net in negatives:
        assert is_power_or_gnd_net(net) is False, net
        assert _is_power_or_gnd(net, set()) is False, net
        assert _is_power_net_name(net) is False, net

    board = _empty_board()
    board["tracks"] = [
        # Closed loop on D3V3 and VDD3V3 -> ignored as power rails
        ["L3", "D3V3", 0.0, 0.0, 3.0, 0.0, 0.3],
        ["L3", "D3V3", 3.0, 0.0, 3.0, 3.0, 0.3],
        ["L3", "D3V3", 3.0, 3.0, 0.0, 3.0, 0.3],
        ["L3", "D3V3", 0.0, 3.0, 0.0, 0.0, 0.3],
        ["TOP", "VDD3V3", 6.0, 0.0, 9.0, 0.0, 0.3],
        ["TOP", "VDD3V3", 9.0, 0.0, 9.0, 3.0, 0.3],
        ["TOP", "VDD3V3", 9.0, 3.0, 6.0, 3.0, 0.3],
        ["TOP", "VDD3V3", 6.0, 3.0, 6.0, 0.0, 0.3],
        # Closed loop on control net D3V3_EN -> MUST still be flagged!
        ["L3", "D3V3_EN", 12.0, 0.0, 15.0, 0.0, 0.15],
        ["L3", "D3V3_EN", 15.0, 0.0, 15.0, 3.0, 0.15],
        ["L3", "D3V3_EN", 15.0, 3.0, 12.0, 3.0, 0.15],
        ["L3", "D3V3_EN", 12.0, 3.0, 12.0, 0.0, 0.15],
    ]
    loops = [v for v in check_fab_dfm(board, None)["violations"] if v["type"] == "REDUNDANT_TRACE_LOOP"]
    assert len(loops) == 1
    assert loops[0]["net"] == "D3V3_EN"


def test_a1_a6_smoke_imports_and_math_helper() -> None:
    # Ensure helper never crashes on degenerate polygon input
    b = _empty_board()
    b["comps"] = {
        "U1": {
            "pkg": "TEST",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                {
                    **_smd_pad("1", "NET1", 0.0, 0.0, 1.0, 1.0),
                    "poly": [[0.0, 0.0], [1.0, 0.0]],  # degenerate <3 pts -> fallback to rect
                }
            ],
        }
    }
    p = effective_pad_geoms(b)[0]
    assert math.isclose(p["g"].area, 1.0, rel_tol=1e-3)
