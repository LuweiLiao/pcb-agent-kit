"""Synthetic unit and CLI tests for dimension-prefixed IC package pin-count parsing."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pcbtwin.checks.net_audit import _IC_PIN_COUNT_RE, scan_craft_defects
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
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


def _board(comps: dict, vias: list, regions: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-15.0, -15.0], [15.0, -15.0], [15.0, 15.0], [-15.0, 15.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": comps,
        "tracks": [],
        "arcs": [],
        "vias": vias,
        "regions": list(regions or []),
    }


@pytest.mark.parametrize(
    ("pkg", "expected"),
    [
        ("U-DFN2020-6_L2.0-W2.0-P0.65-BL-EP", "6"),
        ("PDFN3333-8_L3.1-W3.2-P0.65-LS3.4-BL", "8"),
        ("DFN2510-10", "10"),
        ("WDFN2020-6", "6"),
        ("UDFN1616-8", "8"),
        ("DFN-8", "8"),
        ("DFN3030_10_EP", "10"),
        ("QFN4040-24-EP", "24"),
        ("QFN-64_L9.0-W9.0", "64"),
        ("QFN16_3x3", "16"),
        ("QFN100_14x14", "100"),
        ("USIP-6", "6"),
        ("SILK-8", None),
        ("R0402", None),
        ("C0603", None),
        ("R0805", None),
    ],
)
def test_ic_pin_count_regex_skips_body_dimension_prefix(pkg: str, expected: str | None) -> None:
    m = _IC_PIN_COUNT_RE.search(pkg)
    assert (m.group(1) if m else None) == expected


def test_dimension_prefixed_dfn_ep_exempt_and_non_ep_and_discretes_protected() -> None:
    comps = {
        "U10": {
            "pkg": "U-DFN2020-6_L2.0-W2.0-P0.65-BL-EP",
            "x": -6.0,
            "y": 0.0,
            "pads": [
                # Exposed thermal pad (pin 7 > true pin count 6, 0.90 x 1.70 = 1.53 mm^2) -> EXEMPT
                _pad("7", "GND", -6.0, 0.0, 0.90, 1.70),
                # Regular peripheral signal pin (pin 3 <= 6) -> MUST STILL TRIGGER HIGH
                _pad("3", "SIG_A", -7.2, 0.0, 0.35, 0.80),
            ],
        },
        "Q10": {
            "pkg": "PDFN3333-8_L3.1-W3.2-P0.65-LS3.4-BL",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                # Exposed drain/thermal tab (pin 9 > true pin count 8, 2.00 x 2.60 = 5.20 mm^2) -> EXEMPT
                _pad("9", "PWR_A", 0.0, 0.0, 2.00, 2.60),
                # Small signal gate pin (pin 4 <= 8) -> MUST STILL TRIGGER HIGH
                _pad("4", "GATE_A", -1.5, -1.5, 0.40, 0.70),
            ],
        },
        "U11": {
            "pkg": "DFN2020-6-EP",
            "x": 6.0,
            "y": 0.0,
            "pads": [
                # pin 7 > 6 but pad area below 1.50 mm^2 compact EP gate (0.50 x 0.80 = 0.40 mm^2) -> MUST TRIGGER HIGH
                _pad("7", "GND", 6.0, 0.0, 0.50, 0.80),
            ],
        },
        "R10": {
            "pkg": "R0402",
            "x": -6.0,
            "y": 6.0,
            "pads": [_pad("1", "SIG_B", -6.0, 6.0, 0.55, 0.60)],
        },
        "C10": {
            "pkg": "C0603",
            "x": 0.0,
            "y": 6.0,
            "pads": [_pad("1", "PWR_A", 0.0, 6.0, 0.80, 0.90)],
        },
        "R11": {
            "pkg": "R0805",
            "x": 6.0,
            "y": 6.0,
            "pads": [_pad("1", "SIG_C", 6.0, 6.0, 1.00, 1.25)],
        },
    }
    vias = [
        [-6.0, -0.35, 0.36, 0.20, "GND", "TOP", "BOT"],
        [-6.0, 0.35, 0.36, 0.20, "GND", "TOP", "BOT"],
        [-7.2, 0.0, 0.36, 0.20, "SIG_A", "TOP", "BOT"],
        [0.0, 0.0, 0.45, 0.25, "PWR_A", "TOP", "BOT"],
        [-1.5, -1.5, 0.36, 0.20, "GATE_A", "TOP", "BOT"],
        [6.0, 0.0, 0.36, 0.20, "GND", "TOP", "BOT"],
        [-6.0, 6.0, 0.36, 0.20, "SIG_B", "TOP", "BOT"],
        [0.0, 6.0, 0.36, 0.20, "PWR_A", "TOP", "BOT"],
        [6.0, 6.0, 0.36, 0.20, "SIG_C", "TOP", "BOT"],
    ]
    regions = [
        ["L2", "GND", [[-14.0, -14.0], [14.0, -14.0], [14.0, 14.0], [-14.0, 14.0]], []],
        ["L3", "PWR_A", [[-4.0, -4.0], [4.0, -4.0], [4.0, 8.0], [-4.0, 8.0]], []],
    ]
    b = _board(comps, vias, regions)
    rep = scan_craft_defects(b, None, skip_nets=set())
    vip = [f for f in rep["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"]
    vip_pads = {f["ids"][1] for f in vip}
    assert all(f["severity"] == "HIGH" for f in vip)
    assert "U10.7" not in vip_pads
    assert "Q10.9" not in vip_pads
    assert vip_pads == {"U10.3", "Q10.4", "U11.7", "R10.1", "C10.1", "R11.1"}


def test_dimension_prefixed_dfn_ep_cli_audit(tmp_path: Path) -> None:
    comps = {
        "U20": {
            "pkg": "WDFN2020-6_EP",
            "x": -3.0,
            "y": 0.0,
            "pads": [
                _pad("7", "GND", -3.0, 0.0, 0.90, 1.70),
                _pad("1", "SIG_X", -4.2, 0.0, 0.35, 0.80),
            ],
        },
        "C20": {
            "pkg": "C0603",
            "x": 3.0,
            "y": 0.0,
            "pads": [_pad("1", "GND", 3.0, 0.0, 0.80, 0.90)],
        },
    }
    vias = [
        [-3.0, 0.0, 0.36, 0.20, "GND", "TOP", "BOT"],
        [-4.2, 0.0, 0.36, 0.20, "SIG_X", "TOP", "BOT"],
        [3.0, 0.0, 0.36, 0.20, "GND", "TOP", "BOT"],
    ]
    regions = [["L2", "GND", [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]], []]]
    bp = tmp_path / "board_dfn.json"
    op = tmp_path / "audit.json"
    bp.write_text(json.dumps(_board(comps, vias, regions)), encoding="utf-8")
    rc = cli_main(["audit", str(bp), "--include-gnd", "-o", str(op)])
    assert rc == 0
    rep = json.loads(op.read_text(encoding="utf-8"))
    vip = [f for f in rep["findings"] if f["kind"] == "VIA_IN_PAD_NON_POFV"]
    assert {f["ids"][1] for f in vip} == {"U20.1", "C20.1"}
