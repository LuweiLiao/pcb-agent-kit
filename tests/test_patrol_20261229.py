"""Unit tests for 2026-12-29 silkscreen legend/length, STL watertightness, and 3D harness audits."""
from __future__ import annotations

import json
import math
import struct
from pathlib import Path

from pcbtwin.checks.mech_fit import audit_harness_routes, audit_stl_meshes
from pcbtwin.checks.silk_audit import audit_silkscreen
from pcbtwin.cli import main as cli_main


def _make_connector_board(
    *,
    legend_text: str = "RGB VDD G KEY",
    legend_x: float = 7.50,
    legend_y: float = 12.60,
    designator_ref: str = "C_FILT1",
) -> dict:
    conn_pads = [
        {"pin": "1", "ax": 5.625, "ay": 10.0, "w": 0.70, "h": 1.60, "shape": "rect", "layers": ["TOP"], "net": "RGB"},
        {"pin": "2", "ax": 6.875, "ay": 10.0, "w": 0.70, "h": 1.60, "shape": "rect", "layers": ["TOP"], "net": "VDD"},
        {"pin": "3", "ax": 8.125, "ay": 10.0, "w": 0.70, "h": 1.60, "shape": "rect", "layers": ["TOP"], "net": "GND"},
        {"pin": "4", "ax": 9.375, "ay": 10.0, "w": 0.70, "h": 1.60, "shape": "rect", "layers": ["TOP"], "net": "KEY"},
        {"pin": "MP1", "ax": 4.20, "ay": 10.8, "w": 1.20, "h": 1.80, "shape": "rect", "layers": ["TOP"], "net": "GND"},
        {"pin": "MP2", "ax": 10.80, "ay": 10.8, "w": 1.20, "h": 1.80, "shape": "rect", "layers": ["TOP"], "net": "GND"},
    ]
    cap_pads = [
        {"pin": "1", "ax": 22.0, "ay": 10.0, "w": 0.60, "h": 0.60, "shape": "rect", "layers": ["TOP"], "net": "VDD"},
        {"pin": "2", "ax": 23.0, "ay": 10.0, "w": 0.60, "h": 0.60, "shape": "rect", "layers": ["TOP"], "net": "GND"},
    ]
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "nets": {"RGB": 1, "VDD": 2, "GND": 3, "KEY": 4},
        "comps": {
            "J_LINK": {
                "x": 7.50,
                "y": 10.0,
                "side": "TOP",
                "pkg": "CONN-SMD_4P-P1.25",
                "pads": conn_pads,
                "designator_label": {
                    "text": "J_LINK",
                    "x": 7.50,
                    "y": 8.20,
                    "side": "TOP",
                    "visible": True,
                },
            },
            designator_ref: {
                "x": 22.50,
                "y": 10.0,
                "side": "TOP",
                "pkg": "C0402",
                "pads": cap_pads,
                "designator_label": {
                    "text": designator_ref,
                    "x": 22.50,
                    "y": 11.10,
                    "side": "TOP",
                    "visible": True,
                },
            },
        },
        "silk_texts": [
            {
                "id": "leg1",
                "text": legend_text,
                "x": legend_x,
                "y": legend_y,
                "rot": 0.0,
                "font_size_mm": 1.0,
                "side": "TOP",
                "visible": True,
            }
        ],
        "tracks": [],
        "vias": [],
        "regions": [],
    }


def test_silk_designator_too_long_and_pin_legend_offset(tmp_path: Path):
    # Aligned pinout legend & concise designators -> 0 warnings, 0 info
    clean_board = _make_connector_board(legend_x=7.50, legend_y=12.60, designator_ref="C_FILT1")
    rep_ok = audit_silkscreen(clean_board)
    assert rep_ok["ok"] is True
    assert rep_ok["warning_count"] == 0
    assert rep_ok["info_count"] == 0

    # Shifted 9.50 mm left (x=-2.00 vs +7.50) + 15-char semantic designator
    drifted_board = _make_connector_board(
        legend_x=-2.00,
        legend_y=12.60,
        designator_ref="C_RF_SUB_RX_BLK",
    )
    rep_bad = audit_silkscreen(drifted_board)
    assert rep_bad["ok"] is True
    assert rep_bad["by_rule"].get("SILK_PIN_LEGEND_OFFSET") == 1
    assert rep_bad["by_rule"].get("SILK_DESIGNATOR_TOO_LONG") == 1
    off_finding = next(f for f in rep_bad["findings"] if f["rule"] == "SILK_PIN_LEGEND_OFFSET")
    assert off_finding["nearest_connector"] == "J_LINK"
    assert abs(off_finding["lateral_shift_mm"] - 9.5) < 0.05

    # Prose board notes must NOT false-positive as pinout legends
    for note in ("5V ONE SOURCE", "BMS PACK ONLY", "REV 1.3 TOP", "USB TO TTL"):
        note_board = _make_connector_board(legend_text=note, legend_x=-2.00, legend_y=12.60)
        rep_note = audit_silkscreen(note_board)
        assert "SILK_PIN_LEGEND_OFFSET" not in rep_note["by_rule"]

    # CLI flags round-trip
    bpath = tmp_path / "board.json"
    bpath.write_text(json.dumps(drifted_board), encoding="utf-8")
    out_p = tmp_path / "silk_rep.json"
    rc = cli_main(["silk-audit", str(bpath), "--max-designator-chars", "12", "--max-legend-offset", "2.5", "-o", str(out_p)])
    assert rc == 0
    saved = json.loads(out_p.read_text(encoding="utf-8"))
    assert saved["by_rule"]["SILK_PIN_LEGEND_OFFSET"] == 1
    assert saved["by_rule"]["SILK_DESIGNATOR_TOO_LONG"] == 1


def _write_binary_stl(path: Path, tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]) -> None:
    buf = bytearray(b"solid binary_header_test".ljust(80, b"\0"))
    buf += struct.pack("<I", len(tris))
    for v0, v1, v2 in tris:
        buf += struct.pack("<12fH", 0.0, 0.0, 0.0, *v0, *v1, *v2, 0)
    path.write_bytes(bytes(buf))


def _tetra_triangles():
    v0 = (0.0, 0.0, 0.0)
    v1 = (2.0, 0.0, 0.0)
    v2 = (0.0, 2.0, 0.0)
    v3 = (0.0, 0.0, 2.0)
    return [
        (v0, v2, v1),
        (v0, v1, v3),
        (v0, v3, v2),
        (v1, v2, v3),
    ]


def test_stl_mesh_watertightness_and_defects(tmp_path: Path):
    # 1. Valid watertight binary STL (even when 80-byte header begins with 'solid ')
    bin_ok = tmp_path / "part_ok.stl"
    tris = _tetra_triangles()
    _write_binary_stl(bin_ok, tris)

    # 2. Valid watertight ASCII STL
    asc_ok = tmp_path / "part_ascii_ok.stl"
    lines = ["solid part"]
    for a, b, c in tris:
        lines.append("  facet normal 0 0 1")
        lines.append("    outer loop")
        for vx, vy, vz in (a, b, c):
            lines.append(f"      vertex {vx} {vy} {vz}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid part")
    asc_ok.write_text("\n".join(lines), encoding="utf-8")

    rep_ok = audit_stl_meshes([bin_ok, asc_ok])
    assert rep_ok["ok"] is True
    assert rep_ok["error_count"] == 0
    assert all(f["watertight"] is True for f in rep_ok["files"])
    assert abs(rep_ok["files"][0]["volume_mm3"] - (4.0 / 3.0)) < 1e-3

    # 3. Open boundary (missing face), non-manifold T-fin, and degenerate collapsed face
    bad_stl = tmp_path / "part_bad.stl"
    bad_tris = tris[:-1] + [
        ((0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (1.0, -1.0, 1.0)),  # 3rd face on edge v0-v1
        ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)),  # collapsed degenerate face
    ]
    _write_binary_stl(bad_stl, bad_tris)
    rep_bad = audit_stl_meshes([bad_stl])
    assert rep_bad["ok"] is False
    codes = {f["code"] for f in rep_bad["findings"]}
    assert "STL_OPEN_BOUNDARY_EDGES" in codes
    assert "STL_NON_MANIFOLD_EDGES" in codes
    assert "STL_DEGENERATE_TRIANGLES" in codes

    # CLI integration
    rc_ok = cli_main(["mech-fit", "--stl", str(bin_ok), str(asc_ok)])
    assert rc_ok == 0
    rc_bad = cli_main(["mech-fit", "--stl", str(bad_stl)])
    assert rc_bad == 2


def test_harness_routes_straight_exit_bend_ratio_and_self_ignore(tmp_path: Path):
    # Dense 0.15 mm quantized points on a smooth R=3.2 mm 90-deg arc with 4 mm straight exits (OD=1.5 mm -> R/OD=2.13)
    smooth_pts = [[0.0, round(0.5 * i, 2), 0.0] for i in range(9)]  # y: 0 -> 4.0 along +Y
    r_arc = 3.2
    n_arc = 36
    for k in range(1, n_arc + 1):
        ang = (0.5 * math.pi) * (k / n_arc)
        px = round(r_arc * (1.0 - math.cos(ang)), 2)
        py = round(4.0 + r_arc * math.sin(ang), 2)
        smooth_pts.append([px, py, 0.0])
    for i in range(1, 9):
        smooth_pts.append([round(r_arc + 0.5 * i, 2), round(4.0 + r_arc, 2), 0.0])

    good_spec = {
        "check_harn_vs_plug": True,
        "segments": [
            {
                "id": "H_GOOD",
                "od_mm": 1.5,
                "from_connector": "MB.J_AUX",
                "to_connector": "SB.J_AUX",
                "start_mouth_vec": [0.0, 1.0, 0.0],
                "end_mouth_vec": [-1.0, 0.0, 0.0],
                "points": smooth_pts,
            }
        ],
    }
    rep_good = audit_harness_routes(good_spec, min_exit_stub_mm=3.0, min_bend_ratio=1.4)
    assert rep_good["ok"] is True
    assert rep_good["findings"] == []
    assert rep_good["segments"][0]["bend_ratio"] >= 1.9

    # Bad spec: blind self-ignore + immediate 105-deg fold-back exit + tight R=0.8 mm kink on OD=2.0 mm wire
    bad_spec = {
        "check_harn_vs_plug": False,
        "segments": [
            {
                "id": "H_BAD",
                "od_mm": 2.0,
                "from_connector": "MB.J_NTC",
                "ignore": ["own_connector", "MB.J_NTC"],
                "start_mouth_vec": [0.0, 1.0, 0.0],
                "points": [
                    [0.0, 0.0, 0.0],
                    [2.5, -0.7, 0.0],
                    [5.0, -0.7, 0.0],
                    [5.0, 4.0, 0.0],
                ],
            }
        ],
    }
    rep_bad = audit_harness_routes(bad_spec, min_exit_stub_mm=3.0, min_bend_ratio=1.4)
    assert rep_bad["ok"] is False
    codes = {f["code"] for f in rep_bad["findings"]}
    assert "HARNESS_BLIND_SELF_IGNORE" in codes
    assert "HARNESS_MISSING_STRAIGHT_EXIT" in codes
    assert "HARNESS_TIGHT_BEND_RADIUS" in codes

    hpath = tmp_path / "harness.json"
    hpath.write_text(json.dumps(good_spec), encoding="utf-8")
    assert cli_main(["mech-fit", "--harness-json", str(hpath)]) == 0
