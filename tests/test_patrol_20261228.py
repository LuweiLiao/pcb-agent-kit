"""Unit tests for 2026-12-28 gerber-audit untruncated counts, deterministic ordering, --max-per-kind & --roi."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from shapely.geometry import Point, Polygon, box
from shapely.ops import unary_union

from pcbtwin.checks.gerber_audit import audit_gerber_dir, audit_gerber_geometry
from pcbtwin.cli import main as cli_main


def test_gerber_audit_untruncated_counts_and_unlimited_mode():
    """Verify exact untruncated counts when findings exceed the default 50-item cap and when max_findings_per_kind=0."""
    cu = box(0.0, 0.0, 120.0, 40.0)
    mask_openings = box(115.0, 35.0, 118.0, 38.0)  # Vias in x=2..80, y=5..25 are all tented/plugged

    drills: list[dict[str, object]] = []
    silk_top_bars = []
    silk_bot_bars = []
    # 72 tented vias overlapped on GTO + 58 overlapped on GBO = 130 true hits (> 50+50 cap)
    for idx in range(72):
        vx = 2.0 + (idx % 18) * 3.0
        vy = 5.0 + (idx // 18) * 4.0
        drills.append({"x": vx, "y": vy, "dia": 0.20, "plated": True, "slot": False})
        silk_top_bars.append(box(vx - 0.30, vy - 0.08, vx + 0.30, vy + 0.08))
        if idx < 58:
            silk_bot_bars.append(box(vx - 0.30, vy - 0.08, vx + 0.30, vy + 0.08))

    rep_capped = audit_gerber_geometry(
        copper_layers={"GTL": cu, "GBL": cu},
        drills=drills,
        mask_layers={"GTS": mask_openings, "GBS": mask_openings},
        silk_layers={"GTO": unary_union(silk_top_bars), "GBO": unary_union(silk_bot_bars)},
        min_annular_ring_mm=0.10,
        max_findings_per_kind=50,
    )
    assert rep_capped["ok"] is True
    assert rep_capped["truncated"] is True
    assert rep_capped["warning_count"] == 100
    assert rep_capped["total_untruncated_findings"] == 130
    assert rep_capped["untruncated_counts"]["SILK_ON_PLUGGED_VIA_HOLE:GTO"] == 72
    assert rep_capped["untruncated_counts"]["SILK_ON_PLUGGED_VIA_HOLE:GBO"] == 58
    assert rep_capped["untruncated_by_code"]["SILK_ON_PLUGGED_VIA_HOLE"] == 130
    assert rep_capped["truncated_omitted_counts"] == {
        "SILK_ON_PLUGGED_VIA_HOLE:GTO": 22,
        "SILK_ON_PLUGGED_VIA_HOLE:GBO": 8,
    }

    rep_all = audit_gerber_geometry(
        copper_layers={"GTL": cu, "GBL": cu},
        drills=drills,
        mask_layers={"GTS": mask_openings, "GBS": mask_openings},
        silk_layers={"GTO": unary_union(silk_top_bars), "GBO": unary_union(silk_bot_bars)},
        min_annular_ring_mm=0.10,
        max_findings_per_kind=0,
    )
    assert rep_all["truncated"] is False
    assert rep_all["truncated_omitted_counts"] == {}
    assert len(rep_all["findings"]) == 130
    assert rep_all["warning_count"] == 130


def test_gerber_audit_deterministic_sorting_prevents_remote_eco_jitter():
    """Verify local copper patching at one end of a plane does not reshuffle top-K findings outside the ECO zone."""
    plane_base = box(0.0, 0.0, 140.0, 40.0)
    # Carve 60 deterministic narrow air slits (width 0.08 mm < 0.127 mm) with distinct lengths across x=25..135
    cutouts = []
    for idx in range(60):
        sx = 25.0 + (idx % 20) * 5.0
        sy = 5.0 + (idx // 20) * 10.0
        slen = 0.60 + (idx % 17) * 0.07 + (idx // 20) * 0.03
        cutouts.append(box(sx, sy, sx + 0.08, sy + slen))
    # Plus 2 local narrow slits inside an ECO zone near x=4..8, y=4..8
    eco_slit_l = box(5.0, 5.0, 5.08, 5.90)
    eco_slit_r = box(8.0, 5.0, 8.08, 5.90)

    cu_before = plane_base.difference(unary_union(cutouts + [eco_slit_l, eco_slit_r]))
    # Local ECO fills the two local slits at x=5..8 without touching x>=25
    cu_after = plane_base.difference(unary_union(cutouts))

    rep_before = audit_gerber_geometry(
        copper_layers={"GTL": cu_before},
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.0,
        max_findings_per_kind=0,
    )
    rep_after = audit_gerber_geometry(
        copper_layers={"GTL": cu_after},
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.0,
        max_findings_per_kind=0,
    )
    assert rep_before["untruncated_counts"]["COPPER_MICRO_SLIT:GTL"] == 62
    assert rep_after["untruncated_counts"]["COPPER_MICRO_SLIT:GTL"] == 60

    remote_before = [(f["x"], f["y"], f["area_mm2"]) for f in rep_before["findings"] if f["x"] >= 20.0]
    remote_after = [(f["x"], f["y"], f["area_mm2"]) for f in rep_after["findings"] if f["x"] >= 20.0]
    assert remote_before == remote_after

    # ROI audit on ECO zone (0..15, 0..15) cleanly reports 2 -> 0 without remote noise
    roi_before = audit_gerber_geometry(
        copper_layers={"GTL": cu_before},
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.0,
        roi=(0.0, 0.0, 15.0, 15.0),
    )
    roi_after = audit_gerber_geometry(
        copper_layers={"GTL": cu_after},
        min_copper_gap_mm=0.127,
        min_copper_neck_mm=0.0,
        roi=(0.0, 0.0, 15.0, 15.0),
    )
    assert roi_before["roi"] == [0.0, 0.0, 15.0, 15.0]
    assert roi_before["warning_count"] == 2
    assert roi_after["warning_count"] == 0


def _write_minimal_rs274x_and_drl(gdir: Path) -> None:
    """Create a small valid RS-274X GTL + Excellon DRL pair with two close drill pairs (one near x=5, one near x=50)."""
    gtl = (
        "%FSLAX24Y24*%\n"
        "%MOMM*%\n"
        "%LPD*%\n"
        "G36*\n"
        "X0Y0D02*\n"
        "X600000Y0D01*\n"
        "X600000Y200000D01*\n"
        "X0Y200000D01*\n"
        "X0Y0D01*\n"
        "G37*\n"
        "M02*\n"
    )
    drl = (
        "M48\n"
        "METRIC,TZ\n"
        "T01C0.300\n"
        "%\n"
        "T01\n"
        "X5.000Y5.000\n"
        "X5.400Y5.000\n"
        "X50.000Y10.000\n"
        "X50.420Y10.000\n"
        "M30\n"
    )
    (gdir / "TopLayer.GTL").write_text(gtl, encoding="utf-8")
    (gdir / "Drill_PTH_Through.DRL").write_text(drl, encoding="utf-8")


def test_gerber_audit_cli_roi_and_max_per_kind(tmp_path: Path):
    gdir = tmp_path / "fab"
    gdir.mkdir()
    _write_minimal_rs274x_and_drl(gdir)

    rep_full = audit_gerber_dir(
        gdir,
        min_copper_gap_mm=0.0,
        min_copper_neck_mm=0.0,
        min_drill_gap_mm=0.20,
        min_annular_ring_mm=0.10,
        max_findings_per_kind=1,
    )
    assert rep_full["truncated"] is True
    assert rep_full["untruncated_counts"]["DRILL_TO_DRILL_SPACING"] == 2
    assert len(rep_full["findings"]) == 1
    # Deterministic worst-first sorting puts the tighter 0.10 mm gap (at x=5) ahead of 0.12 mm (at x=50)
    assert rep_full["findings"][0]["gap_mm"] == pytest.approx(0.10, abs=1e-3)

    out_roi = tmp_path / "roi_out.json"
    rc = cli_main(
        [
            "gerber-audit",
            str(gdir),
            "--min-drill-gap",
            "0.20",
            "--min-ring",
            "0.10",
            "--max-per-kind",
            "0",
            "--roi",
            "45,0,58,20",
            "-o",
            str(out_roi),
        ]
    )
    assert rc == 2  # 1 drill-to-drill error inside x=45..58 ROI
    saved = json.loads(out_roi.read_text(encoding="utf-8"))
    assert saved["roi"] == [45.0, 0.0, 58.0, 20.0]
    assert saved["truncated"] is False
    assert saved["error_count"] == 1
    assert saved["findings"][0]["x1"] == pytest.approx(50.0, abs=1e-3)

    with pytest.raises(ValueError, match="Invalid Gerber ROI"):
        audit_gerber_geometry(copper_layers={"GTL": Point(0, 0).buffer(1.0)}, roi=(10.0, 0.0, 5.0, 5.0))
