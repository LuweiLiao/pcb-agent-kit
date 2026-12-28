"""Synthetic unit and CLI tests for bounded keepout exit-chain BFS, numeric-pin Type-C diff-pair auto-detection, and vacuous silkscreen audit reporting."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.silk_audit import audit_silkscreen
from pcbtwin.cli import main as cli_main


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.5,
    h: float = 0.5,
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
    comps: dict | None = None,
    tracks: list | None = None,
    arcs: list | None = None,
    vias: list | None = None,
    keepouts: list | None = None,
    silk_texts: list | None = None,
) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "keepouts": list(keepouts or []),
        "comps": dict(comps or {}),
        "tracks": list(tracks or []),
        "arcs": list(arcs or []),
        "vias": list(vias or []),
        "regions": [],
        "silk_texts": list(silk_texts or []),
    }


def test_multihop_keepout_exit_chain_and_negative_guards() -> None:
    ko_copper = {
        "id": "ko_cop",
        "layer": "TOP",
        "kind": "PROHIBIT",
        "prohibit_types": ["COPPER"],
        "poly": [[-3.0, -2.0], [3.0, -2.0], [3.0, 2.0], [-3.0, 2.0]],
    }
    ko_track_strict = {
        "id": "ko_trk",
        "layer": "BOT",
        "kind": "PROHIBIT",
        "prohibit_types": ["TRACK"],
        "poly": [[-3.0, 5.0], [3.0, 5.0], [3.0, 9.0], [-3.0, 9.0]],
    }
    comps = {
        "Y10": {
            "pkg": "XTAL-4P",
            "x": 0.0,
            "y": 0.0,
            "pads": [
                _pad("1", "SIG_A", -1.0, 0.8, w=0.6, h=0.6, layer="TOP"),
                _pad("2", "SIG_B", 1.0, 0.0, w=0.6, h=0.6, layer="TOP"),
                _pad("3", "SIG_C", 0.0, 7.0, w=0.6, h=0.6, layer="BOT"),
            ],
        },
        "R40": {
            "pkg": "R0603",
            "x": -8.0,
            "y": 0.0,
            "pads": [
                _pad("1", "FOREIGN_N", -8.0, 1.0, layer="TOP"),
                _pad("2", "FOREIGN_N", 8.0, 1.0, layer="TOP"),
            ],
        },
    }

    # 1. Valid multi-hop chain on SIG_A:
    #    hop 1 (t1): (-1.0,0.0) -> (-1.0,0.7) [0.70 mm]
    #    hop 2 (t2): (-1.0,0.7) -> (-1.5,1.2) [0.7071 mm, cum=1.4071 mm]
    #    hop 3 (a_exit): single-ended chamfer arc centered at (-1.5, 2.0), r=0.8, sa=270..360 ->
    #                    exits north/east outside y=2.0 (cum <= 2.50 mm)
    # 2. Over-budget chain on SIG_B:
    #    hop 1 (tb1): (1.0,0.0) -> (1.0,0.8) [0.80 mm <= 2.0 -> INFO]
    #    hop 2 (tb2): (1.0,0.8) -> (2.0,0.8) [1.00 mm, cum=1.80 mm <= 2.5 -> INFO]
    #    hop 3 (tb3): (2.0,0.8) -> (2.0,-0.4) [1.20 mm, cum=3.00 mm > 2.5 -> ERROR!]
    # 3. Outside-grazing buffer track on SIG_A (both endpoints outside keepout) -> ERROR
    # 4. Re-entering track on SIG_A attached inside keepout (linear_parts == 2) -> ERROR
    # 5. Foreign through-track on FOREIGN_N -> ERROR
    # 6. Explicit PROHIBIT TRACK keepout multi-hop chain on SIG_C (BOT) -> ERROR
    tracks = [
        {"id": "t_a1", "layer": "TOP", "net": "SIG_A", "w": 0.2, "pts": [[-1.0, 0.8], [-1.0, 1.2]]},
        {"id": "t_a2", "layer": "TOP", "net": "SIG_A", "w": 0.2, "pts": [[-1.0, 1.2], [-1.3, 1.5]]},
        # Outside track whose half-width grazes y=2.0 edge without endpoints inside keepout
        {"id": "t_a_graze", "layer": "TOP", "net": "SIG_A", "w": 0.2, "pts": [[0.2, 2.03], [1.2, 2.03]]},
        # Re-entering track starting at (-1.3, 1.5), exiting at y=2.4, re-entering at x=-2.2, y=1.5
        {
            "id": "t_a_reenter",
            "layer": "TOP",
            "net": "SIG_A",
            "w": 0.15,
            "pts": [[-1.3, 1.5], [-1.3, 2.4], [-2.2, 2.4], [-2.2, 1.5]],
        },
        # Over-budget chain on SIG_B
        {"id": "t_b1", "layer": "TOP", "net": "SIG_B", "w": 0.2, "pts": [[1.0, 0.0], [1.0, 0.8]]},
        {"id": "t_b2", "layer": "TOP", "net": "SIG_B", "w": 0.2, "pts": [[1.0, 0.8], [2.0, 0.8]]},
        {"id": "t_b3", "layer": "TOP", "net": "SIG_B", "w": 0.2, "pts": [[2.0, 0.8], [2.0, -0.4]]},
        # Foreign track crossing ko_copper
        {"id": "t_foreign", "layer": "TOP", "net": "FOREIGN_N", "w": 0.2, "pts": [[-8.0, 1.0], [8.0, 1.0]]},
        # Different layer (L3) track touching (-1.0, 0.7) inside TOP keepout (ko_copper is TOP-only, add MULTI check below)
        # Explicit PROHIBIT TRACK keepout chain on BOT
        {"id": "t_c1", "layer": "BOT", "net": "SIG_C", "w": 0.2, "pts": [[0.0, 7.0], [0.0, 7.6]]},
        {"id": "t_c2", "layer": "BOT", "net": "SIG_C", "w": 0.2, "pts": [[0.0, 7.6], [0.6, 7.6]]},
    ]
    arcs = [
        # Single-ended chamfer arc from (-1.3, 1.5) curving up and out past y=2.0 (cum ~1.66 mm <= 2.50 mm)
        {"id": "a_a_exit", "layer": "TOP", "net": "SIG_A", "cx": -1.3, "cy": 2.1, "r": 0.6, "sa": 270.0, "ea": 360.0, "w": 0.2},
    ]
    res = check_fab_dfm(_board(comps=comps, tracks=tracks, arcs=arcs, keepouts=[ko_copper, ko_track_strict]), None, strict_keepout=True)
    by_id = {v["id"]: v for v in res["violations"]}
    for ok_id in ("t_a1", "t_a2", "a_a_exit", "t_b1", "t_b2"):
        assert by_id[ok_id]["type"] == "STARTER_PAD_KEEPOUT_EXIT", f"{ok_id} should be info exit: {by_id[ok_id]}"
        assert by_id[ok_id]["severity"] == "info"
    assert by_id["t_a2"]["chain_hop"] == 2
    assert by_id["a_a_exit"]["chain_hop"] == 3
    assert by_id["a_a_exit"]["exits_ko"] is True
    assert by_id["a_a_exit"]["chain_used_mm"] <= 2.5

    for err_id in ("t_a_graze", "t_a_reenter", "t_b3", "t_foreign", "t_c1", "t_c2"):
        assert by_id[err_id]["type"] == "COPPER_IN_KEEPOUT", f"{err_id} must stay error: {by_id[err_id]}"
        assert by_id[err_id]["severity"] == "error"

    # Cross-layer negative guard on a MULTI keepout (same net, different layer touching same XY)
    ko_multi = {**ko_copper, "id": "ko_m", "layer": "MULTI"}
    b_xl = _board(
        comps={"Y10": comps["Y10"]},
        tracks=[
            {"id": "t_top", "layer": "TOP", "net": "SIG_A", "w": 0.2, "pts": [[-1.0, 0.8], [-1.0, 1.2]]},
            {"id": "t_l3", "layer": "L3", "net": "SIG_A", "w": 0.2, "pts": [[-1.0, 1.2], [-2.5, 1.2]]},
        ],
        keepouts=[ko_multi],
    )
    res_xl = check_fab_dfm(b_xl, None, strict_keepout=True)
    xl_by_id = {v["id"]: v for v in res_xl["violations"]}
    assert xl_by_id["t_top"]["severity"] == "info"
    assert xl_by_id["t_l3"]["severity"] == "error"
    assert xl_by_id["t_l3"]["type"] == "COPPER_IN_KEEPOUT"


def test_numeric_typec_autodetect_extends_series_resistors_and_guards(tmp_path: Path) -> None:
    # 16-pin numeric Type-C receptacle with anonymous D+/D- nets on pins 5/7 & 6/8
    # and an anonymous outer power net on pins 2/11 (wide span = 5.4 mm > 4.0 mm).
    typec_pads = [
        _pad("1", "GND", -3.0, 0.0),
        _pad("2", "$7N900", -2.4, 0.0),
        _pad("3", "", -1.8, 0.0),
        _pad("4", "CC_A", -1.2, 0.0),
        _pad("5", "$7N101", -0.6, 0.0),
        _pad("6", "$7N102", 0.0, 0.0),
        _pad("7", "$7N101", 0.6, 0.0),
        _pad("8", "$7N102", 1.2, 0.0),
        _pad("9", "", 1.8, 0.0),
        _pad("10", "CC_B", 2.4, 0.0),
        _pad("11", "$7N900", 3.0, 0.0),
        _pad("12", "GND", 3.6, 0.0),
        _pad("13", "GND", -3.6, 1.4, th=True),
        _pad("14", "GND", 3.6, 1.4, th=True),
        _pad("15", "GND", -3.6, -1.4, th=True),
        _pad("16", "GND", 3.6, -1.4, th=True),
    ]
    comps = {
        "J20": {
            "pkg": "USB-C-16P-SMD",
            "x": 0.0,
            "y": 0.0,
            "aoutline": [[-4.0, -2.5], [4.0, -2.5], [4.0, 2.5], [-4.0, 2.5]],
            "pads": typec_pads,
        },
        "R30": {
            "pkg": "R0402",
            "value": "22R",
            "pads": [_pad("1", "$7N101", -0.6, -4.0), _pad("2", "GPIO_DA", -0.6, -5.0)],
        },
        "R31": {
            "pkg": "R0402",
            "value": "22R",
            "pads": [_pad("1", "$7N102", 0.0, -4.0), _pad("2", "GPIO_DB", 0.0, -5.0)],
        },
        "U20": {
            "pkg": "QFN-32",
            "pads": [_pad("10", "GPIO_DA", -0.6, -10.0), _pad("11", "GPIO_DB", 0.0, -10.0)],
        },
    }
    tracks = [
        {"id": "tn_a", "layer": "TOP", "net": "$7N101", "w": 0.2, "pts": [[-0.6, 0.0], [-0.6, -4.0]]},
        {"id": "tn_b", "layer": "TOP", "net": "$7N101", "w": 0.2, "pts": [[-0.6, 0.0], [0.6, 0.0]]},
        {"id": "tp_a", "layer": "TOP", "net": "$7N102", "w": 0.2, "pts": [[0.0, 0.0], [0.0, -4.0]]},
        {"id": "tp_b", "layer": "TOP", "net": "$7N102", "w": 0.2, "pts": [[0.0, 0.0], [1.2, 0.0]]},
        {"id": "t_ga", "layer": "TOP", "net": "GPIO_DA", "w": 0.2, "pts": [[-0.6, -5.0], [-0.6, -10.0]]},
        {"id": "t_gb", "layer": "TOP", "net": "GPIO_DB", "w": 0.2, "pts": [[0.0, -5.0], [0.0, -10.0]]},
        {"id": "t_pw", "layer": "TOP", "net": "$7N900", "w": 0.5, "pts": [[-2.4, 0.0], [3.0, 0.0]]},
    ]
    vias = [
        {"id": "v_sh", "net": "LED_ST", "x": 2.0, "y": 1.0, "d": 0.5, "h": 0.25, "l1": "TOP", "l2": "BOT"},
    ]
    b = _board(comps=comps, tracks=tracks, vias=vias)
    detected = auto_detect_diff_pairs(b)
    assert ("$7N101", "$7N102") in detected
    assert ("GPIO_DA", "GPIO_DB") in detected
    assert not any("$7N900" in p for p in detected)

    rep = check_diff_pairs(b, None, auto=True)
    assert rep["pair_count"] == 2
    by_pair = {(p["net_p"], p["net_n"]): p for p in rep["pairs"]}
    assert by_pair[("$7N101", "$7N102")]["is_typec_dual_face"] is True
    assert by_pair[("$7N101", "$7N102")]["typec"]["pin_mode"] == "numeric"
    assert any(f["kind"] == "TYPEC_VIA_IN_SHELL" and f["via_id"] == "v_sh" for f in rep["findings"])

    # Negative 1: already-paired connector MUST NOT grab leftover duplicate anonymous nets
    already_comps = {
        "J21": {
            "pkg": "USB-C-16P-SMD",
            "pads": [
                _pad("1", "GND", -3.0, 0.0),
                _pad("2", "$7N201", -1.5, 0.0),
                _pad("3", "$7N202", -1.2, 0.0),
                _pad("4", "$7N201", -0.9, 0.0),
                _pad("5", "USB_DP", -0.3, 0.0),
                _pad("6", "USB_DN", 0.3, 0.0),
                _pad("7", "USB_DP", 0.9, 0.0),
                _pad("8", "USB_DN", 1.5, 0.0),
                _pad("9", "$7N202", 1.8, 0.0),
                _pad("10", "GND", 3.0, 0.0),
            ],
        }
    }
    det_al = auto_detect_diff_pairs(
        [n for pd in already_comps["J21"]["pads"] for n in ([pd["net"]] if pd["net"] else [])],
        comps=already_comps,
    )
    assert det_al == [("USB_DP", "USB_DN")]

    # Negative 2: non-USB IC with tight 2+2 anonymous nets MUST NOT match
    ic_comps = {
        "U25": {
            "pkg": "QFN-16",
            "pads": [
                _pad("1", "$7N301", -0.5, 0.0),
                _pad("2", "$7N302", 0.0, 0.0),
                _pad("3", "$7N301", 0.5, 0.0),
                _pad("4", "$7N302", 1.0, 0.0),
            ] + [_pad(str(k), f"IO_{k}", float(k), 1.0) for k in range(5, 13)],
        }
    }
    assert auto_detect_diff_pairs(["$7N301", "$7N302"], comps=ic_comps) == []

    # Negative 3: 6-pin charging-only USB-C (< 10 pads) MUST NOT match
    small_usb = {
        "J22": {
            "pkg": "USB-C-6P",
            "pads": [
                _pad("1", "GND", -1.5, 0.0),
                _pad("2", "$7N401", -0.6, 0.0),
                _pad("3", "$7N402", 0.0, 0.0),
                _pad("4", "$7N401", 0.6, 0.0),
                _pad("5", "$7N402", 1.2, 0.0),
                _pad("6", "GND", 2.0, 0.0),
            ],
        }
    }
    assert auto_detect_diff_pairs(["$7N401", "$7N402"], comps=small_usb) == []

    # Negative 4: wide-span duplicate anonymous nets (> 4.0 mm) MUST NOT match
    wide_usb = {
        "J23": {
            "pkg": "USB-C-16P-SMD",
            "pads": [
                _pad("1", "$7N501", -3.0, 0.0),
                _pad("2", "$7N502", -2.5, 0.0),
                _pad("11", "$7N502", 2.5, 0.0),
                _pad("12", "$7N501", 3.0, 0.0),
            ] + [_pad(str(k), "", float(k) * 0.2, 1.0) for k in range(3, 11)],
        }
    }
    assert auto_detect_diff_pairs(["$7N501", "$7N502"], comps=wide_usb) == []

    # Negative 5: power-named / xtal-named duplicate nets on pins 5/7 & 6/8 MUST NOT match
    pwr_usb = {
        "J24": {
            "pkg": "USB-C-16P-SMD",
            "pads": [
                _pad("5", "VBUS", -0.6, 0.0),
                _pad("6", "XTAL_A", 0.0, 0.0),
                _pad("7", "VBUS", 0.6, 0.0),
                _pad("8", "XTAL_A", 1.2, 0.0),
            ] + [_pad(str(k), "", float(k) * 0.2, 1.0) for k in range(1, 5)] + [_pad(str(k), "", float(k) * 0.2, 1.5) for k in range(9, 15)],
        }
    }
    assert auto_detect_diff_pairs(["VBUS", "XTAL_A"], comps=pwr_usb) == []


def test_silk_audit_flags_vacuous_board_and_preserves_normal_checks(tmp_path: Path) -> None:
    # 1. Stripped / zero visible silkscreen board (even with hidden designators & hidden free text)
    b_empty = _board(
        comps={
            "R40": {
                "pkg": "R0603",
                "side": "TOP",
                "pads": [_pad("1", "NET_A", 0.0, 0.0), _pad("2", "NET_B", 1.5, 0.0)],
                "designator_label": {
                    "text": "R40",
                    "visible": False,
                    "side": "TOP",
                    "x": 0.75,
                    "y": -1.0,
                },
            }
        },
        silk_texts=[
            {"id": "s_hid", "text": "HIDDEN", "visible": False, "side": "TOP", "x": 0.0, "y": 5.0},
            {"id": "s_blank", "text": "   ", "visible": True, "side": "TOP", "x": 0.0, "y": 6.0},
        ],
    )
    res_empty = audit_silkscreen(b_empty)
    assert res_empty["ok"] is True
    assert res_empty["silk_checked"] is False
    assert res_empty["error_count"] == 0
    assert res_empty["warning_count"] == 0
    assert res_empty["info_count"] == 1
    assert res_empty["finding_count"] == 1
    assert res_empty["by_rule"] == {"NO_SILKSCREEN_DATA": 1}
    assert res_empty["findings"][0]["severity"] == "info"

    # CLI exits 0 and emits silk_checked=False + info_count=1
    bp = tmp_path / "empty_silk.json"
    op = tmp_path / "silk_out.json"
    bp.write_text(json.dumps(b_empty), encoding="utf-8")
    assert cli_main(["silk-audit", str(bp), "-o", str(op)]) == 0
    cli_rep = json.loads(op.read_text(encoding="utf-8"))
    assert cli_rep["silk_checked"] is False
    assert cli_rep["info_count"] == 1
    assert cli_rep["by_rule"] == {"NO_SILKSCREEN_DATA": 1}

    # 2. Visible free string only (0 visible designators) -> silk_checked=True, no NO_SILKSCREEN_DATA
    b_free_only = _board(
        silk_texts=[
            {"id": "s_vis", "text": "REV 1.0", "visible": True, "side": "TOP", "x": 5.0, "y": 5.0},
        ]
    )
    res_free = audit_silkscreen(b_free_only)
    assert res_free["ok"] is True
    assert res_free["silk_checked"] is True
    assert res_free["info_count"] == 0
    assert "NO_SILKSCREEN_DATA" not in res_free["by_rule"]

    # 3. Visible designator only (0 free strings) -> silk_checked=True, no NO_SILKSCREEN_DATA
    b_des_only = _board(
        comps={
            "R40": {
                "pkg": "R0603",
                "side": "TOP",
                "pads": [_pad("1", "NET_A", 0.0, 0.0), _pad("2", "NET_B", 1.5, 0.0)],
                "designator_label": {
                    "text": "R40",
                    "visible": True,
                    "side": "TOP",
                    "x": 0.75,
                    "y": -1.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
            }
        }
    )
    res_des = audit_silkscreen(b_des_only)
    assert res_des["ok"] is True
    assert res_des["silk_checked"] is True
    assert res_des["info_count"] == 0
    assert "NO_SILKSCREEN_DATA" not in res_des["by_rule"]
