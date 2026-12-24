"""Unit tests for 2026-12-24 silkscreen ownership, double-mirror & collision audit (``pcbtwin silk-audit``)."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from pcbtwin.checks.silk_audit import audit_silkscreen
from pcbtwin.cli import main as cli_main
from pcbtwin.core.easyeda import build as load_easyeda_board


def _make_sample_board() -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": {
            "R1": {
                "pkg": "R0402",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "N1", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": -0.5, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": -0.5, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "GND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": 0.5, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": 0.5, "ly": 0.0, "lrot": 0.0},
                ],
                "designator_label": {
                    "text": "R1",
                    "visible": True,
                    "side": "TOP",
                    "x": 0.0,
                    "y": 0.85,
                    "rot": 0.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
            },
            "R2": {
                "pkg": "R0402",
                "side": "TOP",
                "x": 0.0,
                "y": 2.4,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "N2", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": -0.5, "ay": 2.4, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": -0.5, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "GND", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": 0.5, "ay": 2.4, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": 0.5, "ly": 0.0, "lrot": 0.0},
                ],
                "designator_label": {
                    "text": "R2",
                    "visible": True,
                    "side": "TOP",
                    "x": 0.0,
                    "y": 3.25,
                    "rot": 0.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
            },
            "C1": {
                "pkg": "C0402",
                "side": "BOT",
                "x": 4.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "VCC", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 3.5, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": -0.5, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "GND", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 4.5, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.5, "h": 0.6, "lx": 0.5, "ly": 0.0, "lrot": 0.0},
                ],
                "designator_label": {
                    "text": "C1",
                    "visible": True,
                    "side": "BOT",
                    "x": 4.0,
                    "y": -0.85,
                    "rot": 0.0,
                    "font_size_mm": 0.8,
                    "stroke_width_mm": 0.15,
                    "origin": "CENTER_MIDDLE",
                    "mirror": False,
                },
            },
        },
        "silk_texts": [
            {
                "id": "s1",
                "text": "REV A",
                "visible": True,
                "side": "BOT",
                "x": -5.0,
                "y": -5.0,
                "rot": 0.0,
                "font_size_mm": 1.0,
                "stroke_width_mm": 0.15,
                "origin": "CENTER_MIDDLE",
                "mirror": False,
            }
        ],
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_clean_board_passes_silk_audit():
    board = _make_sample_board()
    res = audit_silkscreen(board)
    assert res["ok"] is True
    assert res["error_count"] == 0
    assert res["warning_count"] == 0
    assert res["designators_visible"] == 3


def test_detects_bottom_double_mirror_and_wrong_side():
    board = _make_sample_board()
    board["comps"]["C1"]["designator_label"]["mirror"] = True
    board["silk_texts"][0]["mirror"] = True
    board["comps"]["R2"]["designator_label"]["side"] = "BOT"

    res = audit_silkscreen(board)
    assert res["ok"] is False
    assert res["by_rule"].get("SILK_BOTTOM_DOUBLE_MIRROR") == 2
    assert res["by_rule"].get("SILK_WRONG_SIDE") == 1


def test_detects_ambiguous_owner_too_far_and_overlaps():
    board = _make_sample_board()
    board["comps"]["R1"]["designator_label"]["y"] = 2.0
    # Move C1's BOT label onto C1's BOT pad (isolated on BOT side -> SILK_PAD_OVERLAP without TOP text collision)
    board["comps"]["C1"]["designator_label"]["x"] = 3.5
    board["comps"]["C1"]["designator_label"]["y"] = 0.0
    # Collide a TOP string directly with R1's relocated TOP label -> exact 1 SILK_TEXT_OVERLAP pair
    board["silk_texts"].append(
        {
            "id": "s2",
            "text": "TP",
            "visible": True,
            "side": "TOP",
            "x": 0.0,
            "y": 2.0,
            "rot": 0.0,
            "font_size_mm": 0.8,
            "stroke_width_mm": 0.15,
            "origin": "CENTER_MIDDLE",
            "mirror": False,
        }
    )

    res = audit_silkscreen(board, max_owner_dist_mm=1.0)
    assert res["ok"] is False
    assert res["by_rule"].get("SILK_TOO_FAR") == 1
    assert res["by_rule"].get("SILK_AMBIGUOUS_OWNER") == 1
    assert res["by_rule"].get("SILK_PAD_OVERLAP") >= 1
    assert res["by_rule"].get("SILK_TEXT_OVERLAP") == 1


def test_easyeda_epro2_extracts_silk_labels_and_cli_runs(tmp_path: Path):
    fp_uuid = "fp_r0402"
    fp_stream = "\n".join(
        [
            '{"type":"DOCHEAD","version":"1.2"}||{"docType":"FOOTPRINT","title":"R0402_TEST","uuid":"fp_r0402"}',
            '{"type":"CANVAS","id":"c0"}||{"originX":0,"originY":0,"unit":"mil"}',
            '{"type":"PAD","id":"p1"}||{"layerId":1,"num":"1","centerX":-20,"centerY":0,"padAngle":0,"defaultPad":{"padType":"RECT","width":20,"height":24},"hole":{}}',
            '{"type":"PAD","id":"p2"}||{"layerId":1,"num":"2","centerX":20,"centerY":0,"padAngle":0,"defaultPad":{"padType":"RECT","width":20,"height":24},"hole":{}}',
        ]
    )
    pcb_stream = "\n".join(
        [
            '{"type":"DOCHEAD","version":"1.2"}||{"docType":"PCB","uuid":"pcb_1"}',
            '{"type":"CANVAS","id":"cv"}||{"originX":0,"originY":0,"unit":"mm"}',
            '{"type":"LAYER","id":"1"}||{"id":1,"name":"TopLayer","type":"SIGNAL","use":true}',
            '{"type":"LAYER","id":"2"}||{"id":2,"name":"BottomLayer","type":"SIGNAL","use":true}',
            '{"type":"LINE","id":"ol1"}||{"layerId":11,"startX":0,"startY":0,"endX":400,"endY":0,"width":4}',
            '{"type":"LINE","id":"ol2"}||{"layerId":11,"startX":400,"startY":0,"endX":400,"endY":400,"width":4}',
            '{"type":"LINE","id":"ol3"}||{"layerId":11,"startX":400,"startY":400,"endX":0,"endY":400,"width":4}',
            '{"type":"LINE","id":"ol4"}||{"layerId":11,"startX":0,"startY":400,"endX":0,"endY":0,"width":4}',
            '{"type":"COMPONENT","id":"cmp1"}||{"layerId":2,"x":200,"y":200,"angle":0}',
            '{"type":"ATTR","id":"a1"}||{"parentId":"cmp1","layerId":4,"x":200,"y":235,"key":"Designator","value":"R10","valueVisible":true,"fontSize":32,"strokeWidth":6,"origin":"CENTER_MIDDLE","angle":0,"mirror":true}',
            f'{{"type":"ATTR","id":"a2"}}||{{"parentId":"cmp1","key":"Footprint","value":"{fp_uuid}"}}',
            '{"type":"STRING","id":"st1"}||{"layerId":3,"x":100,"y":100,"text":"3S 12.6V MAX","fontSize":45,"strokeWidth":7,"origin":"CENTER_MIDDLE","angle":0,"mirror":false}',
        ]
    )
    epro2_path = tmp_path / "mini.epro2"
    with zipfile.ZipFile(epro2_path, "w") as zf:
        zf.writestr("project.epru", fp_stream + "\n" + pcb_stream + "\n")

    board = load_easyeda_board(epro2_path)
    assert "R10" in board["comps"]
    lbl = board["comps"]["R10"]["designator_label"]
    assert lbl["side"] == "BOT"
    assert lbl["mirror"] is True
    assert len(board.get("silk_texts", [])) == 1

    out_json = tmp_path / "silk_report.json"
    rc = cli_main(["silk-audit", str(epro2_path), "-o", str(out_json)])
    assert rc == 2  # error due to SILK_BOTTOM_DOUBLE_MIRROR
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep["by_rule"]["SILK_BOTTOM_DOUBLE_MIRROR"] == 1
