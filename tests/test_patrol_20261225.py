"""Regression tests for 2026-12-25 patrol upgrades in ``pcbtwin.checks.gerber_audit``:
- Same-polygon boundary-ring pairwise ``STRtree`` detection of short anti-pad-pinched
  hairline copper bridges (``COPPER_NARROW_NECK`` with exact ``neck_width_mm``) on split
  power and ground planes whose opening cusp area is below morphological area thresholds;
- Topological air-gap guard (C-shaped cutout across air is NOT misclassified as a copper neck)
  and plated drill-bore annular-ring exclusion;
- Open-in-paste via-in-pad detection (``VIA_IN_PASTE_VIPPO_NOTICE`` / ``via_in_paste_count``)
  flagging small plated thermal/VIPPO drills overlapping ``GTP``/``GBP`` paste apertures.
"""
from __future__ import annotations

import json
from pathlib import Path

from shapely.geometry import Point, box

from pcbtwin.checks.gerber_audit import audit_gerber_dir, audit_gerber_geometry
from pcbtwin.cli import main as cli_main


def test_ring_to_ring_pinched_copper_bridge_caught_on_power_plane() -> None:
    # Solid 10x10 mm inner split power plane with two circular anti-pad voids (R=0.45 mm)
    # separated by a 0.078 mm hairline copper bridge (< 0.127 mm limit).
    # Morphological opening alone leaves a tiny ~0.0015 mm^2 cusp (< 0.004 mm^2 filter),
    # whereas same-polygon boundary-ring distance catches the exact 0.078 mm bridge!
    hole_a = Point(4.0, 5.0).buffer(0.45, quad_segs=32)
    hole_b = Point(4.978, 5.0).buffer(0.45, quad_segs=32)
    # Also punch a hole 0.055 mm from the top exterior edge at y=10.0 -> 0.055 mm edge bridge
    hole_edge = Point(7.5, 9.495).buffer(0.45, quad_segs=32)
    power_plane = box(0.0, 0.0, 10.0, 10.0).difference(hole_a.union(hole_b).union(hole_edge))

    rep = audit_gerber_geometry(
        copper_layers={"G3": power_plane},
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.127,
    )
    assert rep["ok"] is True  # warnings do not fail hard error gate
    necks = [f for f in rep["findings"] if f["code"] == "COPPER_NARROW_NECK"]
    assert len(necks) == 2
    widths = sorted(f["neck_width_mm"] for f in necks)
    assert abs(widths[0] - 0.055) < 0.008
    assert abs(widths[1] - 0.078) < 0.008
    assert all(f.get("source") == "ring_bridge" for f in necks)


def test_air_gap_c_notch_and_drill_bore_not_false_positive_neck() -> None:
    # 1) C-shaped outer copper jaw with a 0.16 mm open air slot at x=0..3, y=4.92..5.08:
    #    exterior wraps around air (not a <0.127 mm copper neck).
    c_copper = box(0.0, 0.0, 10.0, 10.0).difference(box(-0.1, 4.90, 4.0, 5.10))
    # 2) Interior hole separated by a healthy 0.25 mm copper web from exterior -> clean!
    clean_hole = Point(7.0, 5.0).buffer(0.45, quad_segs=32)
    # 3) Plated drill bore (dia=0.20 -> r=0.10) punched inside a 0.44 mm pad near edge
    #    (annular ring = 0.12 mm < 0.127 mm, handled by annular-ring check, NOT ring_bridge neck)
    bore_hole = Point(2.0, 2.0).buffer(0.10, quad_segs=24)
    copper = c_copper.difference(clean_hole).difference(bore_hole)

    rep = audit_gerber_geometry(
        copper_layers={"GTL": copper},
        drills=[{"x": 2.0, "y": 2.0, "dia": 0.20, "plated": True}],
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.127,
        min_annular_ring_mm=0.10,
    )
    necks = [f for f in rep["findings"] if f["code"] == "COPPER_NARROW_NECK"]
    assert necks == []


def test_via_in_paste_vippo_notice_and_cli_summary(tmp_path: Path) -> None:
    gdir = tmp_path / "gerber_vippo"
    gdir.mkdir()

    # Board outline 0..15 x 0..15 mm
    (gdir / "Gerber_BoardOutlineLayer.GKO").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10C,0.15000*%",
                "%LPD*%",
                "D10*",
                "X0Y0D02*",
                "X1500000Y0D01*",
                "X1500000Y1500000D01*",
                "X0Y1500000D01*",
                "X0Y0D01*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # QFN 3x3 mm exposed thermal pad centered at (7.5, 7.5) on GTL, GTS, and GTP (4 window panes covering 4 thermal vias)
    (gdir / "Gerber_TopLayer.GTL").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10R,3.00000X3.00000*%",
                "%ADD11C,1.60000*%",
                "%LPD*%",
                "D10*",
                "X750000Y750000D03*",
                "D11*",
                "X300000Y300000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (gdir / "Gerber_TopSolderMaskLayer.GTS").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10R,3.10000X3.10000*%",
                "%ADD11C,1.70000*%",
                "%LPD*%",
                "D10*",
                "X750000Y750000D03*",
                "D11*",
                "X300000Y300000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Bottom soldermask: NO opening over the 4 thermal vias (tented on bottom!)
    (gdir / "Gerber_BottomSolderMaskLayer.GBS").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD11C,1.70000*%",
                "%LPD*%",
                "D11*",
                "X300000Y300000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Top paste: covers the 4 thermal vias at (7.0, 7.0), (8.0, 7.0), (7.0, 8.0), (8.0, 8.0)
    # plus a large 1.0 mm THT connector hole at (3.0, 3.0) which is > 0.50 mm so excluded from VIPPO via count
    (gdir / "Gerber_TopPasteMaskLayer.GTP").write_text(
        "\n".join(
            [
                "%FSLAX35Y35*%",
                "%MOMM*%",
                "%ADD10R,2.40000X2.40000*%",
                "%ADD11C,1.40000*%",
                "%LPD*%",
                "D10*",
                "X750000Y750000D03*",
                "D11*",
                "X300000Y300000D03*",
                "M02*",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Excellon drills: 4x 0.20 mm thermal vias + 1x 1.00 mm THT lead hole
    (gdir / "Drill_PTH_Through.DRL").write_text(
        "\n".join(
            [
                "M48",
                "METRIC,TZ",
                "T01C0.2000",
                "T02C1.0000",
                "%",
                "G90",
                "G05",
                "T01",
                "X007.0000Y007.0000",
                "X008.0000Y007.0000",
                "X007.0000Y008.0000",
                "X008.0000Y008.0000",
                "T02",
                "X003.0000Y003.0000",
                "M30",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rep = audit_gerber_dir(gdir)
    assert rep["ok"] is True
    assert rep["error_count"] == 0
    assert rep["via_in_paste_count"] == 4
    assert rep["info_count"] == 1
    notices = [f for f in rep["findings"] if f["code"] == "VIA_IN_PASTE_VIPPO_NOTICE"]
    assert len(notices) == 1
    assert notices[0]["layer"] == "GTP"
    assert notices[0]["count"] == 4
    assert notices[0]["opposite_tented_count"] == 4

    out_json = tmp_path / "vippo_out.json"
    rc = cli_main(["gerber-audit", str(gdir), "-o", str(out_json)])
    assert rc == 0
    saved = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved["via_in_paste_count"] == 4
    assert saved["info_count"] == 1
