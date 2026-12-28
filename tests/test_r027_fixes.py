"""Synthetic unit and CLI tests for pin-suffixed/Type-C diff-pair detection, structural Type-C recognition, and unmatched-branch skew."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks.diff_pair import _is_typec_receptacle, auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.6,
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


def _board(comps: dict, tracks: list | None = None, vias: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-25.0, -25.0], [25.0, -25.0], [25.0, 25.0], [-25.0, 25.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": comps,
        "tracks": list(tracks or []),
        "arcs": [],
        "vias": list(vias or []),
        "regions": [],
    }


def test_pin_suffixed_infix_diff_pair_auto_detection_and_guards() -> None:
    nets = [
        # Unique pin-suffixed positive cases
        "HS_D+_IO12",
        "HS_D-_IO11",
        "CH1_IN+_P3",
        "CH1_IN-_P4",
        # Same-suffix with leading underscore
        "SER_D+_1",
        "SER_D-_1",
        # Power / rail / ambiguous negative cases (MUST NOT match)
        "VIN+_A",
        "VIN-_B",
        "VOUT+_P1",
        "VOUT-_P2",
        "VBAT+_S1",
        "VBAT-_S2",
        "VCC_3V3_D+_P5",
        "VCC_3V3_D-_P6",
        "SIG_D+_5V",
        "SIG_D-_5V",
        "SIG_D+_GND",
        "SIG_D-_GND",
        # Ambiguous shared stem (2+ and 2-) MUST NOT cross-pair
        "AUX_D+_A1",
        "AUX_D-_A2",
        "AUX_D+_B1",
        "AUX_D-_B2",
    ]
    detected = set(auto_detect_diff_pairs(nets))
    assert ("HS_D+_IO12", "HS_D-_IO11") in detected
    assert ("CH1_IN+_P3", "CH1_IN-_P4") in detected
    assert ("SER_D+_1", "SER_D-_1") in detected
    for bad_p, bad_n in (
        ("VIN+_A", "VIN-_B"),
        ("VOUT+_P1", "VOUT-_P2"),
        ("VBAT+_S1", "VBAT-_S2"),
        ("VCC_3V3_D+_P5", "VCC_3V3_D-_P6"),
        ("SIG_D+_5V", "SIG_D-_5V"),
        ("SIG_D+_GND", "SIG_D-_GND"),
        ("AUX_D+_A1", "AUX_D-_A2"),
        ("AUX_D+_A1", "AUX_D-_B2"),
        ("AUX_D+_B1", "AUX_D-_A2"),
        ("AUX_D+_B1", "AUX_D-_B2"),
    ):
        assert (bad_p, bad_n) not in detected and (bad_n, bad_p) not in detected


def test_typec_a6a7_structural_pair_detection_excludes_bga() -> None:
    typec_pads = [
        _pad("A1", "GND", -3.0, 0.0),
        _pad("A4", "VBUS_1", -2.5, 0.0),
        _pad("A5", "CC_A", -2.0, 0.0),
        _pad("A6", "DPA_1", -1.5, 0.0),
        _pad("A7", "DMA_1", -1.0, 0.0),
        _pad("A9", "VBUS_1", -0.5, 0.0),
        _pad("A12", "GND", 0.0, 0.0),
        _pad("B1", "GND", -3.0, 1.0),
        _pad("B4", "VBUS_1", -2.5, 1.0),
        _pad("B5", "CC_B", -2.0, 1.0),
        _pad("B6", "DPA_1", -1.5, 1.0),
        _pad("B7", "DMA_1", -1.0, 1.0),
        _pad("B9", "VBUS_1", -0.5, 1.0),
        _pad("B12", "GND", 0.0, 1.0),
    ]
    bga_pads = [
        _pad("A6", "BUS_A", 0.0, 0.0),
        _pad("B6", "BUS_A", 0.0, 0.8),
        _pad("A7", "BUS_B", 0.8, 0.0),
        _pad("B7", "BUS_B", 0.8, 0.8),
        _pad("C1", "GND", 1.6, 0.0),
        _pad("C2", "VDD", 1.6, 0.8),
        _pad("D1", "IO_1", 2.4, 0.0),
        _pad("D2", "IO_2", 2.4, 0.8),
        _pad("E1", "IO_3", 3.2, 0.0),
        _pad("E2", "IO_4", 3.2, 0.8),
    ]
    # Also test a Type-C receptacle carrying power nets on A6/A7 (must NOT pair)
    bad_typec_pads = [
        _pad("A6", "VBUS", 0.0, 0.0),
        _pad("B6", "VBUS", 0.0, 1.0),
        _pad("A7", "GND", 0.5, 0.0),
        _pad("B7", "GND", 0.5, 1.0),
    ]
    comps = {
        "J10": {"pkg": "USB_Type-C_16P_SMD", "x": 0.0, "y": 0.0, "pads": typec_pads},
        "U10": {"pkg": "BGA-100_P0.80", "x": 10.0, "y": 0.0, "pads": bga_pads},
        "J11": {"pkg": "USB-C-16P", "x": -10.0, "y": 0.0, "pads": bad_typec_pads},
    }
    tracks = [
        {"id": "t1", "layer": "TOP", "net": "DPA_1", "w": 0.2, "pts": [[-1.5, 0.0], [-1.5, -5.0]]},
        {"id": "t2", "layer": "TOP", "net": "DMA_1", "w": 0.2, "pts": [[-1.0, 0.0], [-1.0, -5.0]]},
        {"id": "t3", "layer": "TOP", "net": "BUS_A", "w": 0.2, "pts": [[10.0, 0.0], [15.0, 0.0]]},
        {"id": "t4", "layer": "TOP", "net": "BUS_B", "w": 0.2, "pts": [[10.8, 0.0], [15.0, 0.8]]},
        {"id": "t5", "layer": "TOP", "net": "VBUS", "w": 0.5, "pts": [[-10.0, 0.0], [-10.0, -5.0]]},
        {"id": "t6", "layer": "TOP", "net": "GND", "w": 0.5, "pts": [[-9.5, 0.0], [-9.5, -5.0]]},
    ]
    detected = set(auto_detect_diff_pairs(_board(comps, tracks=tracks)))
    assert ("DPA_1", "DMA_1") in detected
    assert ("BUS_A", "BUS_B") not in detected and ("BUS_B", "BUS_A") not in detected
    assert ("VBUS", "GND") not in detected and ("GND", "VBUS") not in detected


def test_structural_numeric_typec_shell_and_dual_face_detection() -> None:
    # Generic numeric-pin USB-C footprint WITHOUT literal "TYPE-C" / "USB-C" in pkg
    numeric_pads = [
        _pad("1", "GND", -3.0, 0.0),
        _pad("2", "$9N100", -2.4, 0.0),  # anonymous VBUS-like net
        _pad("3", "", -1.8, 0.0),
        _pad("4", "CC_1", -1.2, 0.0),
        _pad("5", "HS_D-_IO11", -0.6, 0.0),
        _pad("6", "HS_D+_IO12", 0.0, 0.0),
        _pad("7", "HS_D-_IO11", 0.6, 0.0),
        _pad("8", "HS_D+_IO12", 1.2, 0.0),
        _pad("9", "", 1.8, 0.0),
        _pad("10", "CC_2", 2.4, 0.0),
        _pad("11", "$9N100", 3.0, 0.0),
        _pad("12", "GND", 3.6, 0.0),
        _pad("13", "GND", -3.6, 1.5, th=True),
        _pad("14", "GND", 3.6, 1.5, th=True),
        _pad("15", "GND", -3.6, -1.5, th=True),
        _pad("16", "GND", 3.6, -1.5, th=True),
    ]
    # Negative 1: USB-A 3.0 style connector (>=10 pads, no 2+2 dup signal pairs)
    usba_pads = [_pad(str(i), f"SIG_{i}", float(i), 0.0) for i in range(1, 10)] + [
        _pad("10", "SHIELD", -1.0, 0.0, th=True),
        _pad("11", "SHIELD", 10.0, 0.0, th=True),
        _pad("12", "GND", -2.0, 0.0),
        _pad("13", "GND", 11.0, 0.0),
    ]
    # Negative 2: Non-USB IC with duplicated non-power pairs
    ic_pads = [
        _pad("1", "NET_A", 0.0, 0.0),
        _pad("2", "NET_A", 0.5, 0.0),
        _pad("3", "NET_B", 1.0, 0.0),
        _pad("4", "NET_B", 1.5, 0.0),
    ] + [_pad(str(i), f"IO_{i}", float(i), 1.0) for i in range(5, 13)]

    assert _is_typec_receptacle("USB-SMD_GENERIC-16P", numeric_pads) is True
    assert _is_typec_receptacle("USB-3.0-A-TH_GENERIC", usba_pads) is False
    assert _is_typec_receptacle("QFN-12_L3x3", ic_pads) is False
    assert _is_typec_receptacle("USB-SMD_GENERIC-6P", numeric_pads[:6]) is False

    # End-to-end check_diff_pairs catches BOTH shell via AND cross-face/dual-face launch
    comps = {
        "J10": {
            "pkg": "USB-SMD_GENERIC-16P",
            "x": 0.0,
            "y": 0.0,
            "aoutline": [[-4.0, -3.0], [4.0, -3.0], [4.0, 3.0], [-4.0, 3.0]],
            "pads": numeric_pads,
        },
        "U10": {
            "pkg": "QFN-24",
            "x": 0.0,
            "y": -10.0,
            "pads": [
                _pad("1", "HS_D+_IO12", 0.2, -10.0),
                _pad("2", "HS_D-_IO11", -0.2, -10.0),
            ],
        },
    }
    tracks = [
        # D+ launches from pin 6 (x=0.0), bridges to pin 8 (x=1.2)
        {"id": "tp_m", "layer": "TOP", "net": "HS_D+_IO12", "w": 0.2, "pts": [[0.0, 0.0], [0.2, -10.0]]},
        {"id": "tp_b", "layer": "TOP", "net": "HS_D+_IO12", "w": 0.2, "pts": [[0.0, 0.0], [1.2, 0.0]]},
        # D- launches from pin 5 (x=-0.6), bridges via long U-detour to pin 7 (x=0.6)
        {"id": "tn_m", "layer": "TOP", "net": "HS_D-_IO11", "w": 0.2, "pts": [[-0.6, 0.0], [-0.2, -10.0]]},
        {"id": "tn_b", "layer": "TOP", "net": "HS_D-_IO11", "w": 0.2, "pts": [[-0.6, 0.0], [-0.6, 2.0], [0.6, 2.0], [0.6, 0.0]]},
    ]
    vias = [
        {"id": "v_sig", "x": 2.0, "y": 1.0, "d": 0.5, "h": 0.25, "net": "LED_CTL", "l1": "TOP", "l2": "BOT"},
        {"id": "v_gnd", "x": -2.0, "y": 1.0, "d": 0.5, "h": 0.25, "net": "GND", "l1": "TOP", "l2": "BOT"},
    ]
    res = check_diff_pairs(_board(comps, tracks=tracks, vias=vias), None, auto=True)
    assert res["pair_count"] == 1
    pr = res["pairs"][0]
    assert pr["is_typec_dual_face"] is True
    assert pr["typec_connector"] == "J10"
    assert pr["typec"]["pin_mode"] == "numeric"
    # GND via MUST be ignored, non-GND shell via MUST be flagged
    shell_hits = [f for f in res["findings"] if f["kind"] == "TYPEC_VIA_IN_SHELL"]
    assert len(shell_hits) == 1 and shell_hits[0]["via_id"] == "v_sig"
    # Same-face skew from pin-7 bridge detour MUST be flagged
    assert any(f["kind"] == "DIFF_SKEW" for f in res["findings"])


def test_unmatched_branch_skew_detection_and_guards(tmp_path: Path) -> None:
    def _make_board(n_loop_extra_mm: float, net_p: str = "SNS+1", net_n: str = "SNS-1") -> dict:
        comps = {
            "U10": {
                "pkg": "TSSOP-16",
                "x": 0.0,
                "y": 0.0,
                "pads": [_pad("1", net_p, -0.5, 0.0), _pad("2", net_n, 0.5, 0.0)],
            },
            "C10": {
                "pkg": "C0402",
                "x": 0.0,
                "y": 2.5,
                "pads": [_pad("1", net_p, -0.5, 2.5), _pad("2", net_n, 0.5, 2.5)],
            },
            "R10": {
                "pkg": "R0603",
                "x": -2.0,
                "y": 5.0,
                "pads": [_pad("1", net_p, -2.0, 5.0), _pad("2", "SRC_P", -3.0, 5.0)],
            },
            "R11": {
                "pkg": "R0603",
                "x": 2.0,
                "y": 5.0,
                "pads": [_pad("1", net_n, 2.0, 5.0), _pad("2", "SRC_N", 3.0, 5.0)],
            },
        }
        tracks = [
            # Perfectly matched e2e trunk C10 <-> U10 (2.50 mm each, e2e skew = 0.00 mm)
            {"id": "tp_e2e", "layer": "TOP", "net": net_p, "w": 0.15, "pts": [[-0.5, 0.0], [-0.5, 2.5]]},
            {"id": "tn_e2e", "layer": "TOP", "net": net_n, "w": 0.15, "pts": [[0.5, 0.0], [0.5, 2.5]]},
            # Positive unshared branch C10.1 -> R10.1
            {"id": "tp_br", "layer": "TOP", "net": net_p, "w": 0.15, "pts": [[-0.5, 2.5], [-0.5, 5.0], [-2.0, 5.0]]},
            # Negative unshared branch C10.2 -> R11.1 (with optional extra serpentine loop)
            {
                "id": "tn_br",
                "layer": "TOP",
                "net": net_n,
                "w": 0.15,
                "pts": (
                    [[0.5, 2.5], [0.5, 5.0], [2.0, 5.0]]
                    if n_loop_extra_mm <= 0
                    else [
                        [0.5, 2.5],
                        [0.5, 5.0],
                        [0.5, 5.0 + n_loop_extra_mm / 2.0],
                        [2.0, 5.0 + n_loop_extra_mm / 2.0],
                        [2.0, 5.0],
                    ]
                ),
            },
        ]
        return _board(comps, tracks=tracks)

    # 1. Symmetric branches -> 0 findings, total_length_delta_mm == 0
    res_sym = check_diff_pairs(_make_board(0.0), None, auto=True)
    assert res_sym["pair_count"] == 1
    assert res_sym["pairs"][0]["total_length_delta_mm"] == 0.0
    assert not any(f["kind"] == "DIFF_UNMATCHED_BRANCH_SKEW" for f in res_sym["findings"])

    # 2. Moderate unmatched branch mismatch (0.60 mm) -> MEDIUM
    res_med = check_diff_pairs(_make_board(0.6), None, auto=True)
    ub_med = [f for f in res_med["findings"] if f["kind"] == "DIFF_UNMATCHED_BRANCH_SKEW"]
    assert len(ub_med) == 1 and ub_med[0]["severity"] == "MEDIUM"

    # 3. Severe unmatched branch loop (6.0 mm) -> HIGH via CLI too (exit code 2 on ok=False)
    bp = tmp_path / "branch.json"
    op = tmp_path / "diff_out.json"
    bp.write_text(json.dumps(_make_board(6.0)), encoding="utf-8")
    assert cli_main(["diff-check", str(bp), "--auto", "-o", str(op)]) == 2
    rep_hi = json.loads(op.read_text(encoding="utf-8"))
    ub_hi = [f for f in rep_hi["findings"] if f["kind"] == "DIFF_UNMATCHED_BRANCH_SKEW"]
    assert len(ub_hi) == 1 and ub_hi[0]["severity"] == "HIGH"
    assert abs(rep_hi["pairs"][0]["total_length_delta_mm"]) > 5.0
    assert rep_hi["pairs"][0]["skew_mm"] == 0.0
    assert ub_hi[0]["metrics"]["unshared_refs_p"] == ["R10"]
    assert ub_hi[0]["metrics"]["unshared_refs_n"] == ["R11"]

    # 4. Power-named pair (explicit --pair) MUST be excluded by non-signal guard
    res_pwr = check_diff_pairs(_make_board(6.0, net_p="VIN_A", net_n="VIN_B"), None, pairs=[("VIN_A", "VIN_B")])
    assert not any(f["kind"] == "DIFF_UNMATCHED_BRANCH_SKEW" for f in res_pwr["findings"])
