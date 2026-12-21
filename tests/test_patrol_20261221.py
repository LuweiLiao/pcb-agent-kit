"""Regression tests for 2026-12-21 patrol upgrades:
- Cross-segment open-copper ``BAD_CORNER``, ``NON_ORTHO_TEE``, and merged-copper ``PAD_ACUTE_NOTCH``
  in ``pcbtwin.checks.net_audit.scan_craft_defects``;
- ``.zip`` archive support, ``SILK_ON_PLUGGED_VIA_HOLE`` warning, and post-Gerber DNP/testpoint
  solder-paste stripping (``strip_gerber_paste`` / ``pcbtwin gerber-audit --strip-paste-refs``).
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

from pcbtwin.checks import audit_gerber_dir, scan_craft_defects, strip_gerber_paste
from pcbtwin.cli import main as cli_main


def _make_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    arot: float = 0.0,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "hole": 0.0,
        "ax": ax,
        "ay": ay,
        "arot": arot,
        "shape": shape,
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": arot,
    }


def _make_board(comps: dict | None = None) -> dict:
    return {
        "units": "mm",
        "origin_mil": [1000.0, 1000.0],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "cutouts": [],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "comps": comps or {},
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
        "compregions": [],
    }


def test_cross_segment_bad_corner_non_ortho_tee_and_pad_acute_notch() -> None:
    board = _make_board(
        comps={
            "U1": {
                "pkg": "QFN-32",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    # Wide rectangular SMD pad entered obliquely at 45 deg -> PAD_ACUTE_NOTCH
                    _make_pad("1", "SIG_OBL", 0.0, 0.0, w=1.20, h=0.50),
                    # Identical rectangular SMD pad with clean perpendicular padfix stub -> 0 defects
                    _make_pad("2", "SIG_CLEAN", 0.0, -3.0, w=1.20, h=0.50),
                ],
            }
        }
    )
    route = {
        "tracks": [
            # 1) Two separate 2-point LINE primitives forming a 90-deg L-corner in open copper
            {"id": "t_l1", "net": "SIG_L90", "layer": "TOP", "w": 0.15, "pts": [[2.0, 2.0], [5.0, 2.0]]},
            {"id": "t_l2", "net": "SIG_L90", "layer": "TOP", "w": 0.15, "pts": [[5.0, 2.0], [5.0, 5.0]]},
            # 2) Two separate 2-point LINE primitives meeting at 90 deg ON a via -> exempt
            {"id": "t_v1", "net": "SIG_VIA90", "layer": "TOP", "w": 0.15, "pts": [[2.0, 7.0], [5.0, 7.0]]},
            {"id": "t_v2", "net": "SIG_VIA90", "layer": "TOP", "w": 0.15, "pts": [[5.0, 7.0], [5.0, 9.0]]},
            # 3) Three separate 2-point signal LINEs forming a 90/135/135 fork without collinear trunk
            {"id": "t_f1", "net": "SIG_FORK", "layer": "TOP", "w": 0.15, "pts": [[-6.0, 4.0], [-4.0, 4.0]]},
            {"id": "t_f2", "net": "SIG_FORK", "layer": "TOP", "w": 0.15, "pts": [[-4.0, 4.0], [-2.5, 5.5]]},
            {"id": "t_f3", "net": "SIG_FORK", "layer": "TOP", "w": 0.15, "pts": [[-4.0, 4.0], [-2.5, 2.5]]},
            # 4) Same 90/135/135 Y-split on a power net -> exempt from NON_ORTHO_TEE
            {"id": "t_p1", "net": "VDD_3V3", "layer": "TOP", "w": 0.30, "pts": [[-6.0, 8.0], [-4.0, 8.0]]},
            {"id": "t_p2", "net": "VDD_3V3", "layer": "TOP", "w": 0.30, "pts": [[-4.0, 8.0], [-2.5, 9.5]]},
            {"id": "t_p3", "net": "VDD_3V3", "layer": "TOP", "w": 0.30, "pts": [[-4.0, 8.0], [-2.5, 6.5]]},
            # 5) Single 2-point 45-deg LINE starting at pad center and crossing straight pad edge
            {"id": "t_obl", "net": "SIG_OBL", "layer": "TOP", "w": 0.20, "pts": [[0.0, 0.0], [1.6, 1.6]]},
            # 6) Clean perpendicular pad exit followed by 135-deg bend outside pad
            {"id": "t_cl1", "net": "SIG_CLEAN", "layer": "TOP", "w": 0.20, "pts": [[0.0, -3.0], [0.0, -2.4]]},
            {"id": "t_cl2", "net": "SIG_CLEAN", "layer": "TOP", "w": 0.20, "pts": [[0.0, -2.4], [1.0, -1.4]]},
        ],
        "vias": [
            {"id": "v_ok", "net": "SIG_VIA90", "x": 5.0, "y": 7.0, "d": 0.45, "h": 0.20},
        ],
        "regions": [],
    }

    rep = scan_craft_defects(board, route)
    by_net_kind = {(f["net"], f["kind"]) for f in rep["findings"]}

    assert ("SIG_L90", "BAD_CORNER") in by_net_kind
    assert ("SIG_VIA90", "BAD_CORNER") not in by_net_kind
    assert ("SIG_FORK", "NON_ORTHO_TEE") in by_net_kind
    assert ("VDD_3V3", "NON_ORTHO_TEE") not in by_net_kind
    assert ("SIG_OBL", "PAD_ACUTE_NOTCH") in by_net_kind
    assert not any(f["net"] == "SIG_CLEAN" for f in rep["findings"])


def test_gerber_zip_plugged_via_silk_and_strip_paste_cli(tmp_path: Path) -> None:
    # Board outline in Gerber space: [0..20] x [0..20] mm (center = (10, 10) mm)
    # In board.json space: [-10..10] x [-10..10] mm -> auto-aligned offset = (+10.0, +10.0) mm
    board = _make_board(
        comps={
            "C1": {
                "pkg": "C0402",
                "side": "TOP",
                "x": -5.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "dnp": False,
                "pads": [
                    _make_pad("1", "VDD", -5.5, 0.0, w=0.60, h=0.60),  # Gerber (4.5, 10.0)
                    _make_pad("2", "GND", -4.5, 0.0, w=0.60, h=0.60),  # Gerber (5.5, 10.0)
                ],
            },
            "C13": {
                "pkg": "C0402",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "dnp": True,
                "pads": [
                    _make_pad("1", "SIG1", -0.5, 0.0, w=0.60, h=0.60),  # Gerber (9.5, 10.0)
                    _make_pad("2", "GND", 0.5, 0.0, w=0.60, h=0.60),    # Gerber (10.5, 10.0)
                ],
            },
            "_FREE_PADS": {
                "pkg": "TESTPOINTS",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "mechanical": True,
                "pads": [
                    _make_pad("TP1", "SWDIO", 4.0, 0.0, w=0.90, h=0.90, shape="circle"),  # Gerber (14.0, 10.0)
                    _make_pad("TP2", "SWCLK", 6.0, 0.0, w=0.90, h=0.90, shape="circle"),  # Gerber (16.0, 10.0)
                ],
            },
        }
    )
    board_p = tmp_path / "board.json"
    board_p.write_text(json.dumps(board), encoding="utf-8")

    raw_dir = tmp_path / "gerber_raw"
    raw_dir.mkdir()

    # Board outline 0..20 x 0..20 mm
    gko = "\n".join(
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
    ) + "\n"
    (raw_dir / "Gerber_BoardOutlineLayer.GKO").write_text(gko, encoding="utf-8")

    # Top copper: pads for C1, C13, TP1, TP2 + plugged via pad at (10.0, 15.0) + exposed via pad at (15.0, 15.0)
    gtl = "\n".join(
        [
            "%FSLAX35Y35*%",
            "%MOMM*%",
            "%ADD10R,0.60000X0.60000*%",
            "%ADD11C,0.90000*%",
            "%ADD12C,0.60000*%",
            "%LPD*%",
            "D10*",
            "X450000Y1000000D03*",
            "X550000Y1000000D03*",
            "X950000Y1000000D03*",
            "X1050000Y1000000D03*",
            "D11*",
            "X1400000Y1000000D03*",
            "X1600000Y1000000D03*",
            "D12*",
            "X1000000Y1500000D03*",
            "X1500000Y1500000D03*",
            "M02*",
        ]
    ) + "\n"
    (raw_dir / "Gerber_TopLayer.GTL").write_text(gtl, encoding="utf-8")

    # Top soldermask: openings on SMD pads + exposed via at (15, 15), NO opening on plugged via at (10, 15)
    gts = "\n".join(
        [
            "%FSLAX35Y35*%",
            "%MOMM*%",
            "%ADD10R,0.70000X0.70000*%",
            "%ADD11C,1.00000*%",
            "%ADD12C,0.70000*%",
            "%LPD*%",
            "D10*",
            "X450000Y1000000D03*",
            "X550000Y1000000D03*",
            "X950000Y1000000D03*",
            "X1050000Y1000000D03*",
            "D11*",
            "X1400000Y1000000D03*",
            "X1600000Y1000000D03*",
            "D12*",
            "X1500000Y1500000D03*",
            "M02*",
        ]
    ) + "\n"
    (raw_dir / "Gerber_TopSolderMaskLayer.GTS").write_text(gts, encoding="utf-8")

    # Top silkscreen: stroke grazing 0.02 mm from plugged via hole at (10.0, 15.0, D=0.25 -> r=0.125)
    # Line width 0.15 -> half-width 0.075; centerline at y = 15.22 -> edge at y = 15.145 -> gap = 0.020 mm < 0.05 mm!
    gto = "\n".join(
        [
            "%FSLAX35Y35*%",
            "%MOMM*%",
            "%ADD10C,0.15000*%",
            "%LPD*%",
            "D10*",
            "X950000Y1522000D02*",
            "X1050000Y1522000D01*",
            "M02*",
        ]
    ) + "\n"
    (raw_dir / "Gerber_TopSilkscreenLayer.GTO").write_text(gto, encoding="utf-8")

    # Top paste: C1 & C13 emitted as G36..G37 regions (EasyEDA style), TP1 & TP2 emitted as modal D03 flashes,
    # followed by another modal D03 flash for a fitted pad at (16.0, 5.0) omitting X to test modal X preservation!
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

    gtp = "\n".join(
        [
            "%FSLAX35Y35*%",
            "%MOMM*%",
            "%ADD11C,0.80000*%",
            "%LPD*%",
            _rect_region(4.5, 10.0),
            _rect_region(5.5, 10.0),
            _rect_region(9.5, 10.0),
            _rect_region(10.5, 10.0),
            "D11*",
            "X1400000Y1000000D03*",
            "X1600000Y1000000D03*",
            # Fitted pad at X=16.0, Y=5.0 omitting modal X!
            "Y500000D03*",
            "M02*",
        ]
    ) + "\n"
    (raw_dir / "Gerber_TopPasteMaskLayer.GTP").write_text(gtp, encoding="utf-8")

    # Excellon drill: 0.25 mm via at (10.0, 15.0) [tented/plugged] and (15.0, 15.0) [open mask]
    drl = "\n".join(
        [
            "M48",
            "METRIC,TZ",
            "T01C0.2500",
            "%",
            "G90",
            "G05",
            "T01",
            "X010.0000Y015.0000",
            "X015.0000Y015.0000",
            "M30",
        ]
    ) + "\n"
    (raw_dir / "Drill_PTH_Through.DRL").write_text(drl, encoding="utf-8")

    # Package into a .zip archive
    raw_zip = tmp_path / "gerber_raw.zip"
    with zipfile.ZipFile(raw_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in sorted(raw_dir.iterdir()):
            zf.write(fp, fp.name)

    # 1) Auditing raw_zip directly catches PASTE_ON_FORBIDDEN_PAD on C13 + TP1..TP2 AND SILK_ON_PLUGGED_VIA_HOLE
    rep_before = audit_gerber_dir(
        raw_zip,
        board=board,
        paste_free_refs=["TP1..TP2"],
        paste_free_dnp=True,
    )
    assert not rep_before["ok"]
    paste_errs = [f for f in rep_before["findings"] if f["code"] == "PASTE_ON_FORBIDDEN_PAD"]
    silk_warns = [f for f in rep_before["findings"] if f["code"] == "SILK_ON_PLUGGED_VIA_HOLE"]
    assert len(paste_errs) == 4  # C13.1, C13.2, TP1, TP2
    assert len(silk_warns) == 1
    assert silk_warns[0]["x"] == 10.0 and silk_warns[0]["y"] == 15.0

    # 2) Strip paste via CLI into a clean .zip and audit in one command
    clean_zip = tmp_path / "gerber_clean.zip"
    out_rep_json = tmp_path / "clean_audit.json"
    rc = cli_main(
        [
            "gerber-audit",
            str(raw_zip),
            "--board-json",
            str(board_p),
            "--strip-paste-dnp",
            "--strip-paste-refs",
            "TP1..TP2",
            "--strip-paste-out",
            str(clean_zip),
            "-o",
            str(out_rep_json),
        ]
    )
    assert rc == 0
    rep_after = json.loads(out_rep_json.read_text(encoding="utf-8"))
    assert rep_after["ok"] is True
    assert rep_after["error_count"] == 0
    assert not any(f["code"] == "PASTE_ON_FORBIDDEN_PAD" for f in rep_after["findings"])
    assert rep_after["paste_strip"]["stripped_regions"] == 2
    assert rep_after["paste_strip"]["stripped_flashes"] == 2
    assert rep_after["paste_strip"]["max_residual_target_area_mm2"] == 0.0
    assert rep_after["paste_strip"]["max_outside_sym_diff_mm2"] == 0.0

    # Verify all non-paste files in clean_zip are byte-for-byte identical to raw_zip
    with zipfile.ZipFile(raw_zip, "r") as zr, zipfile.ZipFile(clean_zip, "r") as zc:
        assert sorted(zr.namelist()) == sorted(zc.namelist())
        for name in zr.namelist():
            if name.endswith(".GTP"):
                assert zr.read(name) != zc.read(name)
            else:
                assert zr.read(name) == zc.read(name), f"Non-paste file {name} was altered!"
