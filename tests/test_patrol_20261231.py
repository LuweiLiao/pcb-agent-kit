"""Unit tests for 2026-12-31 *_DNP suffix paste stripping, board-Gerber snapshot sync, and fastener manifest audit."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from pcbtwin.checks.body_3d import is_component_dnp
from pcbtwin.checks.gerber_audit import audit_gerber_dir
from pcbtwin.checks.mech_fit import audit_fastener_manifest
from pcbtwin.cli import main as cli_main


def _pad(pin: str, net: str, lx: float, ly: float, *, w: float = 0.60, h: float = 0.60, th: bool = False, hole: float = 0.0) -> dict:
    rec = {
        "pin": pin,
        "net": net,
        "lx": lx,
        "ly": ly,
        "w": w,
        "h": h,
        "shape": "circle" if th else "rect",
    }
    if th:
        rec["th"] = True
        rec["hole"] = hole
    return rec


def _rect_region(cx_mm: float, cy_mm: float, hw: float = 0.28, hh: float = 0.28) -> str:
    x0, x1 = int(round((cx_mm - hw) * 1e5)), int(round((cx_mm + hw) * 1e5))
    y0, y1 = int(round((cy_mm - hh) * 1e5)), int(round((cy_mm + hh) * 1e5))
    return "\n".join(
        [
            "G36*",
            f"X{x0}Y{y0}D02*",
            f"X{x1}Y{y0}D01*",
            f"X{x1}Y{y1}D01*",
            f"X{x0}Y{y1}D01*",
            f"X{x0}Y{y0}D01*",
            "G37*",
        ]
    )


def test_dnp_designator_suffix_detection_and_bottom_paste_strip(tmp_path: Path):
    # 1. Designator suffix detection without false positives on normal refdes
    assert is_component_dnp({"dnp": False, "val": "4.7nF"}, ref="C_BUS1_T_DNP") is True
    assert is_component_dnp({"dnp": False, "val": "60.4R"}, ref="R_BUS2_TA_DNP") is True
    assert is_component_dnp({"designator": "R15-DNI", "val": "0R"}) is True
    assert is_component_dnp({"params": {"Designator": "U4_NOFIT"}}) is True

    assert is_component_dnp({"dnp": False, "val": "100nF"}, ref="C_ETH_DN") is False
    assert is_component_dnp({"dnp": False, "val": "LED"}, ref="DNS1") is False
    assert is_component_dnp({"dnp": False, "val": "NPN"}, ref="D_NPN1") is False

    # 2. Dual-sided board with fitted TOP part + bottom *_DNP split-termination parts lacking dnp=True flag
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]],
        "nets": {"CANH": 1, "CANL": 2, "SPLIT": 3, "GND": 4, "VDD": 5},
        "comps": {
            "C_TOP1": {
                "pkg": "C0402",
                "side": "TOP",
                "x": 5.0,
                "y": 10.0,
                "rot": 0.0,
                "mirror": False,
                "dnp": False,
                "pads": [_pad("1", "VDD", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
            },
            "C_BOT_FIT": {
                "pkg": "C0402",
                "side": "BOT",
                "x": 5.0,
                "y": 5.0,
                "rot": 0.0,
                "mirror": True,
                "dnp": False,
                "pads": [_pad("1", "VDD", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
            },
            "C_TERM1_DNP": {
                "pkg": "C0402",
                "side": "BOT",
                "x": 12.0,
                "y": 10.0,
                "rot": 0.0,
                "mirror": True,
                "dnp": False,  # Forgotten BOM flag, caught via *_DNP suffix
                "pads": [_pad("1", "SPLIT", -0.5, 0.0), _pad("2", "GND", 0.5, 0.0)],
            },
            "R_TERM1_TA_DNP": {
                "pkg": "R0603",
                "side": "BOT",
                "x": 12.0,
                "y": 14.0,
                "rot": 0.0,
                "mirror": True,
                "dnp": False,
                "pads": [_pad("1", "CANH", -0.75, 0.0), _pad("2", "SPLIT", 0.75, 0.0)],
            },
        },
        "tracks": [],
        "vias": [],
        "regions": [],
    }
    board_p = tmp_path / "board.json"
    board_p.write_text(json.dumps(board), encoding="utf-8")

    gdir = tmp_path / "raw_gerber"
    gdir.mkdir()
    (gdir / "Gerber_BoardOutlineLayer.GKO").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10C,0.15000*%",
                "%LPD*%",
                "D10*",
                "X0Y0D02*",
                "X2000000Y0D01*",
                "X2000000Y2000000D01*",
                "X0Y2000000D01*",
                "X0Y0D01*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (gdir / "Gerber_TopPasteMaskLayer.GTP").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%LPD*%",
                _rect_region(4.5, 10.0),
                _rect_region(5.5, 10.0),
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (gdir / "Gerber_BottomPasteMaskLayer.GBP").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%LPD*%",
                _rect_region(5.5, 5.0),
                _rect_region(4.5, 5.0),
                _rect_region(12.5, 10.0),
                _rect_region(11.5, 10.0),
                _rect_region(12.75, 14.0),
                _rect_region(11.25, 14.0),
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rep_raw = audit_gerber_dir(gdir, board=board, paste_free_dnp=True)
    assert rep_raw["ok"] is False
    paste_errs = [f for f in rep_raw["findings"] if f["code"] == "PASTE_ON_FORBIDDEN_PAD"]
    assert len(paste_errs) == 4
    assert all(f["layer"] == "GBP" for f in paste_errs)

    clean_dir = tmp_path / "clean_gerber"
    out_json = tmp_path / "clean_rep.json"
    rc = cli_main(
        [
            "gerber-audit",
            str(gdir),
            "--board-json",
            str(board_p),
            "--strip-paste-dnp",
            "--strip-paste-out",
            str(clean_dir),
            "-o",
            str(out_json),
        ]
    )
    assert rc == 0
    rep_clean = json.loads(out_json.read_text(encoding="utf-8"))
    assert rep_clean["ok"] is True
    assert rep_clean["paste_strip"]["stripped_regions"] == 4
    assert rep_clean["paste_strip"]["max_residual_target_area_mm2"] == 0.0
    assert rep_clean["paste_strip"]["max_outside_sym_diff_mm2"] == 0.0
    assert (gdir / "Gerber_TopPasteMaskLayer.GTP").read_bytes() == (
        clean_dir / "Gerber_TopPasteMaskLayer.GTP"
    ).read_bytes()


def test_board_gerber_desync_catches_stale_snapshot(tmp_path: Path):
    gdir = tmp_path / "gerber_sync"
    gdir.mkdir()
    (gdir / "Gerber_BoardOutlineLayer.GKO").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10C,0.15000*%",
                "%LPD*%",
                "D10*",
                "X0Y0D02*",
                "X2000000Y0D01*",
                "X2000000Y2000000D01*",
                "X0Y2000000D01*",
                "X0Y0D01*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (gdir / "Gerber_TopLayer.GTL").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10C,0.60000*%",
                "%ADD11C,1.50000*%",
                "%LPD*%",
                "D10*",
                "X0600000Y1000000D03*",
                "X1200000Y1000000D03*",
                "D11*",
                "X1600000Y1600000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # DRL contains 2 plated 0.30 mm vias at (6, 10) and (12, 10) + 1 plated 0.90 mm TH connector hole at (16, 16)
    (gdir / "Drill_PTH_Through.DRL").write_text(
        "\n".join(
            [
                "M48",
                "METRIC,TZ",
                "T01C0.3000",
                "T02C0.9000",
                "%",
                "G90",
                "G05",
                "T01",
                "X006.0000Y010.0000",
                "X012.0000Y010.0000",
                "T02",
                "X016.0000Y016.0000",
                "M30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    synced_board = {
        "layers": ["TOP", "BOT"],
        "outline": [[0.0, 0.0], [20.0, 0.0], [20.0, 20.0], [0.0, 20.0]],
        "comps": {
            "J1": {
                "pkg": "HDR_1P",
                "side": "TOP",
                "x": 16.0,
                "y": 16.0,
                "rot": 0.0,
                "mirror": False,
                "pads": [_pad("1", "GND", 0.0, 0.0, w=1.50, h=1.50, th=True, hole=0.90)],
            }
        },
        "vias": [
            [6.0, 10.0, 0.60, 0.30, "CAN1_L"],
            [12.0, 10.0, 0.60, 0.30, "CAN2_H"],
        ],
    }
    rep_synced = audit_gerber_dir(gdir, board=synced_board)
    assert rep_synced["ok"] is True
    assert rep_synced["board_sync"]["synced"] is True
    assert not any(f["code"] == "BOARD_GERBER_DESYNC" for f in rep_synced["findings"])

    # Stale board.json where bv1 was at old coordinate (8.5, 10.0) before ECO moved it to (12.0, 10.0)
    stale_board = json.loads(json.dumps(synced_board))
    stale_board["vias"][1] = [8.5, 10.0, 0.60, 0.30, "CAN2_H"]
    rep_stale = audit_gerber_dir(gdir, board=stale_board)
    assert rep_stale["board_sync"]["synced"] is False
    assert rep_stale["board_sync"]["missing_board_vias"] == 1
    assert rep_stale["board_sync"]["extra_gerber_via_drills"] == 1
    desync = [f for f in rep_stale["findings"] if f["code"] == "BOARD_GERBER_DESYNC"]
    assert len(desync) == 1
    assert desync[0]["severity"] == "warning"


def test_fastener_manifest_audit_and_cli(tmp_path: Path):
    clean_manifest = {
        "declared_total": 73,
        "items": [
            {"id": "shell_join_m2p5x12", "spec": "M2.5x12", "qty": 6, "screw_length_mm": 12.0, "clamped_thickness_mm": 7.5},
            {"id": "mainboard_m2x5", "spec": "M2x5", "qty": 10, "engagement_mm": 2.4},
            {"id": "subboards_m2x5", "spec": "M2x5", "qty": 22, "engagement_mm": 2.2, "boss_modeled": True},
            {"id": "display_keeper_m2x5", "spec": "M2x5", "qty": 4, "engagement_mm": 2.4, "boss_modeled": True},
            {
                "id": "gimbal_m3_bolts_and_nyloc",
                "spec": "M3x14",
                "qty": 16,
                "is_nyloc": True,
                "engagement_mm": 3.5,
                "nut_height_mm": 2.4,
            },
            {
                "id": "panel_switches_m6x0p75_nuts",
                "spec": "M6x0.75",
                "qty": 9,
                "engagement_mm": 1.50,
                "tool_od_mm": 12.2,
                "max_tool_od_mm": 12.5,
                "tool_clearance_verified": True,
            },
            {"id": "rf_shroud_m2_set", "spec": "M2x8", "qty": 3, "engagement_mm": 2.0},
            {"id": "bat_lid_captive_m3", "spec": "M3", "qty": 1, "engagement_mm": 4.2},
            {"id": "knob_radial_set_m2p5", "spec": "M2.5x3", "qty": 2, "engagement_mm": 2.0, "allowed_tool_axes": ["-Y", "+Y"]},
        ],
        "auxiliaries": [
            {"id": "switch_antirot_washers", "qty": 8},
            {"id": "display_vhb_and_poron", "qty": 2},
            {"id": "battery_velcro_strap", "qty": 1},
        ],
    }
    rep_clean = audit_fastener_manifest(clean_manifest)
    assert rep_clean["ok"] is True
    assert rep_clean["error_count"] == 0
    assert rep_clean["warning_count"] == 0
    assert rep_clean["computed_primary_total"] == 73
    assert rep_clean["computed_auxiliary_total"] == 11

    bad_manifest = {
        "declared_total": 65,
        "items": [
            {"id": "shell_join", "spec": "M2.5x12", "qty": 65, "engagement_mm": 2.5},
            {"id": "display_keeper_m2x5", "spec": "M2x5", "qty": 4, "engagement_mm": 2.4, "mating_feature": "bosses_or_vhb"},
            {"id": "thick_panel_nut", "spec": "M6x0.75", "qty": 2, "engagement_mm": 0.75, "tool_od_mm": 14.5, "max_tool_od_mm": 12.5},
            {"id": "gimbal_nyloc", "spec": "M3", "qty": 2, "is_nyloc": True, "protrusion_past_nut_mm": 0.45, "engagement_mm": 2.5},
            {"id": "front_vhb_adhesive_tape", "qty": 1},
        ],
    }
    rep_bad = audit_fastener_manifest(bad_manifest)
    assert rep_bad["ok"] is False
    codes = {f["code"] for f in rep_bad["findings"]}
    assert "FASTENER_TOTAL_DRIFT" in codes
    assert "FASTENER_UNMODELED_BOSS" in codes
    assert "FASTENER_INSUFFICIENT_ENGAGEMENT" in codes
    assert "FASTENER_TOOL_ENVELOPE_COLLISION" in codes
    assert "FASTENER_NYLOC_UNDER_PROTRUSION" in codes
    assert "FASTENER_CONSUMABLE_IN_PRIMARY" in codes

    clean_p = tmp_path / "fasteners_ok.json"
    bad_p = tmp_path / "fasteners_bad.json"
    clean_p.write_text(json.dumps(clean_manifest), encoding="utf-8")
    bad_p.write_text(json.dumps(bad_manifest), encoding="utf-8")
    assert cli_main(["mech-fit", "--fastener-json", str(clean_p)]) == 0
    assert cli_main(["mech-fit", "--fastener-json", str(bad_p)]) == 2
