"""Unit tests for Stage 4A R023 fixes:
- A-R023-1: guarded infix +/- differential pair auto-detection (power-rail safe)
- A-R023-2: suppress sustained_median DIFF_DECOUPLED when raw_masked_sample_count == 0
- A-R023-3: USIP/SIP/SIL thermal EP exemption + repeated multi-subpad GND array
            exemption without exempting _FREE_PADS, passives, or perimeter IC pins
"""
from __future__ import annotations

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.net_audit import (
    _IC_PIN_COUNT_RE,
    _THERMAL_IC_RE,
    _is_pofv_exempt_pad,
    scan_craft_defects,
)


def _smd_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.6,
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


def _rect_board() -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]],
        "cutouts": [],
        "comps": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


# ---------------------------------------------------------------------------
# A-R023-1: Guarded infix +/- differential pair auto-detection
# ---------------------------------------------------------------------------


def test_a_r023_1_infix_plus_minus_auto_detect_and_power_guards() -> None:
    positives = [
        ("D+CH", "D-CH"),
        ("I+FOLLOW", "I-FOLLOW"),
        ("I+GET", "I-GET"),
        ("USB_D+1", "USB_D-1"),
        ("TX+A", "TX-A"),
        ("CLK+0", "CLK-0"),
        ("SIG+B", "SIG-B"),
        ("SENSE+1", "SENSE-1"),
    ]
    negatives = [
        ("+3V3", "-3V3"),
        ("+5V", "-5V"),
        ("+12V", "-12V"),
        ("+5V_A", "-5V_A"),
        ("D+3V3", "D-3V3"),
        ("D+5V_A", "D-5V_A"),
        ("I+12V", "I-12V"),
        ("CH+1V8_A", "CH-1V8_A"),
        ("VCC+5V", "VCC-5V"),
        ("PWR_D+1", "PWR_D-1"),
        ("AVDD_I+GET", "AVDD_I-GET"),
        ("3V3_D+CH", "3V3_D-CH"),
        ("V+A", "V-A"),
        ("VIN+_A", "VIN-_A"),
        ("I+VREF", "I-VREF"),
        ("D+GND", "D-GND"),
        ("LED+A", "LED-A"),
        ("FOO+BAR", "FOO-BAR"),
    ]
    all_nets = [n for pair in positives + negatives for n in pair]
    detected = set(auto_detect_diff_pairs(all_nets))
    for p, n in positives:
        assert (p, n) in detected, f"Expected ({p}, {n}) detected, got {sorted(detected)}"
    for p, n in negatives:
        assert (p, n) not in detected and (n, p) not in detected, f"False positive on ({p}, {n})"

    board = _rect_board()
    board["comps"] = {
        "J1": {
            "pkg": "HDR-2",
            "x": -10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "D+CH", -10.0, 0.25, 0.4, 0.4),
                _smd_pad("2", "D-CH", -10.0, -0.25, 0.4, 0.4),
            ],
        },
        "U1": {
            "pkg": "IC",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "D+CH", 10.0, 0.25, 0.4, 0.4),
                _smd_pad("2", "D-CH", 10.0, -0.25, 0.4, 0.4),
            ],
        },
    }
    board["tracks"] = [
        {"id": "tp", "layer": "TOP", "net": "D+CH", "w": 0.15, "pts": [[-10.0, 0.25], [10.0, 0.25]]},
        {
            "id": "tn",
            "layer": "TOP",
            "net": "D-CH",
            "w": 0.15,
            "pts": [[-10.0, -0.25], [-2.0, -0.25], [-1.0, -1.25], [1.0, -1.25], [2.0, -0.25], [10.0, -0.25]],
        },
    ]
    rep = check_diff_pairs(board, None, auto=True)
    assert rep["pair_count"] == 1
    assert rep["pairs"][0]["pair"] == "D+CH/D-CH"
    assert any(f["kind"] == "DIFF_SKEW" and f["severity"] == "HIGH" for f in rep["findings"])


# ---------------------------------------------------------------------------
# A-R023-2: Suppress sustained_median DIFF_DECOUPLED when raw_masked == 0
# ---------------------------------------------------------------------------


def test_a_r023_2_shrunk_endpoint_suppresses_sustained_median_only() -> None:
    # 1. Straight fixed-pitch 4.15 mm pin-to-pin pair (1.27 / 1.50 / 1.25 mm pitch)
    #    100% swallowed by breakout_masks -> shrunk_endpoint, raw_masked == 0.
    #    Must retain metrics while suppressing sustained_median DIFF_DECOUPLED.
    board_short = _rect_board()
    board_short["comps"] = {
        "U10": {
            "pkg": "SOIC-8",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _smd_pad("6", "CAN1_L", -0.635, 0.0, 0.58, 1.8),
                _smd_pad("7", "CAN1_H", 0.635, 0.0, 0.58, 1.8),
            ],
        },
        "R10": {
            "pkg": "R0603",
            "x": 0.0,
            "y": -2.08,
            "pads": [
                _smd_pad("1", "CAN1_L", -0.75, -2.08, 0.8, 0.85),
                _smd_pad("2", "CAN1_H", 0.75, -2.08, 0.8, 0.85),
            ],
        },
        "U11": {
            "pkg": "SOT-23",
            "x": 0.0,
            "y": -4.15,
            "pads": [
                _smd_pad("2", "CAN1_L", -0.625, -4.15, 0.6, 1.7),
                _smd_pad("3", "CAN1_H", 0.625, -4.15, 0.6, 1.7),
            ],
        },
    }
    board_short["tracks"] = [
        {
            "id": "tl",
            "layer": "TOP",
            "net": "CAN1_L",
            "w": 0.20,
            "pts": [[-0.635, 0.0], [-0.635, -1.965], [-0.75, -2.08], [-0.625, -2.205], [-0.625, -4.15]],
        },
        {
            "id": "th",
            "layer": "TOP",
            "net": "CAN1_H",
            "w": 0.20,
            "pts": [[0.635, 0.0], [0.635, -1.965], [0.75, -2.08], [0.625, -2.205], [0.625, -4.15]],
        },
    ]
    res_short = check_diff_pairs(board_short, None, auto=True)
    assert res_short["pair_count"] == 1
    coup = res_short["pairs"][0]["coupling"]
    assert coup["breakout_mask_mode"] == "shrunk_endpoint"
    assert coup["raw_masked_sample_count"] == 0
    assert coup["sample_count"] > 0
    assert coup["median_gap_mm"] is not None
    assert coup["median_gap_mm"] > 0.80
    assert not any(f["kind"] == "DIFF_DECOUPLED" for f in res_short["findings"])
    assert res_short["ok"] is True

    # 2. Full-mask long loose-coupled pair (raw_masked > 0) MUST still emit sustained_median.
    board_long = _rect_board()
    board_long["comps"] = {
        "U10": {
            "pkg": "IC",
            "x": -10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "LINK_P", -10.0, 0.65, 0.5, 0.5),
                _smd_pad("2", "LINK_N", -10.0, -0.65, 0.5, 0.5),
            ],
        },
        "U11": {
            "pkg": "IC",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "LINK_P", 10.0, 0.65, 0.5, 0.5),
                _smd_pad("2", "LINK_N", 10.0, -0.65, 0.5, 0.5),
            ],
        },
    }
    board_long["tracks"] = [
        {"id": "lp", "layer": "TOP", "net": "LINK_P", "w": 0.15, "pts": [[-10.0, 0.65], [10.0, 0.65]]},
        {"id": "ln", "layer": "TOP", "net": "LINK_N", "w": 0.15, "pts": [[-10.0, -0.65], [10.0, -0.65]]},
    ]
    res_long = check_diff_pairs(board_long, None, auto=True)
    dec_long = [f for f in res_long["findings"] if f["kind"] == "DIFF_DECOUPLED"]
    assert len(dec_long) == 1
    assert dec_long[0]["metrics"]["mode"] == "sustained_median"

    # 3. Full-mask localized excursion MUST still emit HIGH DIFF_DECOUPLED.
    board_bulge = _rect_board()
    board_bulge["comps"] = {
        "U10": {
            "pkg": "IC",
            "x": -10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "D+", -10.0, 0.25, 0.4, 0.4),
                _smd_pad("2", "D-", -10.0, -0.25, 0.4, 0.4),
            ],
        },
        "U11": {
            "pkg": "IC",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "D+", 10.0, 0.25, 0.4, 0.4),
                _smd_pad("2", "D-", 10.0, -0.25, 0.4, 0.4),
            ],
        },
    }
    board_bulge["tracks"] = [
        {"id": "dp", "layer": "TOP", "net": "D+", "w": 0.15, "pts": [[-10.0, 0.25], [10.0, 0.25]]},
        {
            "id": "dn",
            "layer": "TOP",
            "net": "D-",
            "w": 0.15,
            "pts": [[-10.0, -0.25], [-2.0, -0.25], [-0.6, -1.65], [0.6, -1.65], [2.0, -0.25], [10.0, -0.25]],
        },
    ]
    res_bulge = check_diff_pairs(board_bulge, None, auto=True)
    dec_bulge = [f for f in res_bulge["findings"] if f["kind"] == "DIFF_DECOUPLED"]
    assert len(dec_bulge) == 1
    assert dec_bulge[0]["severity"] == "HIGH"
    assert dec_bulge[0]["metrics"]["mode"] == "localized_excursion"


# ---------------------------------------------------------------------------
# A-R023-3: USIP/SIP/SIL EP and repeated multi-subpad GND thermal arrays
# ---------------------------------------------------------------------------


def test_a_r023_3_usip_ep_and_gnd_subpad_arrays_with_anti_regressions() -> None:
    # Regex sanity: match USIP/SIP/SIL packages, never SILK/SILICON
    for pkg, expected_cnt in (
        ("USIP-8_L3.0-W2.8-P0.65-TL-EP", "8"),
        ("SIP-10_EP", "10"),
        ("SIL-9-EP", "9"),
        ("SMD_USIP8", "8"),
    ):
        assert _THERMAL_IC_RE.search(pkg), f"Expected _THERMAL_IC_RE match for {pkg}"
        m = _IC_PIN_COUNT_RE.search(pkg)
        assert m and m.group(1) == expected_cnt, f"Bad pin count for {pkg}: {m}"

    for non_ic in ("SILK_MARKER", "SILICON_PAD", "UPSIL_TEST"):
        assert not _THERMAL_IC_RE.search(non_ic), f"False _THERMAL_IC_RE match for {non_ic}"

    # Direct compact EP threshold checks
    assert _is_pofv_exempt_pad(
        {"id": "P.9", "ref": "P", "pin": "9", "net": "GND", "w": 1.90, "h": 1.10},
        "USIP-8_L3.0-W2.8-P0.65-TL-EP",
        False,
        set(),
    ) is True
    assert _is_pofv_exempt_pad(
        {"id": "P.11", "ref": "P", "pin": "11", "net": "GND", "w": 1.60, "h": 0.95},
        "SIP-10-EP",
        False,
        set(),
    ) is True
    assert _is_pofv_exempt_pad(
        {"id": "P.9", "ref": "P", "pin": "9", "net": "GND", "w": 0.60, "h": 0.60},
        "DFN-8-EP",
        False,
        set(),
    ) is False

    # Full scan_craft_defects integration + anti-regression board
    mod_pads = [
        _smd_pad("1", "GND", -12.0, 2.0, 0.90, 1.80),   # perimeter GND (count=1) -> FLAG
        _smd_pad("2", "SIG_M", -10.5, 2.0, 0.90, 1.80), # perimeter SIG (count=1) -> FLAG
        _smd_pad("3", "SIG_A", -9.0, 2.0, 0.90, 1.80),
        _smd_pad("4", "SIG_B", -7.5, 2.0, 0.90, 1.80),
    ]
    # 16 repeated pin=49 GND sub-pads (1.5x1.5 = 2.25 mm^2 each -> 36.0 mm^2 total) -> EXEMPT
    for r_idx in range(4):
        for c_idx in range(4):
            mod_pads.append(_smd_pad("49", "GND", -12.0 + c_idx * 2.0, -4.0 - r_idx * 2.0, 1.50, 1.50))

    board = _rect_board()
    board["comps"] = {
        "U_MOD": {"pkg": "MOD_SMD_GNSS", "x": -10.0, "y": -5.0, "pads": mod_pads},
        "U_SIP": {
            "pkg": "USIP-8_L3.0-W2.8-P0.65-TL-EP",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "SIG_S", 8.5, 1.0, 0.65, 0.45),  # perimeter signal -> FLAG
                _smd_pad("9", "GND", 10.0, 0.0, 1.90, 1.10),   # compact -EP -> EXEMPT
            ],
        },
        "U_TINY_EP": {
            "pkg": "DFN-8-EP",
            "x": 10.0,
            "y": 8.0,
            "pads": [
                _smd_pad("9", "GND", 10.0, 8.0, 0.60, 0.60),   # too small (<0.90mm / <1.50mm^2) -> FLAG
            ],
        },
        "R_DISC": {
            "pkg": "R0805",
            "x": 0.0,
            "y": 10.0,
            "pads": [_smd_pad("1", "SIG_R", 0.0, 10.0, 1.13, 1.38)], # drill-in-pad -> FLAG
        },
        "C_DISC": {
            "pkg": "C0402",
            "x": 4.0,
            "y": 10.0,
            "pads": [_smd_pad("2", "GND", 4.0, 10.0, 0.79, 0.54)],   # nibbling -> FLAG
        },
        "SW_SMALL": {
            "pkg": "KEY-SMD",
            "x": 15.0,
            "y": 12.0,
            "pads": [
                # Only 1 unique pin (< 5) despite 4 repeated pads totaling 4.0 mm^2 -> MUST FLAG
                _smd_pad("1", "GND", 14.0, 12.0, 1.00, 1.00),
                _smd_pad("1", "GND", 16.0, 12.0, 1.00, 1.00),
                _smd_pad("1", "GND", 14.0, 14.0, 1.00, 1.00),
                _smd_pad("1", "GND", 16.0, 14.0, 1.00, 1.00),
            ],
        },
        "_FREE_PADS": {
            "pkg": "FREE_PADS",
            "x": 0.0,
            "y": -15.0,
            "pads": [
                # 4 bare oval wire-solder pads totaling 15.48 mm^2 -> MUST NEVER be exempt!
                _smd_pad("PAD", "GND", -6.0, -15.0, 1.524, 2.54, shape="oval"),
                _smd_pad("PAD", "GND", -2.0, -15.0, 1.524, 2.54, shape="oval"),
                _smd_pad("PAD", "GND", 2.0, -15.0, 1.524, 2.54, shape="oval"),
                _smd_pad("PAD", "GND", 6.0, -15.0, 1.524, 2.54, shape="oval"),
            ],
        },
    }
    board["vias"] = [
        # Exempt thermal vias (both centered and 93-98% drill-in-pad)
        {"id": "v_ep_ctr", "net": "GND", "x": 10.0, "y": 0.0, "d": 0.45, "h": 0.30},
        {"id": "v_ep_off", "net": "GND", "x": 10.675, "y": 0.0, "d": 0.45, "h": 0.30},
        {"id": "v_mod_ctr", "net": "GND", "x": -12.0, "y": -4.0, "d": 0.45, "h": 0.30},
        {"id": "v_mod_off", "net": "GND", "x": -9.475, "y": -4.0, "d": 0.45, "h": 0.30},
        # Anti-regression hits that MUST stay flagged
        {"id": "v_mod_p1", "net": "GND", "x": -12.0, "y": 2.0, "d": 0.45, "h": 0.30},
        {"id": "v_mod_p2", "net": "SIG_M", "x": -10.5, "y": 2.0, "d": 0.45, "h": 0.30},
        {"id": "v_sip_p1", "net": "SIG_S", "x": 8.5, "y": 1.0, "d": 0.36, "h": 0.20},
        {"id": "v_tiny_ep", "net": "GND", "x": 10.0, "y": 8.0, "d": 0.36, "h": 0.20},
        {"id": "v_r0805", "net": "SIG_R", "x": 0.41, "y": 10.0, "d": 0.36, "h": 0.20},
        {"id": "v_c0402", "net": "GND", "x": 4.39, "y": 10.0, "d": 0.40, "h": 0.20},
        {"id": "v_sw", "net": "GND", "x": 14.0, "y": 12.0, "d": 0.40, "h": 0.20},
        {"id": "v_free", "net": "GND", "x": -6.0, "y": -15.0, "d": 0.50, "h": 0.30},
    ]
    board["regions"] = [
        ["L2", "GND", [[-28.0, -28.0], [28.0, -28.0], [28.0, 28.0], [-28.0, 28.0]], []],
    ]

    res = scan_craft_defects(board, None, skip_nets=set())
    vip_pads = {f["ids"][1] for f in res["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"}
    nib_pads = {f["ids"][1] for f in res["findings"] if f["kind"] == "NIBBLING_VIA"}
    dead_vias = [f for f in res["findings"] if f["kind"] == "DEAD_END_VIA"]

    assert vip_pads == {
        "U_MOD.1",
        "U_MOD.2",
        "U_SIP.1",
        "U_TINY_EP.9",
        "R_DISC.1",
        "SW_SMALL.1",
        "_FREE_PADS.PAD",
    }, f"Unexpected VIP pads: {sorted(vip_pads)}"
    assert nib_pads == {"C_DISC.2"}, f"Unexpected nibbling pads: {sorted(nib_pads)}"
    assert "U_SIP.9" not in vip_pads | nib_pads
    assert "U_MOD.49" not in vip_pads | nib_pads
    assert not any(v in f["ids"] for f in dead_vias for v in ("v_ep_ctr", "v_ep_off", "v_mod_ctr", "v_mod_off"))
