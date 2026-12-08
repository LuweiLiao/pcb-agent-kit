"""Unit and CLI tests for pcbtwin schematic 11-rule geometry collision audit and EasyEDA Pro JS helpers."""
from __future__ import annotations

import json

from PIL import Image

from pcbtwin.checks import audit_schematic_geometry, audit_schematic_page, render_redpen_overlay
from pcbtwin.cli import main
from pcbtwin.sync import build_sch_dump_js, build_sch_engine_js, build_sch_polish_js


def _make_clean_page() -> dict:
    """Build a cleanly laid out A4 modular schematic page that must pass all 11 rules with 0 issues."""
    return {
        "schematic": "MainBoard_SCH",
        "pageIndex": 1,
        "pageName": "01_Power_Clean",
        "comps": [
            {
                "id": "c_cap1",
                "type": "part",
                "des": "C_IN1",
                "name": "10uF",
                "net": "",
                "x": 150.0,
                "y": 500.0,
                "rot": 270,
                "pins": [
                    {"num": "1", "name": "1", "x": 150.0, "y": 520.0},
                    {"num": "2", "name": "2", "x": 150.0, "y": 480.0},
                ],
            },
            {
                "id": "f_vbat",
                "type": "netflag",
                "des": "",
                "name": "VBAT",
                "net": "VBAT",
                "x": 150.0,
                "y": 560.0,
                "rot": 0,
                "pins": [{"num": "1", "name": "1", "x": 150.0, "y": 560.0}],
            },
            {
                "id": "f_gnd",
                "type": "netflag",
                "des": "",
                "name": "GND",
                "net": "GND",
                "x": 150.0,
                "y": 440.0,
                "rot": 0,
                "pins": [{"num": "1", "name": "1", "x": 150.0, "y": 440.0}],
            },
            {
                "id": "c_u1",
                "type": "part",
                "des": "U1",
                "name": "REG_IC",
                "net": "",
                "x": 380.0,
                "y": 520.0,
                "rot": 0,
                "pins": [
                    {"num": "1", "name": "IN", "x": 340.0, "y": 540.0},
                    {"num": "2", "name": "GND", "x": 340.0, "y": 500.0},
                    {"num": "3", "name": "OUT", "x": 420.0, "y": 540.0},
                    {"num": "4", "name": "FB", "x": 420.0, "y": 500.0},
                ],
            },
        ],
        "wires": [
            {"id": "w_vbat", "net": "VBAT", "line": [150.0, 520.0, 150.0, 560.0]},
            {"id": "w_gnd", "net": "GND", "line": [150.0, 480.0, 150.0, 440.0]},
            {"id": "w_sig", "net": "VOUT_3V3", "line": [420.0, 540.0, 560.0, 540.0]},
        ],
        "visAttrs": [
            # Vertical capacitor attributes placed with >= 12 raw plate clearance (cx=150 -> x=162)
            {"id": "a1", "parent": "c_cap1", "parentKind": "comp", "key": "Designator", "text": "C_IN1", "x": 162.0, "y": 504.0, "rot": 0, "fs": 10, "align": 3},
            {"id": "a2", "parent": "c_cap1", "parentKind": "comp", "key": "Name", "text": "10uF", "x": 162.0, "y": 491.0, "rot": 0, "fs": 10, "align": 3},
            {"id": "a3", "parent": "f_vbat", "parentKind": "comp", "key": "Name", "text": "VBAT", "x": 150.0, "y": 570.0, "rot": 0, "fs": 10, "align": 2},
            # Wire net label centered horizontally on clean span (420..560) away from pin 420
            {"id": "a4", "parent": "w_sig", "parentKind": "wire", "key": "Name", "text": "VOUT_3V3", "x": 465.0, "y": 540.0, "rot": 0, "fs": 10, "align": 3},
            # IC labels clear of body & pins
            {"id": "a5", "parent": "c_u1", "parentKind": "comp", "key": "Designator", "text": "U1", "x": 360.0, "y": 555.0, "rot": 0, "fs": 10, "align": 3},
            {"id": "a6", "parent": "c_u1", "parentKind": "comp", "key": "Name", "text": "REG_IC", "x": 360.0, "y": 480.0, "rot": 0, "fs": 10, "align": 3},
        ],
        "texts": [
            {"id": "t_title", "x": 62.0, "y": 738.0, "rot": 0, "fs": 11, "align": 1, "color": "#C83232", "text": "01 Power Input"},
            {"id": "t_note", "x": 62.0, "y": 310.0, "rot": 0, "fs": 8, "align": 3, "color": "#555555", "text": "Vout = 3.30V"},
        ],
        "rects": [
            {"id": "r_box1", "x": 50.0, "y": 750.0, "w": 600.0, "h": 450.0, "color": "#C83232"},
        ],
    }


def test_clean_schematic_page_passes_zero_issues():
    page = _make_clean_page()
    issues = audit_schematic_page(page)
    assert issues == [], f"Expected 0 issues on clean page, got: {issues}"


def test_all_11_schematic_audit_rules_detected():
    page = _make_clean_page()

    # 1. BAD_FLAG_ROT: sideways GND flag (rot=90)
    page["comps"].append(
        {"id": "f_bad_gnd", "type": "netflag", "des": "", "name": "GND", "net": "GND", "x": 260.0, "y": 312.0, "rot": 90, "pins": []}
    )
    # 2. FLAG_ON_NOTE: place upright GND right on top of bottom note text (62..120, y=310..317)
    page["comps"].append(
        {"id": "f_on_note", "type": "netflag", "des": "", "name": "GND", "net": "GND", "x": 85.0, "y": 322.0, "rot": 0, "pins": []}
    )
    # 3. COMP_ON_BORDER: component touching right border x=650
    page["comps"].append(
        {"id": "f_on_border", "type": "netflag", "des": "", "name": "GND", "net": "GND", "x": 648.0, "y": 600.0, "rot": 0, "pins": []}
    )
    # 4. V_WIRE_LABEL: 90-deg vertical wire net label (RC-2)
    page["wires"].append({"id": "w_vert", "net": "BUCK_BST", "line": [520.0, 600.0, 520.0, 680.0]})
    page["visAttrs"].append(
        {"id": "a_vlabel", "parent": "w_vert", "parentKind": "wire", "key": "Name", "text": "BUCK_BST", "x": 520.0, "y": 615.0, "rot": 90, "fs": 10, "align": 3}
    )
    # 5. SMALL_FONT: 6.75pt basic library attribute (RC-5)
    page["visAttrs"].append(
        {"id": "a_small", "parent": "c_u1", "parentKind": "comp", "key": "Value", "text": "100R", "x": 300.0, "y": 660.0, "rot": 0, "fs": 6.75, "align": 3}
    )
    # 6. TXT_ON_COMP: vertical cap text offset only 6 raw (< 10 raw plate half-width, RC-3)
    page["visAttrs"][0]["x"] = 156.0
    # 7. TXT_ON_TXT: duplicate overlapping text right on top of U1 Designator
    page["visAttrs"].append(
        {"id": "a_overlap", "parent": "c_u1", "parentKind": "comp", "key": "Comment", "text": "CLASH", "x": 362.0, "y": 555.0, "rot": 0, "fs": 10, "align": 3}
    )
    # 8. TXT_ON_WIRE: vertical wire crossing VOUT_3V3 label (x=465..510, y=541..550)
    page["wires"].append({"id": "w_cross", "net": "CROSS_NET", "line": [485.0, 500.0, 485.0, 580.0]})
    # 9. TXT_ON_JUNC: T-junction at (220, 620) colliding with wire label NTC_RAW (RC-1)
    page["wires"].extend(
        [
            {"id": "w_j1", "net": "NTC_RAW", "line": [180.0, 620.0, 220.0, 620.0]},
            {"id": "w_j2", "net": "NTC_RAW", "line": [220.0, 620.0, 280.0, 620.0]},
            {"id": "w_j3", "net": "NTC_RAW", "line": [220.0, 620.0, 220.0, 670.0]},
        ]
    )
    page["visAttrs"].append(
        {"id": "a_junc", "parent": "w_j1", "parentKind": "wire", "key": "Name", "text": "NTC_RAW", "x": 200.0, "y": 620.0, "rot": 0, "fs": 10, "align": 3}
    )
    # 10. TXT_ON_BORDER: text spilling across right red box border x=650
    page["visAttrs"].append(
        {"id": "a_border", "parent": "c_u1", "parentKind": "comp", "key": "Note", "text": "OVERFLOW_TXT", "x": 620.0, "y": 700.0, "rot": 0, "fs": 10, "align": 3}
    )
    # 11. LABEL_ON_PIN: wire net label intruding past U1 Pin 1 (x=340, y=540, body center x=380)
    page["wires"].append({"id": "w_in", "net": "VIN_IN", "line": [260.0, 540.0, 340.0, 540.0]})
    page["visAttrs"].append(
        {"id": "a_pinhit", "parent": "w_in", "parentKind": "wire", "key": "Name", "text": "VIN_IN", "x": 318.0, "y": 540.0, "rot": 0, "fs": 10, "align": 3}
    )

    rep = audit_schematic_geometry([page])
    assert not rep["ok"]
    kinds = set(rep["summary"].keys())
    expected = {
        "BAD_FLAG_ROT",
        "V_WIRE_LABEL",
        "SMALL_FONT",
        "TXT_ON_TXT",
        "TXT_ON_COMP",
        "TXT_ON_WIRE",
        "TXT_ON_JUNC",
        "TXT_ON_BORDER",
        "COMP_ON_BORDER",
        "FLAG_ON_NOTE",
        "LABEL_ON_PIN",
    }
    missing = expected - kinds
    assert not missing, f"Missing expected rule detections: {missing} (got {kinds})"


def test_redpen_overlay_and_cli_roundtrip(tmp_path, capsys):
    # Create clean and dirty geometry dumps + synthetic PNG for red-pen rendering
    clean_p = tmp_path / "clean.json"
    clean_p.write_text(json.dumps([_make_clean_page()]), encoding="utf-8")

    rc_clean = main(["sch-audit", str(clean_p)])
    assert rc_clean == 0
    out_clean = json.loads(capsys.readouterr().out)
    assert out_clean["ok"] and out_clean["total"] == 0

    dirty_page = _make_clean_page()
    dirty_page["visAttrs"][0]["x"] = 155.0  # TXT_ON_COMP on vertical cap plate
    dirty_page["visAttrs"][3]["rot"] = 90   # V_WIRE_LABEL
    dirty_p = tmp_path / "dirty.json"
    dirty_p.write_text(json.dumps([dirty_page]), encoding="utf-8")

    png_dir = tmp_path / "sch_pngs"
    redpen_dir = tmp_path / "redpen"
    png_dir.mkdir()
    src_png = png_dir / "SCH_MainBoard_SCH_1-01_Power_Clean.png"
    Image.new("RGB", (1170, 825), (255, 255, 255)).save(src_png)

    rep_p = tmp_path / "report.json"
    rc_dirty = main(
        [
            "sch-audit",
            str(dirty_p),
            "--png-dir",
            str(png_dir),
            "--redpen-dir",
            str(redpen_dir),
            "-o",
            str(rep_p),
        ]
    )
    assert rc_dirty == 2
    out_dirty = json.loads(capsys.readouterr().out)
    assert not out_dirty["ok"]
    assert out_dirty["total"] >= 2
    assert out_dirty["redpen_overlays"] == 1
    overlays = list(redpen_dir.glob("*_redpen.png"))
    assert len(overlays) == 1
    assert Image.open(overlays[0]).size == (1170, 825)

    # Direct render_redpen_overlay check
    direct_out = tmp_path / "direct_redpen.png"
    res_ov = render_redpen_overlay(dirty_page, audit_schematic_page(dirty_page), src_png, direct_out)
    assert res_ov["circles"] >= 1 and direct_out.exists()


def test_easyeda_sch_js_generators_and_cli(tmp_path, capsys):
    dump_js = build_sch_dump_js(schematics=["PowerBoard_SCH"])
    assert "dmt_Schematic.getAllSchematicsInfo" in dump_js
    assert "getState_FontSize" in dump_js
    assert "PowerBoard_SCH" in dump_js

    polish_js = build_sch_polish_js(min_font_size=10.0, hide_gnd_text=True, save=True)
    assert "polishPageTypographyAndLabels" in polish_js
    assert "sch_PrimitiveAttribute.modify" in polish_js
    assert "rotation: 0" in polish_js
    assert "eda.sch_Document.save()" in polish_js

    engine_js = build_sch_engine_js()
    assert "placeComponentsPass1" in engine_js
    assert "drawPagePass2" in engine_js
    assert "waitCanvasSynced" in engine_js
    assert "Reuse Block" in engine_js
    assert "createNetFlag" in engine_js

    # CLI tests for sch-easyeda subcommands
    f_dump = tmp_path / "dump.js"
    f_pol = tmp_path / "polish.js"
    f_eng = tmp_path / "engine.js"
    assert main(["sch-easyeda", "dump-js", "--schematics", "Main_SCH", "-o", str(f_dump)]) == 0
    assert json.loads(capsys.readouterr().out)["bytes"] > 500
    assert main(["sch-easyeda", "polish-js", "--min-font", "10", "--no-save", "-o", str(f_pol)]) == 0
    assert json.loads(capsys.readouterr().out)["bytes"] > 1000
    assert "eda.sch_Document.save()" not in f_pol.read_text(encoding="utf-8")
    assert main(["sch-easyeda", "engine-js", "-o", str(f_eng)]) == 0
    assert json.loads(capsys.readouterr().out)["bytes"] > 2000
