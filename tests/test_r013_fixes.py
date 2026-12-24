"""Synthetic regression tests for EasyEDA LAYER_PHYS mm-vs-mil detection,
unconditional physical stackup thickness plausibility auditing, and
DAT/DATA/SDAT infix differential-pair auto-detection.

Strictly generic geometry — zero board-specific names, coordinates, or local paths.
"""
from __future__ import annotations

import pytest

from pcbtwin.checks.diff_pair import _pair_candidates, auto_detect_diff_pairs
from pcbtwin.checks.stackup import audit_stackup, parse_easyeda_pcb_records_stackup


def _make_4l_phys_records(
    *,
    canvas_unit: str,
    cu_thickness: float,
    diel_thickness: float,
    sm_thickness: float | None = None,
) -> list[tuple[dict, dict]]:
    recs: list[tuple[dict, dict]] = [
        ({"type": "CANVAS", "id": "cv1"}, {"unit": canvas_unit}),
        ({"type": "LAYER", "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top"}),
        ({"type": "LAYER", "id": '["LAYER",2]'}, {"layerType": "BOT", "layerName": "Bottom"}),
        ({"type": "LAYER", "id": '["LAYER",15]'}, {"layerType": "INNER", "layerName": "Inner1"}),
        ({"type": "LAYER", "id": '["LAYER",16]'}, {"layerType": "INNER", "layerName": "Inner2"}),
    ]
    z = 0
    if sm_thickness is not None:
        recs.append(
            (
                {"type": "LAYER_PHYS", "id": "sm_t"},
                {"zIndex": z, "layerId": 5, "name": "Top Solder", "thickness": sm_thickness, "permittivity": 3.8},
            )
        )
        z += 1
    rows = [
        (1, "Top Layer", cu_thickness, "Copper", None),
        (100, "Prepreg 1", diel_thickness, "FR4", 4.3),
        (15, "Inner 1", cu_thickness, "Copper", None),
        (101, "Core 1", diel_thickness, "FR4", 4.3),
        (16, "Inner 2", cu_thickness, "Copper", None),
        (102, "Prepreg 2", diel_thickness, "FR4", 4.3),
        (2, "Bottom Layer", cu_thickness, "Copper", None),
    ]
    for lid, name, th, mat, dk in rows:
        body: dict = {"zIndex": z, "layerId": lid, "name": name, "thickness": th, "material": mat}
        if dk is not None:
            body["permittivity"] = dk
        recs.append(({"type": "LAYER_PHYS", "id": f"lp_{z}"}, body))
        z += 1
    if sm_thickness is not None:
        recs.append(
            (
                {"type": "LAYER_PHYS", "id": "sm_b"},
                {"zIndex": z, "layerId": 6, "name": "Bottom Solder", "thickness": sm_thickness, "permittivity": 3.8},
            )
        )
    return recs


# ---------------------------------------------------------------------------
# 1. EasyEDA LAYER_PHYS mm-vs-mil detection (never blindly trust CANVAS.unit)
# ---------------------------------------------------------------------------


def test_parse_easyeda_layer_phys_detects_mm_without_trusting_canvas_unit() -> None:
    # Direct mm storage: 4 * 0.034 + 3 * 0.254 = 0.898 mm
    recs_mm = _make_4l_phys_records(canvas_unit="mm", cu_thickness=0.034, diel_thickness=0.254)
    st_mm = parse_easyeda_pcb_records_stackup(recs_mm, source="synth_mm.epro2")
    assert st_mm is not None
    assert st_mm["thickness_unit_detected"] == "mm"
    assert st_mm["copper_layer_count"] == 4
    assert st_mm["total_copper_mm"] == pytest.approx(0.136, abs=1e-6)
    assert st_mm["total_dielectric_mm"] == pytest.approx(0.762, abs=1e-6)
    assert st_mm["total_thickness_mm"] == pytest.approx(0.898, abs=1e-6)
    rep_mm = audit_stackup(st_mm)
    assert rep_mm["ok"] is True

    # CANVAS.unit == "mm" with mil-stored LAYER_PHYS MUST remain mil!
    # 4 * 1.378 mil + 3 * 18.898 mil + 2 * 0.394 mil = 62.994 mil ~= 1.600048 mm
    recs_mil_on_mm_canvas = _make_4l_phys_records(
        canvas_unit="mm",
        cu_thickness=1.378,
        diel_thickness=18.898,
        sm_thickness=0.394,
    )
    st_mil = parse_easyeda_pcb_records_stackup(recs_mil_on_mm_canvas, source="synth_mil.epro2")
    assert st_mil is not None
    assert st_mil["thickness_unit_detected"] == "mil"
    assert st_mil["total_thickness_mm"] == pytest.approx(1.600048, abs=1e-4)
    rep_mil = audit_stackup(st_mil)
    assert rep_mil["ok"] is True


def test_parse_easyeda_layer_phys_direct_mm_with_soldermask_and_explicit_suffix() -> None:
    recs_sm = _make_4l_phys_records(
        canvas_unit="mil",
        cu_thickness=0.035,
        diel_thickness=0.48,
        sm_thickness=0.01,
    )
    st_sm = parse_easyeda_pcb_records_stackup(recs_sm, source="synth_mm_sm.epro2")
    assert st_sm is not None
    assert st_sm["thickness_unit_detected"] == "mm"
    assert st_sm["total_soldermask_mm"] == pytest.approx(0.02, abs=1e-6)
    assert st_sm["total_thickness_mm"] == pytest.approx(1.60, abs=1e-6)

    # Explicit unit string suffixes stay exact and are not double-scaled
    recs_sfx = _make_4l_phys_records(canvas_unit="mm", cu_thickness="0.035mm", diel_thickness="18.898mil")  # type: ignore[arg-type]
    st_sfx = parse_easyeda_pcb_records_stackup(recs_sfx, source="synth_sfx.epro2")
    assert st_sfx is not None
    assert st_sfx["total_copper_mm"] == pytest.approx(0.140, abs=1e-4)
    assert st_sfx["total_dielectric_mm"] == pytest.approx(3 * 18.898 * 0.0254, abs=1e-4)


# ---------------------------------------------------------------------------
# 2. Unconditional IMPLAUSIBLE_THICKNESS guard in audit_stackup()
# ---------------------------------------------------------------------------


def test_audit_stackup_flags_implausible_thickness_without_nominal() -> None:
    underscaled = {
        "source": "synth_underscaled.json",
        "format": "easyeda-layer-phys",
        "copper_layer_count": 4,
        "total_thickness_mm": 0.022809,
        "layers": [
            {"name": "Top Layer", "kind": "copper", "copper_mm": 0.000864, "dielectric_mm": 0.0},
            {"name": "Diel 1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.006452},
            {"name": "Inner 1", "kind": "copper", "copper_mm": 0.000864, "dielectric_mm": 0.0},
            {"name": "Diel 2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.006452},
            {"name": "Inner 2", "kind": "copper", "copper_mm": 0.000864, "dielectric_mm": 0.0},
            {"name": "Diel 3", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.006452},
            {"name": "Bottom Layer", "kind": "copper", "copper_mm": 0.000864, "dielectric_mm": 0.0},
        ],
    }
    rep = audit_stackup(underscaled)  # nominal_thickness_mm is None
    assert rep["ok"] is False
    hits = [f for f in rep["findings"] if f["code"] == "IMPLAUSIBLE_THICKNESS"]
    assert len(hits) == 1
    assert hits[0]["severity"] == "error"
    assert "39.37" in hits[0]["message"]

    # Copper-only under-scaled board (total >= 0.20 but min copper < 0.005 mm) also caught
    thin_cu = {
        "copper_layer_count": 4,
        "total_thickness_mm": 1.50,
        "layers": [
            {"name": "Top", "kind": "copper", "copper_mm": 0.001, "dielectric_mm": 0.0},
            {"name": "D1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.50},
            {"name": "L2", "kind": "copper", "copper_mm": 0.001, "dielectric_mm": 0.0},
            {"name": "D2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.50},
            {"name": "L3", "kind": "copper", "copper_mm": 0.001, "dielectric_mm": 0.0},
            {"name": "D3", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": 0.496},
            {"name": "Bot", "kind": "copper", "copper_mm": 0.001, "dielectric_mm": 0.0},
        ],
    }
    rep_cu = audit_stackup(thin_cu)
    assert rep_cu["ok"] is False
    assert any(f["code"] == "IMPLAUSIBLE_THICKNESS" for f in rep_cu["findings"])

    # Valid 0.898 mm and 1.60 mm 4-layer stackups pass cleanly
    for cu, diel in ((0.034, 0.254), (0.035, 0.48)):
        valid = {
            "copper_layer_count": 4,
            "total_thickness_mm": round(4 * cu + 3 * diel, 6),
            "layers": [
                {"name": "Top", "kind": "copper", "copper_mm": cu, "dielectric_mm": 0.0},
                {"name": "D1", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": diel},
                {"name": "L2", "kind": "copper", "copper_mm": cu, "dielectric_mm": 0.0},
                {"name": "D2", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": diel},
                {"name": "L3", "kind": "copper", "copper_mm": cu, "dielectric_mm": 0.0},
                {"name": "D3", "kind": "dielectric", "copper_mm": 0.0, "dielectric_mm": diel},
                {"name": "Bot", "kind": "copper", "copper_mm": cu, "dielectric_mm": 0.0},
            ],
        }
        assert audit_stackup(valid)["ok"] is True


# ---------------------------------------------------------------------------
# 3. auto_detect_diff_pairs DAT / DATA / SDAT infix P/N support + guards
# ---------------------------------------------------------------------------


def test_auto_detect_diff_pairs_dat_data_sdat_infix_and_guards() -> None:
    nets = {
        # New DAT / DATA / SDAT infix P/N pairs
        "HOST_DATP0",
        "HOST_DATN0",
        "CSI_DATAP1",
        "CSI_DATAN1",
        "BUS_SDATP0",
        "BUS_SDATN0",
        "PHY_DATA_P0",
        "PHY_DATA_N0",
        # Existing conventions stay intact
        "LANE_TXP0",
        "LANE_TXN0",
        "VID_CLK+",
        "VID_CLK-",
        "MEM_LDQSP",
        "MEM_LDQSN",
        "BK0_L1P",
        "BK0_L1N",
        # Single-ended false-positive guards
        "DATA0",
        "DATA1",
        "SDA",
        "SCL",
        "UPDATE_FLAG",
        "DAT_EN",
    }
    detected = set(auto_detect_diff_pairs(nets))
    expected = {
        ("HOST_DATP0", "HOST_DATN0"),
        ("CSI_DATAP1", "CSI_DATAN1"),
        ("BUS_SDATP0", "BUS_SDATN0"),
        ("PHY_DATA_P0", "PHY_DATA_N0"),
        ("LANE_TXP0", "LANE_TXN0"),
        ("VID_CLK+", "VID_CLK-"),
        ("MEM_LDQSP", "MEM_LDQSN"),
        ("BK0_L1P", "BK0_L1N"),
    }
    assert detected == expected
    cands = _pair_candidates("HOST_DATP0")
    assert "HOST_DATN0" in cands
    assert len(cands) == len(set(cands))
