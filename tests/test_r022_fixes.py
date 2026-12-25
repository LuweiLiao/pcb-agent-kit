"""Unit tests for Stage 4A R022 fixes:
- A-R022-1: RS-485 A/B differential pair auto-detection
- A-R022-2: exact PE/FG/SHIELD tokens in POWER_OR_GND_NET_RE (never PE\\d+ or PE_)
- A-R022-3: POURED thermal-relief spoke provenance preserving connectivity while
            suppressing phantom net_audit trace-craft defects
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from pcbtwin.checks._geom import (
    apply_drop_ad,
    is_power_or_gnd_net,
    iter_merged_primitives,
)
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.hv_creepage import _is_gnd_net
from pcbtwin.checks.net_audit import scan_craft_defects, scan_detour_audit
from pcbtwin.core import easyeda, route_check


def _smd_pad(pin: str, net: str, ax: float, ay: float, w: float = 0.8, h: float = 0.8, layer: str = "TOP") -> dict:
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


def _rect_board() -> dict:
    return {
        "layers": ["TOP", "L2", "BOT"],
        "outline": [[-25.0, -20.0], [25.0, -20.0], [25.0, 20.0], [-25.0, 20.0]],
        "cutouts": [],
        "comps": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


# ---------------------------------------------------------------------------
# A-R022-1: RS-485 _A / _B auto-detection
# ---------------------------------------------------------------------------


def test_a_r022_1_rs485_ab_auto_detect_and_negatives() -> None:
    positives = [
        ("ENC1_485_A", "ENC1_485_B"),
        ("ENC2_485_A", "ENC2_485_B"),
        ("RS485_A", "RS485_B"),
        ("RS485_1_A", "RS485_1_B"),
        ("RS-485-A", "RS-485-B"),
        ("MODBUS_485_A", "MODBUS_485_B"),
        ("485A", "485B"),
        ("RS485_A1", "RS485_B1"),
    ]
    negatives = [
        ("ENC1_A", "ENC1_B"),
        ("CH1_A", "CH1_B"),
        ("UART_A", "UART_B"),
        ("PHASE_A", "PHASE_B"),
        ("SIG_A", "SIG_B"),
        ("485_ADDR_A", "485_ADDR_B"),
        ("RS485_TX_A", "RS485_TX_B"),
        ("U485_A", "U485_B"),
    ]
    all_nets = [n for pair in positives + negatives for n in pair]
    detected = set(auto_detect_diff_pairs(all_nets))
    for p, n in positives:
        assert (p, n) in detected, f"Expected ({p}, {n}) detected, got {sorted(detected)}"
    for p, n in negatives:
        assert (p, n) not in detected and (n, p) not in detected, f"False positive on ({p}, {n})"

    board = _rect_board()
    board["comps"] = {
        "U1": {
            "pkg": "SOIC-8",
            "x": -10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "BUS1_485_A", -10.0, 0.5),
                _smd_pad("2", "BUS1_485_B", -10.0, -0.5),
            ],
        },
        "J1": {
            "pkg": "HDR-2",
            "x": 10.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "BUS1_485_A", 10.0, 0.5),
                _smd_pad("2", "BUS1_485_B", 10.0, -0.5),
            ],
        },
    }
    board["tracks"] = [
        ["TOP", "BUS1_485_A", -10.0, 0.5, 10.0, 0.5, 0.2],
        ["TOP", "BUS1_485_B", -10.0, -0.5, 10.0, -0.5, 0.2],
    ]
    rep = check_diff_pairs(board, None, auto=True)
    assert rep["pair_count"] == 1
    assert rep["pairs"][0]["net_p"] == "BUS1_485_A"
    assert rep["pairs"][0]["net_n"] == "BUS1_485_B"


# ---------------------------------------------------------------------------
# A-R022-2: exact PE / FG / SHIELD tokens (never PE\d+ or PE_ prefix)
# ---------------------------------------------------------------------------


def test_a_r022_2_exact_pe_fg_shield_and_gpio_guard() -> None:
    for net in ("PE", "pe", "FG", "fg", "SHIELD", "USB_SHIELD", "SHIELD_BOT", "CHASSIS_SHIELD", "ETH_SHIELD"):
        assert is_power_or_gnd_net(net) is True, f"Expected True for {net}"

    for net in (
        "PE0", "PE2", "PE3", "PE4", "PE5", "PE6", "PE15",
        "PE_GPIO", "PE_OUT", "PE_CLK", "PE_TX", "PE_SENSE",
        "SPI_PE", "UART_PE", "FG1", "FG_IO", "FG_OUT", "BAT_FG",
        "SHIELD_EN", "SHIELD_MON", "SHIELD_SW",
    ):
        assert is_power_or_gnd_net(net) is False, f"Expected False for {net}"

    # hv_creepage must keep PE/FG/SHIELD distinct from logic GND
    for net in ("PE", "FG", "SHIELD", "USB_SHIELD"):
        assert _is_gnd_net(net, set()) is False, f"{net} must not be classified as logic GND"
    assert _is_gnd_net("GND", set()) is True
    assert _is_gnd_net("AGND", set()) is True

    # Closed multi-anchor BOT PE chassis guard ring must NOT warn REDUNDANT_TRACE_LOOP
    # or dominate detour-audit; closed PE2 GPIO loop MUST still warn!
    board = _rect_board()
    board["comps"] = {
        "H1": {"pkg": "M3", "x": -10.0, "y": -10.0, "pads": [_smd_pad("1", "PE", -10.0, -10.0, 2.0, 2.0, "BOT")]},
        "H2": {"pkg": "M3", "x": 10.0, "y": -10.0, "pads": [_smd_pad("1", "PE", 10.0, -10.0, 2.0, 2.0, "BOT")]},
        "H3": {"pkg": "M3", "x": 10.0, "y": 10.0, "pads": [_smd_pad("1", "PE", 10.0, 10.0, 2.0, 2.0, "BOT")]},
        "H4": {"pkg": "M3", "x": -10.0, "y": 10.0, "pads": [_smd_pad("1", "PE", -10.0, 10.0, 2.0, 2.0, "BOT")]},
        "U1": {
            "pkg": "QFP",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _smd_pad("1", "PE2", -2.0, 0.0, 0.5, 0.5, "TOP"),
                _smd_pad("2", "PE2", 2.0, 0.0, 0.5, 0.5, "TOP"),
            ],
        },
    }
    board["tracks"] = [
        ["BOT", "PE", -10.0, -10.0, 10.0, -10.0, 0.5],
        ["BOT", "PE", 10.0, -10.0, 10.0, 10.0, 0.5],
        ["BOT", "PE", 10.0, 10.0, -10.0, 10.0, 0.5],
        ["BOT", "PE", -10.0, 10.0, -10.0, -10.0, 0.5],
        ["TOP", "PE2", -2.0, 0.0, 2.0, 0.0, 0.15],
        ["TOP", "PE2", 2.0, 0.0, 2.0, 3.0, 0.15],
        ["TOP", "PE2", 2.0, 3.0, -2.0, 3.0, 0.15],
        ["TOP", "PE2", -2.0, 3.0, -2.0, 0.0, 0.15],
    ]
    fab = check_fab_dfm(board, None)
    loops = [v for v in fab["violations"] if v["type"] == "REDUNDANT_TRACE_LOOP"]
    assert [v["net"] for v in loops] == ["PE2"]

    det = scan_detour_audit(board, None)
    assert all(row["net"] != "PE" for row in det.get("flagged", []))
    det_no_pwr = scan_detour_audit(board, None, skip_power=True)
    assert all(row["net"] != "PE" for row in det_no_pwr.get("nets", []))


# ---------------------------------------------------------------------------
# A-R022-3: POURED thermal-relief spoke provenance
# ---------------------------------------------------------------------------


def _epru_line(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def _rect_ring(x0: float, y0: float, x1: float, y1: float) -> list:
    return [x0, y0, "L", x1, y0, x1, y1, x0, y1, x0, y0]


def test_a_r022_3_thermal_spoke_provenance_and_audit(tmp_path: Path) -> None:
    # Board outline 0..1000 mil -> center (500, 500) mil = (12.7, 12.7) mm.
    # Pad 1 (U1.1) sits at (500, 500) mil, isolated from solid GND pour x=600..900 mil.
    # Connected solely via fill=False thermal-relief spokes containing duplicate/width-jump/acute shapes.
    fp_doc = [
        _epru_line("DOCHEAD", "dh_fp", 1, {"docType": "FOOTPRINT", "uuid": "fp_1"}),
        _epru_line("META", "meta_fp", 2, {"title": "FP_1"}),
        _epru_line(
            "PAD",
            "fp1",
            3,
            {
                "layerId": 1,
                "num": "1",
                "centerX": 0.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 40.0, "height": 40.0},
            },
        ),
    ]
    pcb_doc = [
        _epru_line("DOCHEAD", "dh_pcb", 1, {"docType": "PCB", "uuid": "pcb_spoke_prov"}),
        _epru_line("META", "meta_pcb", 2, {"title": "SpokeProvTest"}),
        _epru_line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _epru_line("LAYER", '["LAYER",2]', 4, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bot", "use": True}),
        _epru_line("POLY", "bo", 5, {"layerId": 11, "polyType": "BOARD_OUTLINE", "path": _rect_ring(0, 0, 1000, 1000)}),
        _epru_line("COMPONENT", "c1", 6, {"layerId": 1, "x": 500.0, "y": 500.0, "angle": 0.0}),
        _epru_line("ATTR", "a1d", 7, {"parentId": "c1", "key": "Designator", "value": "U1"}),
        _epru_line("ATTR", "a1f", 8, {"parentId": "c1", "key": "Footprint", "value": "fp_1"}),
        _epru_line("PAD_NET", "pn1", 9, {"componentId": "c1", "padNum": "1", "netName": "GND"}),
        # Regular duplicate LINE tracks on SIG_A -> MUST still be flagged by scan_craft_defects
        _epru_line("LINE", "ln1", 10, {"layerId": 1, "netName": "SIG_A", "startX": 100.0, "startY": 200.0, "endX": 300.0, "endY": 200.0, "width": 8.0}),
        _epru_line("LINE", "ln2", 11, {"layerId": 1, "netName": "SIG_A", "startX": 100.0, "startY": 200.0, "endX": 300.0, "endY": 200.0, "width": 8.0}),
        # Solid GND pour (10*mil scale) + thermal spokes (duplicate, acute, width jump)
        _epru_line(
            "POUR",
            "p1",
            12,
            {
                "layerId": 1,
                "netName": "GND",
                "pourType": {"pourType": "SOLID", "fineness": 8},
                "path": [_rect_ring(400, 200, 900, 800)],
            },
        ),
        _epru_line(
            "POURED",
            '["POURED","p1"]',
            13,
            {
                "pourFill": [
                    {
                        "id": "solid0",
                        "fill": True,
                        "strokeWidth": 0,
                        "path": [_rect_ring(60, 20, 90, 80)],
                    },
                    {
                        "id": "spoke_dup",
                        "fill": False,
                        "strokeWidth": 1.0,
                        "path": [
                            [50, 50, "L", 62, 50],
                            [50, 50, "L", 62, 50],
                        ],
                    },
                    {
                        "id": "spoke_acute",
                        "fill": False,
                        "strokeWidth": 1.0,
                        "path": [[50, 50, "L", 60, 54]],
                    },
                    {
                        "id": "spoke_wide",
                        "fill": False,
                        "strokeWidth": 3.0,
                        "path": [[50, 50, "L", 56, 50]],
                    },
                ]
            },
        ),
    ]
    epro2 = tmp_path / "thermal_spoke_prov.epro2"
    with zipfile.ZipFile(epro2, "w") as zf:
        zf.writestr("proj.epru", "\n".join(fp_doc + pcb_doc) + "\n")

    board = easyeda.build(epro2)
    spoke_idxs = board.get("thermal_spoke_indices") or []
    assert len(spoke_idxs) == board["stats"]["thermal_spokes_decoded"] == 4
    # Every track stays a strict 7-element list for backwards compatibility
    assert all(isinstance(t, list) and len(t) == 7 for t in board["tracks"])

    # Provenance survives iter_merged_primitives and apply_drop_ad index remapping
    merged_tr, _v, _a, _r = iter_merged_primitives(board, None)
    assert sum(1 for t in merged_tr if t.get("kind") == "thermal_spoke") == 4
    regular_idx = next(i for i in range(len(board["tracks"])) if i not in set(spoke_idxs))
    b_drop, _r_drop = apply_drop_ad(board, {"drop_ad": {"tracks": [regular_idx]}})
    merged_drop, _v2, _a2, _r2 = iter_merged_primitives(b_drop, None)
    assert sum(1 for t in merged_drop if t.get("kind") == "thermal_spoke") == 4

    # Electrical connectivity preserved: 0 open connections, 0 dead copper islands
    ck = route_check.check(board, None)
    assert ck["summary"]["open_connections"] == 0
    aud = scan_craft_defects(board, None, skip_nets=set())
    gnd_kinds = [f["kind"] for f in aud["findings"] if f["net"] == "GND"]
    assert "DEAD_COPPER_ISLAND" not in gnd_kinds
    for banned_spoke_kind in (
        "DUPLICATE_SEGMENT",
        "WIDTH_BULGE",
        "ACUTE_JUNCTION",
        "NON_45_SEGMENT",
        "TINY_SEG",
        "OBLIQUE_PAD_EXIT",
        "PAD_ACUTE_NOTCH",
    ):
        assert banned_spoke_kind not in gnd_kinds, f"Unexpected spoke defect {banned_spoke_kind}: {gnd_kinds}"

    # Regular SIG_A duplicate track MUST still be flagged
    sig_kinds = [f["kind"] for f in aud["findings"] if f["net"] == "SIG_A"]
    assert "DUPLICATE_SEGMENT" in sig_kinds
