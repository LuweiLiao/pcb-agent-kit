"""Unit tests for stackup-audit, mech-fit, gerber-audit, sch-contract, toolchain-sync, and portfolio-check."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from shapely.geometry import Point, box

from pcbtwin.checks.gerber_audit import audit_gerber_geometry
from pcbtwin.checks.mech_fit import audit_laser_dxf, audit_step_fit
from pcbtwin.checks.sch_contract import extract_board_contract, parse_ohms, verify_contract
from pcbtwin.checks.stackup import (
    audit_stackup,
    calc_diff_microstrip_zdiff,
    calc_microstrip_z0,
    load_stackup,
)
from pcbtwin.checks.toolchain_sync import audit_portfolio, audit_toolchain


def _make_8l_stackup(*, asymmetric_bot_diel: bool = False) -> dict:
    # Realistic 8-layer 1.6 mm symmetrical stackup vs corrupted 2.32 mm asymmetric expansion
    bot_d = 0.32004 if asymmetric_bot_diel else 0.0994
    bot_d2 = 0.32004 if asymmetric_bot_diel else 0.0994
    layers = [
        {"name": "Top Solder", "kind": "soldermask", "copper_mm": 0.0, "dielectric_mm": 0.01},
        {"name": "Top Layer", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0},
        {"name": "Dielectric 1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.0994, "dk": 4.05},
        {"name": "L2-GND", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Core 1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.25, "dk": 4.2},
        {"name": "L3-SIG", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Prepreg 2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.0994, "dk": 4.05},
        {"name": "L4-PWR", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Core Mid", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.45, "dk": 4.2},
        {"name": "L5-GND", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Prepreg 3", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": bot_d2, "dk": 4.05},
        {"name": "L6-SIG", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Core 2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.25, "dk": 4.2},
        {"name": "L7-GND", "kind": "copper", "copper_mm": 0.018, "dielectric_mm": 0.0},
        {"name": "Dielectric 7", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": bot_d, "dk": 4.05},
        {"name": "Bottom Layer", "kind": "copper", "copper_mm": 0.035, "dielectric_mm": 0.0},
        {"name": "Bottom Solder", "kind": "soldermask", "copper_mm": 0.0, "dielectric_mm": 0.01},
    ]
    return {"layers": layers}


def test_stackup_audit_clean_and_corrupted(tmp_path: Path):
    clean_p = tmp_path / "clean_8l.json"
    clean_p.write_text(json.dumps(_make_8l_stackup(asymmetric_bot_diel=False)), encoding="utf-8")
    st_clean = load_stackup(clean_p)
    rep_clean = audit_stackup(
        st_clean,
        nominal_thickness_mm=1.60,
        thickness_tol_mm=0.15,
        impedance_checks=[{"layer": "BOT", "width_mm": 0.145, "spacing_mm": 0.150, "target_ohm": 90.0, "tol_pct": 12.0}],
    )
    assert rep_clean["ok"], rep_clean
    assert rep_clean["copper_layer_count"] == 8

    bad_p = tmp_path / "bad_8l.json"
    bad_p.write_text(json.dumps(_make_8l_stackup(asymmetric_bot_diel=True)), encoding="utf-8")
    st_bad = load_stackup(bad_p)
    rep_bad = audit_stackup(
        st_bad,
        nominal_thickness_mm=1.60,
        thickness_tol_mm=0.15,
        impedance_checks=[{"layer": "BOT", "width_mm": 0.145, "spacing_mm": 0.150, "target_ohm": 90.0, "tol_pct": 12.0}],
    )
    codes = {f["code"] for f in rep_bad["findings"]}
    assert not rep_bad["ok"]
    assert "THICKNESS_OUT_OF_SPEC" in codes
    assert "ASYMMETRIC_DIELECTRIC" in codes
    assert "DEFAULT_DIELECTRIC_OUTLIER" in codes
    assert "IMPEDANCE_MISMATCH" in codes
    # Sanity check analytical impedance
    assert 45.0 <= calc_microstrip_z0(0.18, 0.10, 0.035, 4.1) <= 58.0
    assert calc_diff_microstrip_zdiff(0.145, 0.15, 0.320, 0.035, 4.05) > 115.0


def test_gerber_audit_slits_drills_castellated_and_paste():
    # Two copper blocks separated by a 0.08 mm micro-slit (< 0.20 mm for 2 oz)
    copper_top = box(0.0, 0.0, 10.0, 10.0).union(box(10.08, 0.0, 20.0, 10.0))
    # Add a thin pad on board edge x=0 for castellated hole (dia=0.60, pad height=0.84 -> ring=0.12 < 0.18)
    cast_pad = box(0.0, 14.58, 1.4, 15.42)
    copper_top = copper_top.union(cast_pad)
    outline = box(0.0, 0.0, 20.0, 20.0)

    drills = [
        {"x": 5.0, "y": 5.0, "dia": 0.30, "plated": True},
        {"x": 5.42, "y": 5.0, "dia": 0.30, "plated": True},  # edge gap = 0.12 < 0.20
        {"x": 0.0, "y": 15.0, "dia": 0.60, "plated": True},  # castellated ring 0.12 < 0.18
    ]
    # Two mask openings separated by 0.04 mm bridge (< 0.08 mm)
    mask_top = box(1.0, 1.0, 2.0, 2.0).union(box(2.04, 1.0, 3.0, 2.0))
    # Unwanted paste dome on a spring-pin probe pad at (15, 5)
    paste_top = Point(15.0, 5.0).buffer(0.40)

    rep = audit_gerber_geometry(
        copper_layers={"GTL": copper_top},
        drills=drills,
        mask_layers={"GTS": mask_top},
        paste_layers={"GTP": paste_top},
        board_outline=outline,
        min_copper_gap_mm=0.20,
        min_drill_gap_mm=0.20,
        min_annular_ring_mm=0.15,
        min_castellated_ring_mm=0.18,
        min_mask_bridge_mm=0.08,
        paste_free_points=[{"x": 15.0, "y": 5.0, "side": "TOP", "radius_mm": 0.45, "label": "TP_SWD"}],
    )
    codes = {f["code"] for f in rep["findings"]}
    assert not rep["ok"]
    assert "COPPER_MICRO_SLIT" in codes
    assert "DRILL_TO_DRILL_SPACING" in codes
    assert "CASTELLATED_RING_VIOLATION" in codes
    assert "MASK_BRIDGE_VIOLATION" in codes
    assert "PASTE_ON_FORBIDDEN_PAD" in codes


def test_sch_contract_extract_and_verify():
    assert parse_ohms("4K7") == 4700.0
    assert parse_ohms("49R9") == 49.9
    assert parse_ohms("200kΩ 1%") == 200000.0

    mcu_pads = [{"n": str(i), "net": f"GPIO_{i}"} for i in range(1, 30)]
    mcu_pads[0]["net"] = "CAN1_TX"
    mcu_pads[1]["net"] = "CAN1_RX"
    mcu_pads[2]["net"] = "ADC_VBUS"
    board = {
        "comps": {
            "U1": {"fp": "LQFP-48", "val": "MCU", "pads": mcu_pads},
            "R1": {"fp": "0402", "val": "200k", "pads": [{"n": "1", "net": "VBAT"}, {"n": "2", "net": "ADC_VBUS"}]},
            "R2": {"fp": "0402", "val": "10k", "pads": [{"n": "1", "net": "ADC_VBUS"}, {"n": "2", "net": "GND"}]},
            "LED1": {"fp": "0603", "val": "LED_GREEN", "pads": [{"n": "1", "net": "GPIO_5"}, {"n": "2", "net": "+3V3"}]},
        }
    }
    contract = extract_board_contract(board)
    assert contract["dividers"]["ADC_VBUS"]["ratio"] == 21.0
    assert contract["leds"]["LED1"]["polarity"] == "active_low"
    assert "CAN" in contract["buses"]

    exp_ok = {
        "mcu_pins": {"U1": {"1": "CAN1_TX", "2": "CAN1_RX"}},
        "power_rails": ["+3V3", "GND", "VBAT"],
        "dividers": {"ADC_VBUS": {"ratio": 21.0}},
        "leds": {"LED1": {"polarity": "active_low"}},
    }
    assert verify_contract(contract, exp_ok)["ok"]

    exp_bad = {
        "mcu_pins": {"U1": {"1": "CAN1_RX"}},
        "power_rails": ["+5V"],
        "dividers": {"ADC_VBUS": {"ratio": 11.0}},
        "leds": {"LED1": {"polarity": "active_high"}},
    }
    ver_bad = verify_contract(contract, exp_bad)
    codes = {f["code"] for f in ver_bad["findings"]}
    assert not ver_bad["ok"]
    assert {"PIN_NET_MISMATCH", "MISSING_RAIL", "DIVIDER_RATIO_DRIFT", "LED_POLARITY_MISMATCH"} <= codes


def test_mech_fit_step_and_laser_dxf(tmp_path: Path):
    ocp = pytest.importorskip("OCP.BRepPrimAPI")
    ezdxf = pytest.importorskip("ezdxf")
    from OCP.gp import gp_Pnt
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    def _write_box_step(path: Path, x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> None:
        shp = ocp.BRepPrimAPI_MakeBox(gp_Pnt(x0, y0, z0), gp_Pnt(x1, y1, z1)).Shape()
        w = STEPControl_Writer()
        w.Transfer(shp, STEPControl_AsIs)
        w.Write(str(path))

    pcba = tmp_path / "pcba.step"
    lid_ok = tmp_path / "lid_ok.step"
    lid_hit = tmp_path / "lid_hit.step"
    _write_box_step(pcba, 0, 0, 0, 10, 10, 2.0)
    _write_box_step(lid_ok, 0, 0, 2.5, 10, 10, 4.0)   # 0.5 mm clearance
    _write_box_step(lid_hit, 0, 0, 1.8, 10, 10, 4.0)  # 0.2 mm overlap

    rep_ok = audit_step_fit(pcba, [lid_ok], min_clearance_mm=0.20, tolerance_budget_mm=0.10)
    assert rep_ok["ok"], rep_ok

    rep_hit = audit_step_fit(pcba, [lid_hit], min_clearance_mm=0.20)
    assert not rep_hit["ok"]
    assert rep_hit["hard_interference_count"] >= 1

    # Z-sweep should catch roof hit when lifted +0.6 mm into lid_ok
    rep_z = audit_step_fit(pcba, [lid_ok], min_clearance_mm=0.20, z_offsets_mm=[0.0, 0.6])
    assert rep_z["hard_interference_count"] >= 1

    # Laser DXF check
    dxf_p = tmp_path / "laser.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (50, 0), (50, 30), (0, 30), (0, 0)], dxfattribs={"layer": "OUTLINE"})
    msp.add_line((5, 5), (20, 5), dxfattribs={"layer": "MARK"})
    doc.saveas(dxf_p)
    drep = audit_laser_dxf(dxf_p, expected_size_mm=(50.0, 30.0))
    assert drep["ok"], drep


def test_toolchain_sync_and_portfolio_check(tmp_path: Path):
    home = tmp_path / "fakehome"
    # Canonical skills
    canon_pcb = home / ".claude" / "skills" / "pcb-design"
    canon_sw = home / ".claude" / "skills" / "solidworks-usage"
    canon_pcb.mkdir(parents=True)
    canon_sw.mkdir(parents=True)
    (canon_pcb / "SKILL.md").write_text("# canonical pcb\n", encoding="utf-8")
    (canon_sw / "SKILL.md").write_text("# canonical sw\n", encoding="utf-8")

    # Drifted Gemini copy + retired skill in Kimi
    gem_pcb = home / ".gemini" / "config" / "skills" / "pcb-design"
    gem_pcb.mkdir(parents=True)
    (gem_pcb / "SKILL.md").write_text("# stale copy\n", encoding="utf-8")
    kimi_old = home / ".kimi-code" / "skills" / "easyeda-agent"
    kimi_old.mkdir(parents=True)
    (kimi_old / "SKILL.md").write_text("# retired\n", encoding="utf-8")

    # Drifted JSON + TOML + SQLite configs
    claude_json = home / ".claude.json"
    claude_json.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "altium": {"type": "stdio", "command": "/old/eda", "args": [], "env": {}},
                    "easyeda-agent": {"type": "stdio", "command": "node", "args": ["old.mjs"], "env": {}},
                    "keep-me": {"type": "stdio", "command": "keep", "args": [], "env": {}},
                }
            }
        ),
        encoding="utf-8",
    )
    codex_toml = home / ".codex" / "config.toml"
    codex_toml.parent.mkdir(parents=True)
    codex_toml.write_text(
        'model = "gpt-5"\n\n[mcp_servers.easyeda-agent]\ncommand = "node"\nargs = ["old.mjs"]\n\n'
        '[mcp_servers.keep_me]\ncommand = "keep"\nargs = []\n',
        encoding="utf-8",
    )
    cc_db = home / ".cc-switch" / "cc-switch.db"
    cc_db.parent.mkdir(parents=True)
    conn = sqlite3.connect(cc_db)
    conn.execute(
        "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, server_config TEXT, tags TEXT DEFAULT '[]', "
        "enabled_claude INT DEFAULT 0, enabled_codex INT DEFAULT 0, enabled_gemini INT DEFAULT 0, enabled_agy INT DEFAULT 0)"
    )
    conn.execute("INSERT INTO mcp_servers (id, name, server_config) VALUES ('easyeda-agent', 'easyeda-agent', '{}')")
    conn.execute(
        "CREATE TABLE skills (id TEXT PRIMARY KEY, name TEXT, directory TEXT, "
        "enabled_claude INT DEFAULT 0, enabled_codex INT DEFAULT 0, enabled_gemini INT DEFAULT 0, enabled_agy INT DEFAULT 0)"
    )
    conn.execute("INSERT INTO skills VALUES ('local:pcb-twin-route', 'pcb-twin-route', 'pcb-twin-route', 1, 1, 0, 1)")
    conn.execute("INSERT INTO skills VALUES ('local:solidworks-usage', 'solidworks-usage', 'solidworks-usage', 1, 0, 0, 0)")
    conn.commit()
    conn.close()

    obsolete_dir = home / ".local" / "share" / "old-sw-0.17"
    obsolete_dir.mkdir(parents=True)
    (obsolete_dir / "old.txt").write_text("bye", encoding="utf-8")

    manifest = {
        "canonical_skills": {"pcb-design": "~/.claude/skills/pcb-design", "solidworks-usage": "~/.claude/skills/solidworks-usage"},
        "retired_skills": ["pcb-twin-route", "easyeda-agent"],
        "agent_skill_dirs": [".claude/skills", ".codex/skills", ".gemini/config/skills", ".kimi-code/skills"],
        "canonical_mcps": {
            "altium": {"type": "stdio", "command": "/new/eda-0.7.1", "args": ["-m", "eda_agent.server"], "env": {"PYTHONUTF8": "1"}},
            "solidworks": {"type": "stdio", "command": "/new/sw-0.22.0", "args": [], "env": {}},
        },
        "retired_mcps": ["easyeda-agent", "altium-core"],
        "json_mcp_targets": [{"path": "~/.claude.json", "root_key": "mcpServers", "style": "claude"}],
        "toml_mcp_targets": ["~/.codex/config.toml"],
        "cc_switch_db": "~/.cc-switch/cc-switch.db",
        "obsolete_paths": ["~/.local/share/old-sw-0.17"],
    }

    pre = audit_toolchain(manifest, home_dir=home, apply=False)
    assert not pre["ok"]
    assert pre["drift_count"] > 0

    applied = audit_toolchain(manifest, home_dir=home, apply=True)
    assert applied["ok"], applied
    assert not obsolete_dir.exists()
    assert not os.path.lexists(kimi_old)
    assert os.path.normcase(os.path.realpath(gem_pcb)) == os.path.normcase(os.path.realpath(canon_pcb))

    # Non-managed servers must survive untouched
    cj = json.loads(claude_json.read_text(encoding="utf-8"))
    assert "keep-me" in cj["mcpServers"]
    assert "easyeda-agent" not in cj["mcpServers"]
    assert cj["mcpServers"]["solidworks"]["command"] == "/new/sw-0.22.0"

    ct = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
    assert "keep_me" in ct["mcp_servers"]
    assert "easyeda-agent" not in ct["mcp_servers"]
    assert ct["mcp_servers"]["altium"]["command"] == "/new/eda-0.7.1"

    # Re-check must be 100% clean
    post = audit_toolchain(manifest, home_dir=home, apply=False)
    assert post["ok"], post
    assert post["drift_count"] == 0

    # Portfolio check
    hw_root = tmp_path / "hw"
    board_a = hw_root / "board_alpha"
    board_a.mkdir(parents=True)
    (board_a / "demo.PcbDoc").write_bytes(b"stub")
    pf = audit_portfolio([hw_root])
    assert pf["project_count"] == 1
    assert pf["no_git_count"] == 1
    assert "NO_GIT" in pf["projects"][0]["flags"]


def test_cli_help_includes_new_commands():
    r = subprocess.run([sys.executable, "-m", "pcbtwin", "--help"], capture_output=True, text=True, check=True)
    for cmd in ("stackup-audit", "mech-fit", "gerber-audit", "sch-contract", "toolchain-sync", "portfolio-check"):
        assert cmd in r.stdout


def test_easyeda_sync_and_polish_auto_fit_window():
    from pcbtwin.sync import build_invoke_writeback_js, build_sch_polish_js

    pcb_js = build_invoke_writeback_js({"add_lines": [], "add_arcs": [], "add_vias": [], "add_fills": []})
    assert "zoomToBoardOutline" in pcb_js
    assert "zoomToAllPrimitives" in pcb_js
    sch_js = build_sch_polish_js()
    assert "zoomToAllPrimitives" in sch_js


def test_b2b_gender_complementarity_check():
    from pcbtwin.checks.b2b_mate import check_b2b_mate, classify_b2b_gender

    assert classify_b2b_gender({"mpn": "DF40C-100DP-0.4V(51)"}) == "plug"
    assert classify_b2b_gender({"comment": "DF40HC(3.0)-50DS-0.4V(51)"}) == "receptacle"
    assert classify_b2b_gender({"val": "CN1"}) is None

    def _make_board(mpn: str) -> dict:
        pads = [
            {"pin": "1", "ax": 0.0, "ay": 0.5, "net": "GND"},
            {"pin": "2", "ax": 0.0, "ay": -0.5, "net": "+5V"},
            {"pin": "3", "ax": 0.4, "ay": 0.5, "net": "SIG1"},
            {"pin": "4", "ax": 0.4, "ay": -0.5, "net": "SIG2"},
            {"pin": "5", "ax": 0.8, "ay": 0.5, "net": "GND"},
            {"pin": "6", "ax": 0.8, "ay": -0.5, "net": "+3V3"},
        ]
        return {"comps": {"CN1": {"mpn": mpn, "rot": 0.0, "pads": pads}}}

    # Same-gender receptacle <-> receptacle must fail even when 6/6 pads align
    bad = check_b2b_mate(_make_board("DF40C-6DS-0.4V(51)"), _make_board("DF40HC(3.0)-6DS-0.4V(51)"), [("CN1", "CN1")])
    assert not bad["ok"]
    assert any(v["kind"] == "SAME_GENDER_B2B_PAIR" for v in bad["violations"])

    # Complementary receptacle <-> plug must pass cleanly
    good = check_b2b_mate(_make_board("DF40HC(3.0)-6DS-0.4V(51)"), _make_board("DF40C-6DP-0.4V(51)"), [("CN1", "CN1")])
    assert good["ok"], good
    assert good["pairs"][0]["base_gender"] == "receptacle"
    assert good["pairs"][0]["mate_gender"] == "plug"


def test_cad_release_parasolid_pdf_dangling_and_xlsx_formulas(tmp_path: Path):
    import zipfile
    import zlib
    from pcbtwin.checks.mech_fit import (
        audit_drawing_pdf_dangling,
        audit_parasolid_xt,
        audit_xlsx_formulas,
        parse_parasolid_schema_token,
    )

    assert parse_parasolid_schema_token("3601228") == 36.1
    assert parse_parasolid_schema_token("3300253") == 33.0

    # 1. Parasolid .x_t schema check
    xt_ok = tmp_path / "part_v33.x_t"
    xt_bad = tmp_path / "part_v361.x_t"
    xt_ok.write_text("**PART1;\nSCH_3300253_33000\n**END_OF_HEADER**\n", encoding="latin-1")
    xt_bad.write_text("**PART1;\nSCH_3601228_36001\n**END_OF_HEADER**\n", encoding="latin-1")

    assert audit_parasolid_xt([xt_ok], max_schema_version=34.0)["ok"]
    rep_xt_bad = audit_parasolid_xt([xt_ok, xt_bad], max_schema_version=34.0)
    assert not rep_xt_bad["ok"]
    assert rep_xt_bad["findings"][0]["code"] == "XT_SCHEMA_TOO_NEW"

    # 2. Vector drawing PDF olive-yellow (#808000) dangling dimension check
    def _wrap_pdf_stream(content: bytes) -> bytes:
        comp = zlib.compress(content)
        return b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n" + comp + b"\nendstream\nendobj\n%%EOF\n"

    pdf_clean = tmp_path / "clean_drw.pdf"
    pdf_dangling = tmp_path / "dangling_drw.pdf"
    pdf_clean.write_bytes(_wrap_pdf_stream(b"q 0 0 0 RG 10 10 m 100 10 l S Q"))
    pdf_dangling.write_bytes(_wrap_pdf_stream(b"q 0.50196 0.50196 0 RG 10 20 m 80 20 l S 0.502 0.502 0 rg Q"))

    assert audit_drawing_pdf_dangling([pdf_clean])["ok"]
    rep_pdf = audit_drawing_pdf_dangling([pdf_dangling])
    assert not rep_pdf["ok"]
    assert rep_pdf["findings"][0]["code"] == "PDF_DANGLING_ANNOTATION_COLOR"
    assert rep_pdf["findings"][0]["dangling_color_hits"] == 2

    # 3. Manufacturing .xlsx accidental '=' prose formula check
    def _write_minimal_xlsx(path: Path, sheet_xml: str) -> None:
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    xlsx_clean = tmp_path / "clean_list.xlsx"
    xlsx_bad = tmp_path / "bad_list.xlsx"
    _write_minimal_xlsx(
        xlsx_clean,
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="2"><c r="D2"><f>SUM(C2:C10)</f><v>16</v></c></row></sheetData></worksheet>',
    )
    _write_minimal_xlsx(
        xlsx_bad,
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="20"><c r="C20"><f> 0（全程零削顶）</f></c>'
        '<c r="D20" t="e"><f>BAD_FN()</f><v>#NAME?</v></c></row></sheetData></worksheet>',
    )

    assert audit_xlsx_formulas([xlsx_clean])["ok"]
    rep_xlsx = audit_xlsx_formulas([xlsx_bad])
    assert not rep_xlsx["ok"]
    codes = {f["code"] for f in rep_xlsx["findings"]}
    assert "XLSX_ACCIDENTAL_PROSE_FORMULA" in codes
    assert "XLSX_FORMULA_ERROR_VALUE" in codes

    # 4. CLI integration check via `python -m pcbtwin mech-fit`
    cli_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "pcbtwin",
            "mech-fit",
            "--parasolid-xt",
            str(xt_ok),
            "--xt-max-schema",
            "34.0",
            "--drawing-pdf",
            str(pdf_clean),
            "--fab-xlsx",
            str(xlsx_clean),
        ],
        capture_output=True,
        text=True,
    )
    assert cli_ok.returncode == 0, cli_ok.stderr


