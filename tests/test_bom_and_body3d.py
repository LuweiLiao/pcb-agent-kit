"""Unit & CLI tests for pre-SMT BOM/PCB material sync (`bom_sync`) and 3D micro-clearance (`body_3d`)."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks import audit_bom_sync, check_body_collisions, load_bom_rows
from pcbtwin.cli import main


def _sample_board_for_body3d() -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "BOT"],
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "comps": {
            # Two dual-MOS packages with 0.71 mm 2D pad gap, 0.014 mm nominal 3D gap,
            # and -0.026 mm overlap when expanded by +0.02 mm/side max-length tolerance
            "Q1": {
                "pkg": "DUAL_MOS",
                "side": "BOT",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "VIN", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 0.0, "ay": 1.15, "arot": 0.0, "shape": "rect", "w": 0.4, "h": 0.4, "lx": 0.0, "ly": 1.15, "lrot": 0.0}
                ],
            },
            "Q2": {
                "pkg": "DUAL_MOS",
                "side": "BOT",
                "x": 0.0,
                "y": 3.064,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "VOUT", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 0.0, "ay": 1.914, "arot": 0.0, "shape": "rect", "w": 0.4, "h": 0.4, "lx": 0.0, "ly": -1.15, "lrot": 0.0}
                ],
            },
            # QFN IC whose 3D plastic corner sits 0.162 mm from C1's 3D body,
            # but only 0.003 mm from C1's extended exposed copper pad!
            "U_LVL": {
                "pkg": "VQFN20",
                "side": "BOT",
                "x": 10.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "pads": [],
            },
            "C_NEAR": {
                "pkg": "C0201",
                "side": "BOT",
                "x": 12.112,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "pads": [
                    # Exposed copper pad reaches x = 11.753 mm (only 0.003 mm from VQFN20 edge at x = 11.750 mm)
                    {"pin": "1", "net": "VCC", "layers": ["BOT"], "th": False, "hole": 0.0, "ax": 11.903, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.30, "h": 0.32, "lx": 0.209, "ly": 0.0, "lrot": 0.0}
                ],
            },
            # Reserved DNP part overlapping U_LVL: skipped by default so fitted SMT check isn't polluted
            "R_RESERVE": {
                "pkg": "C0201",
                "side": "BOT",
                "x": 10.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": True,
                "vrot": 0.0,
                "dnp": True,
                "pads": [],
            },
        },
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_body3d_max_tolerance_body_to_neighbor_pad_and_dnp_skip(tmp_path: Path, capsys) -> None:
    board = _sample_board_for_body3d()
    body_db = {
        # Nominal length 3.05 mm (y: -1.525..+1.525); pitch 3.064 -> nominal gap 0.014 mm
        "DUAL_MOS": [{"x1": -0.85, "y1": -1.525, "x2": 0.85, "y2": 1.525, "z_min": 0.0, "z_max": 1.0}],
        # VQFN20 body x: -1.75..+1.75 -> world x: 8.25..11.75
        "VQFN20": [{"x1": -1.75, "y1": -2.25, "x2": 1.75, "y2": 2.25, "z_min": 0.0, "z_max": 0.9}],
        # 0201 body x: -0.30..+0.30 -> world x at 12.112 is 11.812..12.412 (0.062 mm from VQFN20, Wait: 12.112-0.30 = 11.812 -> 0.062 mm)
        "C0201": [{"x1": -0.20, "y1": -0.15, "x2": 0.20, "y2": 0.15, "z_min": 0.0, "z_max": 0.3}],
    }
    # At x=12.112 with +/-0.20 body, C_NEAR body starts at 11.912 -> 0.162 mm from VQFN20 (11.750)!

    # 1. Naive 0.01 mm clearance without pad check passes nominal 0-overlap, skipping R_RESERVE (DNP)
    res_loose = check_body_collisions(board, body_db, clearance_mm=0.01, pad_clearance_mm=0.0)
    assert res_loose["ok"] is True
    assert res_loose["skipped_dnp_refs"] == ["R_RESERVE"]
    assert res_loose["min_body_gap_mm"] == 0.014

    # 2. Enforcing 0.15 mm body-to-neighbor-pad clearance catches U_LVL corner 0.003 mm from C_NEAR.1!
    res_pad = check_body_collisions(board, body_db, clearance_mm=0.01, pad_clearance_mm=0.15)
    assert res_pad["ok"] is False
    assert len(res_pad["body_pad_violations"]) == 1
    vp = res_pad["body_pad_violations"][0]
    assert vp["body_ref"] == "U_LVL"
    assert vp["pad_id"] == "C_NEAR.1"
    assert abs(vp["distance_mm"] - 0.003) < 1e-3

    # 3. Expanding bodies by +0.025 mm/side (max datasheet length 3.10 mm) exposes physical overlap on Q1/Q2!
    res_tol = check_body_collisions(
        board,
        body_db,
        clearance_mm=0.20,
        pad_clearance_mm=0.15,
        tolerance_expand_mm=0.025,
    )
    assert res_tol["ok"] is False
    q_col = next(c for c in res_tol["collisions"] if {c["ref_a"], c["ref_b"]} == {"Q1", "Q2"})
    assert q_col["overlap_mm2"] > 0.01

    # 4. CLI round-trip test
    bp = tmp_path / "board.json"
    bdir = tmp_path / "bodies"
    bdir.mkdir()
    bp.write_text(json.dumps(board), encoding="utf-8")
    (bdir / "all.json").write_text(json.dumps(body_db), encoding="utf-8")
    rc = main(
        [
            "body-check",
            str(bp),
            "--bodies-dir",
            str(bdir),
            "--clearance",
            "0.20",
            "--pad-clearance",
            "0.15",
            "--tolerance-expand",
            "0.025",
        ]
    )
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["collisions"] >= 1
    assert out["body_pad_violations"] == 1
    assert out["skipped_dnp"] == 1


def test_bom_audit_catches_drift_dnp_qty_automatch_cv_ceiling_and_square_pin(tmp_path: Path, capsys) -> None:
    board = {
        "units": "mm",
        "layers": ["TOP", "BOT"],
        "comps": {
            # 1. PCB internal MPN drifted (Comment updated to new VIO transceiver, MPN stuck on old Vref transceiver)
            "U_CAN": {
                "pkg": "HVSON-8",
                "comment": "TJA1044GTK/3Z",
                "mpn": "SIT1050TK",
                "part_code": "C2157795",
                "pads": [{"pin": "1", "net": "CAN_TX", "hole": 0.0}],
            },
            # 2. High-CV 0402 22uF/25V MLCC exceeding standard 10V 0402 ceiling + missing PCB part_code
            "C_PWR": {
                "pkg": "C-0402",
                "comment": "22uF/25V",
                "mpn": "",
                "part_code": "",
                "pads": [{"pin": "1", "net": "VIN_24V", "hole": 0.0}],
            },
            # 3. 2.54mm square pin header (0.64 mm square -> 0.905 mm diagonal) inside 0.90 mm finished hole!
            "J_AUX": {
                "pkg": "HDR-1X3",
                "comment": "Header 3",
                "mpn": "PZ254V-11-03P",
                "part_code": "C2937625",
                "pin_square_mm": 0.64,
                "pads": [{"pin": "1", "net": "PWM1", "th": True, "hole": 0.90}],
            },
            # 4. Two decoupling caps with same supplier code but split Comments ("104" vs "100nF")
            "C_DEC1": {
                "pkg": "C-0201",
                "comment": "104",
                "mpn": "CL03A104KO3NNNC",
                "part_code": "C307380",
                "pads": [{"pin": "1", "net": "+3V3", "hole": 0.0}],
            },
            "C_DEC2": {
                "pkg": "C-0201",
                "comment": "100nF",
                "mpn": "CL03A104KO3NNNC",
                "part_code": "C307380",
                "pads": [{"pin": "1", "net": "+3V3", "hole": 0.0}],
            },
            # 5. DNP resistor still holding an active purchase code on PCB
            "R_OPT": {
                "pkg": "R-0201",
                "comment": "10K",
                "dnp": True,
                "part_code": "C473048",
                "pads": [{"pin": "1", "net": "CFG", "hole": 0.0}],
            },
            # 6. Mechanical mounting hole (automatically ignored)
            "H1": {
                "pkg": "M3_HOLE",
                "pads": [],
            },
        },
    }

    bom_csv = "\n".join(
        [
            "Comment,Designator,Footprint,MPN,LCSC Part #,Quantity",
            "TJA1044GTK/3Z,U_CAN,HVSON-8,TJA1044GTK/3Z,C2157795,1",
            # Pre-multiplied 5-board batch quantity (5 instead of 1) + bare Comment without part code!
            "22uF,C_PWR,C-0402,,,5",
            "Header 3,J_AUX,HDR-1X3,PZ254V-11-03P,C2937625,1",
            '104,"C_DEC1, C_DEC2",C-0201,CL03A104KO3NNNC,C307380,2',
        ]
    )
    bp = tmp_path / "board.json"
    cp = tmp_path / "bom.csv"
    bp.write_text(json.dumps(board), encoding="utf-8")
    cp.write_text(bom_csv, encoding="utf-8")

    rows = load_bom_rows(cp)
    rep = audit_bom_sync(board, rows)
    assert rep["ok"] is False
    assert rep["fitted_count"] == 5
    assert rep["dnp_count"] == 1
    assert rep["mechanical_count"] == 1

    rules = rep["counts"]
    assert rules.get("PCB_PARAM_DRIFT") == 1
    assert rules.get("DNP_ACTIVE_PART_CODE") == 1
    assert rules.get("BOM_QTY_MISMATCH") == 1
    assert rules.get("AMBIGUOUS_COMMENT_AUTOMATCH") == 1
    assert rules.get("HIGH_CV_PACKAGE_CEILING") == 1
    assert rules.get("SQUARE_PIN_HOLE_INTERFERENCE") == 1
    assert rules.get("SPLIT_COMMENT_FOR_SAME_PART") == 1

    # Now fix all issues (0805 cap, 1.02 mm hole, synced MPN & part_code, cleared DNP code, unified Comment, unit qty)
    board["comps"]["U_CAN"]["mpn"] = "TJA1044GTK/3Z"
    board["comps"]["C_PWR"] = {
        "pkg": "C-0805-PWR",
        "comment": "22uF/25V",
        "mpn": "CL21A226MAQNNNE",
        "part_code": "C45783",
        "pads": [{"pin": "1", "net": "VIN_24V", "hole": 0.0}],
    }
    board["comps"]["J_AUX"]["pads"][0]["hole"] = 1.02
    board["comps"]["C_DEC2"]["comment"] = "104"
    board["comps"]["R_OPT"]["part_code"] = ""
    bp.write_text(json.dumps(board), encoding="utf-8")

    clean_csv = "\n".join(
        [
            "Comment,Designator,Footprint,MPN,LCSC Part #,Quantity",
            "TJA1044GTK/3Z,U_CAN,HVSON-8,TJA1044GTK/3Z,C2157795,1",
            "22uF/25V,C_PWR,C-0805-PWR,CL21A226MAQNNNE,C45783,1",
            "Header 3,J_AUX,HDR-1X3,PZ254V-11-03P,C2937625,1",
            '104,"C_DEC1, C_DEC2",C-0201,CL03A104KO3NNNC,C307380,2',
        ]
    )
    cp.write_text(clean_csv, encoding="utf-8")

    rc = main(["bom-audit", str(bp), "--bom", str(cp)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["error_count"] == 0
    assert out["warning_count"] == 0
