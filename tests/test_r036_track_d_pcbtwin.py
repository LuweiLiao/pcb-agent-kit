"""Generic cross-board tests for A-R036-1..3 (orientation, pre-freeze fab, escape congestion, verify-freeze)."""
from __future__ import annotations

import copy
import json
import math
import subprocess
import sys
from pathlib import Path

from pcbtwin.checks.freeze_verify import verify_placement_freeze
from pcbtwin.checks.placement_audit import audit_placement


def _rect_outline(cx: float, cy: float, w: float, h: float) -> list[list[float]]:
    hw, hh = w * 0.5, h * 0.5
    return [[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]


def _circle_outline(r: float, n: int = 24) -> list[list[float]]:
    return [[round(r * math.cos(2.0 * math.pi * i / n), 4), round(r * math.sin(2.0 * math.pi * i / n), 4)] for i in range(n)]


def _make_comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "GENERIC",
    comment: str = "",
    mpn: str = "",
    side: str = "TOP",
    rot: float = 0.0,
    params: dict | None = None,
) -> dict:
    mir = side.upper() == "BOT"
    vrot = (-rot if mir else rot) % 360.0
    rad = math.radians(rot)
    cos_a, sin_a = math.cos(rad), math.sin(rad)

    def _xform(lx: float, ly: float) -> tuple[float, float]:
        sx = -lx if mir else lx
        return (cx + sx * cos_a - ly * sin_a, cy + sx * sin_a + ly * cos_a)

    out_pads = []
    for i, p in enumerate(pads):
        lx = float(p.get("lx", 0.0))
        ly = float(p.get("ly", 0.0))
        ax, ay = _xform(lx, ly)
        th = bool(p.get("th", False))
        layers = p.get("layers") or (["TOP", "BOT"] if th else [side.upper()])
        rec = {
            "pin": str(p.get("pin", i + 1)),
            "net": str(p.get("net", "")),
            "layers": list(layers),
            "th": th,
            "plated": bool(p.get("plated", True)),
            "hole": float(p.get("hole", 0.0)),
            "ax": ax,
            "ay": ay,
            "arot": vrot,
            "shape": str(p.get("shape", "rect")),
            "w": float(p.get("w", 0.5)),
            "h": float(p.get("h", 0.5)),
            "lx": lx,
            "ly": ly,
            "lrot": 0.0,
        }
        if "mask_exp" in p:
            rec["mask_exp"] = float(p["mask_exp"])
        out_pads.append(rec)

    loc_corners = _rect_outline(0.0, 0.0, w, h)
    aout = [list(_xform(px, py)) for px, py in loc_corners]
    comp = {
        "pkg": pkg,
        "comment": comment,
        "mpn": mpn,
        "dnp": False,
        "side": side.upper(),
        "x": cx,
        "y": cy,
        "rot": rot,
        "mirror": mir,
        "vrot": vrot,
        "pads": out_pads,
        "outline": loc_corners,
        "aoutline": aout,
    }
    if params is not None:
        comp["params"] = params
    return comp


def _base_board(outline: list[list[float]] | None = None) -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "stackup": {"total_thickness_mm": 1.6},
        "outline": outline if outline is not None else _rect_outline(0.0, 0.0, 60.0, 50.0),
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [],
        "comps": {},
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def _collinear_sma_pads(sig_net: str = "SIG_RF") -> list[dict]:
    return [
        {"pin": "1", "net": "GND", "lx": -2.7, "ly": 0.0, "w": 1.3, "h": 3.5},
        {"pin": "2", "net": "GND", "lx": 2.7, "ly": 0.0, "w": 1.3, "h": 3.5},
        {"pin": "3", "net": sig_net, "lx": 0.0, "ly": 0.0, "w": 1.0, "h": 3.5},
        {"pin": "4", "net": "GND", "lx": -2.7, "ly": 0.0, "w": 1.3, "h": 3.5, "layers": ["BOT"]},
        {"pin": "5", "net": "GND", "lx": 2.7, "ly": 0.0, "w": 1.3, "h": 3.5, "layers": ["BOT"]},
    ]


def _side_entry_ra_pads(sig_net: str = "IO1") -> list[dict]:
    # Signal pins along -Y (rear), larger shell anchor ears along +Y (mating edge)
    return [
        {"pin": "1", "net": "GND", "lx": -1.5, "ly": -1.5, "w": 0.5, "h": 1.2},
        {"pin": "2", "net": sig_net, "lx": -0.5, "ly": -1.5, "w": 0.5, "h": 1.2},
        {"pin": "3", "net": "IO2", "lx": 0.5, "ly": -1.5, "w": 0.5, "h": 1.2},
        {"pin": "4", "net": "3V3", "lx": 1.5, "ly": -1.5, "w": 0.5, "h": 1.2},
        {"pin": "5", "net": "GND", "lx": -2.6, "ly": 1.5, "w": 0.8, "h": 2.0},
        {"pin": "6", "net": "GND", "lx": 2.6, "ly": 1.5, "w": 0.8, "h": 2.0},
    ]


def test_rf_outward_dot_threshold_and_sideways_geometry_fallback():
    b = _base_board()
    tf_pos_y = "250,448,0,180,0,0,0,192,-110"
    sma_pads = _collinear_sma_pads()

    # 1. With 3D metadata: W edge outward is (-1, 0).
    # rot=90 -> local +Y maps to (-1, 0), dot=1.0 (OK)
    b["comps"]["RF_OK"] = _make_comp(-27.5, 16.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=90.0, params={"3D Model Transform": tf_pos_y})
    # rot=0 -> local +Y maps to (0, +1), sideways dot=0.0 < 0.7 (HIGH)
    b["comps"]["RF_SIDE_3D"] = _make_comp(-27.5, 2.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=0.0, params={"3D Model Transform": tf_pos_y})
    # rot=40 -> local +Y maps to (-sin40, cos40), dot=0.643 < 0.7 (HIGH)
    b["comps"]["RF_TILT_BAD"] = _make_comp(-27.5, -12.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=40.0, params={"3D Model Transform": tf_pos_y})
    # On E edge outward (+1, 0), rot=-60 -> local +Y maps to (+sin60, cos60), dot=0.866 >= 0.7 (OK)
    b["comps"]["RF_TILT_OK"] = _make_comp(27.5, 12.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=-60.0, params={"3D Model Transform": tf_pos_y})

    # 2. Without 3D metadata (blind package):
    # Sideways collinear pad-row (rot=0 on E edge) -> caught as HIGH RF_CONNECTOR_INWARD via pad_row_axis_unsigned
    b["comps"]["RF_BLIND_SIDE"] = _make_comp(27.5, -2.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=0.0)
    # Parallel collinear pad-row (rot=90 on E edge) -> INFO CONNECTOR_ORIENTATION_UNKNOWN (0 penalty)
    b["comps"]["RF_BLIND_PAR"] = _make_comp(27.5, -16.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=90.0)

    # 3. Vertical micro-coax & interior RF connectors must NOT emit CONNECTOR_ORIENTATION_UNKNOWN
    b["comps"]["RF_IPEX"] = _make_comp(
        0.0, 23.0, 2.6, 2.6,
        [{"pin": "1", "net": "GND", "lx": -1.0, "ly": 0.0}, {"pin": "2", "net": "RF_SIG", "lx": 0.0, "ly": 1.0}],
        pkg="ANT-SMD_IPEX-UFL",
    )
    b["comps"]["RF_INT"] = _make_comp(0.0, 0.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=0.0)

    rep = audit_placement(b)
    rf = rep["engineering"]["rf_connectors"]
    inward_refs = {v["ref"] for v in rf["inward_violations"]}
    assert inward_refs == {"RF_SIDE_3D", "RF_TILT_BAD", "RF_BLIND_SIDE"}
    blind_side = next(v for v in rf["inward_violations"] if v["ref"] == "RF_BLIND_SIDE")
    assert blind_side["orientation_source"] == "pad_row_axis_unsigned"
    assert blind_side["sideways_detected"] is True
    assert abs(blind_side["outward_dot"]) < 0.01

    unk_refs = {u["ref"] for u in rf["unknown_orientations"]}
    assert unk_refs == {"RF_BLIND_PAR"}
    assert any(
        f["severity"] == "info" and f["category"] == "CONNECTOR_ORIENTATION_UNKNOWN" and f["ref"] == "RF_BLIND_PAR"
        for f in rep["findings"]
    )
    # Verify CONNECTOR_ORIENTATION_UNKNOWN carries 0 score penalty vs same connector with valid outward 3D launch vector
    b_with_3d = copy.deepcopy(b)
    b_with_3d["comps"]["RF_BLIND_PAR"] = _make_comp(27.5, -16.0, 6.8, 3.6, sma_pads, pkg="SMA-TH_EDGE", rot=-90.0, params={"3D Model Transform": tf_pos_y})
    rep_with_3d = audit_placement(b_with_3d)
    assert not any(f["category"] == "CONNECTOR_ORIENTATION_UNKNOWN" for f in rep_with_3d["findings"])
    assert rep["score_100"] == rep_with_3d["score_100"]
    assert not any(
        f["category"] == "CONNECTOR_ORIENTATION_UNKNOWN" and f["ref"] in ("RF_IPEX", "RF_INT", "RF_OK", "RF_TILT_OK")
        for f in rep["findings"]
    )


def test_side_entry_connector_orientation_circular_board():
    b = _base_board(outline=_circle_outline(16.0, n=24))
    ra_pads = _side_entry_ra_pads()
    # At W edge (-12.5, 0), outward radial normal is (-1, 0). rot=90 maps local +Y -> (-1, 0) (OK)
    b["comps"]["CN_OK"] = _make_comp(-12.5, 0.0, 6.0, 4.0, ra_pads, pkg="CONN-SMD_4P-P1.00_WR-S", rot=90.0)
    # At E edge (+12.5, 0), outward radial normal is (+1, 0). rot=90 maps local +Y -> (-1, 0) (inward, dot=-1.0 HIGH)
    b["comps"]["CN_REV"] = _make_comp(12.5, 0.0, 6.0, 4.0, ra_pads, pkg="CONN-SMD_4P-P1.00_WR-S", rot=90.0)
    # At N edge (0, +12.5), outward radial normal is (0, +1). rot=90 maps local +Y -> (-1, 0) (sideways, dot=0.0 HIGH)
    b["comps"]["CN_SIDE"] = _make_comp(0.0, 12.5, 6.0, 4.0, ra_pads, pkg="CONN-SMD_4P-P1.00_WR-S", rot=90.0)

    rep = audit_placement(b)
    ec = rep["engineering"]["edge_connectors_orientation"]
    assert ec["checked_count"] == 3
    bad_refs = {v["ref"] for v in ec["misoriented"]}
    assert bad_refs == {"CN_REV", "CN_SIDE"}
    assert all(v["orientation_source"] == "pad_asymmetry" for v in ec["misoriented"])
    assert any(
        f["severity"] == "high" and f["category"] == "CONNECTOR_MISORIENTED" and f["ref"] == "CN_REV"
        for f in rep["findings"]
    )


def test_pre_freeze_pad_edge_and_mounting_mask_overlap():
    # Circular board R=15.0 (24-gon apothem ~= 14.872 mm)
    b = _base_board(outline=_circle_outline(15.0, n=24))
    # Free mounting-hole PTH pad at (8.0, 8.0), drill=2.5, dia=4.6 (outer r=2.3)
    b["comps"]["_FREE_PADS"] = {
        "x": 0.0,
        "y": 0.0,
        "rot": 0.0,
        "side": "TOP",
        "mirror": False,
        "pkg": "FREE_PADS",
        "aoutline": [],
        "pads": [
            {
                "pin": "1",
                "net": "GND",
                "w": 4.6,
                "h": 4.6,
                "shape": "circle",
                "hole": 2.5,
                "th": True,
                "layers": ["TOP", "L2", "L3", "BOT"],
                "ax": 8.0,
                "ay": 8.0,
                "arot": 0.0,
            }
        ],
    }
    # Pad overlapping mounting-hole solder mask ring (cu_gap = 0.05 mm -> mask_gap = -0.05 < 0.10 HIGH)
    b["comps"]["LED_BAD"] = _make_comp(
        10.75, 8.0, 1.6, 0.8,
        [{"pin": "1", "net": "LED_DRV", "lx": 0.0, "w": 0.8, "h": 0.8}],
        pkg="LED_0603",
        side="BOT",
    )
    # Same-net GND pad right next to mounting hole must NOT trigger mask overlap
    b["comps"]["R_GND"] = _make_comp(
        8.0, 10.75, 1.0, 0.6,
        [{"pin": "1", "net": "GND", "lx": 0.0, "w": 0.6, "h": 0.6}],
        pkg="R0402",
        side="BOT",
    )
    # Pad in MEDIUM band (cu_gap = 0.25 -> mask_gap = 0.15 in [0.10, 0.20))
    b["comps"]["R_MED"] = _make_comp(
        5.15, 8.0, 1.0, 0.6,
        [{"pin": "1", "net": "SIG_A", "lx": 0.0, "w": 0.6, "h": 0.6}],
        pkg="R0402",
        side="TOP",
    )
    # Connector anchor pad too close to circular edge (R=15.0 at y=0 -> pad left=-14.85, dist=0.15 < 0.20 HIGH)
    b["comps"]["CN_TIGHT"] = _make_comp(
        -14.05, 0.0, 1.6, 2.0,
        [{"pin": "1", "net": "GND", "lx": -0.4, "w": 0.8, "h": 1.2}],
        pkg="CONN-SMD_4P-P1.00_WR-S",
    )
    # Edge-straddling castellated pad & single-pad edge finger (top=14.975, dist=0.025 <= 0.05) must be exempted
    b["comps"]["CARD1"] = _make_comp(
        0.0, -14.85, 2.0, 1.0,
        [{"pin": "1", "net": "SIG_E", "lx": 0.0, "w": 1.2, "h": 0.8}],
        pkg="CARD_EDGE_TAB",
    )
    b["comps"]["P_TAB"] = _make_comp(
        0.0, 14.475, 2.0, 1.0,
        [{"pin": "1", "net": "SIG_F", "lx": 0.0, "w": 1.2, "h": 1.0}],
        pkg="Pad_rectangle_SMD_1.2x1.0mm",
    )

    rep = audit_placement(b)
    pf = rep["engineering"]["pre_freeze_fab"]
    assert pf["passed"] is False
    assert pf["mounting_mask_high_count"] == 1
    assert pf["mounting_mask_medium_count"] == 1
    assert {v["ref"] for v in pf["mounting_mask_violations"] if v["severity"] == "high"} == {"LED_BAD"}
    assert {v["ref"] for v in pf["mounting_mask_violations"] if v["severity"] == "medium"} == {"R_MED"}
    assert pf["pad_edge_high_count"] == 1
    assert {v["ref"] for v in pf["pad_edge_violations"] if v["severity"] == "high"} == {"CN_TIGHT"}

    # Clean board passes pre_freeze_fab (move LED_BAD well inside circle & away from _FREE_PADS)
    b_ok = copy.deepcopy(b)
    b_ok["comps"]["LED_BAD"] = _make_comp(
        8.0, 4.6, 1.6, 0.8,
        [{"pin": "1", "net": "LED_DRV", "lx": 0.0, "w": 0.8, "h": 0.8}],
        pkg="LED_0603",
        side="BOT",
    )
    b_ok["comps"]["CN_TIGHT"] = _make_comp(
        -13.2, 0.0, 1.6, 2.0,
        [{"pin": "1", "net": "GND", "lx": -0.4, "w": 0.8, "h": 1.2}],
        pkg="CONN-SMD_4P-P1.00_WR-S",
    )
    rep_ok = audit_placement(b_ok)
    assert rep_ok["engineering"]["pre_freeze_fab"]["passed"] is True, rep_ok["engineering"]["pre_freeze_fab"]


def test_escape_congestion_boxed_in_fine_pitch_ic():
    def _qfp16_pads():
        pads = []
        idx = 1
        for k in range(4):
            off = -0.75 + k * 0.5
            pads.append({"pin": str(idx), "net": f"N{idx}", "lx": off, "ly": -2.5, "w": 0.25, "h": 0.9})
            idx += 1
            pads.append({"pin": str(idx), "net": f"N{idx}", "lx": off, "ly": 2.5, "w": 0.25, "h": 0.9})
            idx += 1
            pads.append({"pin": str(idx), "net": f"N{idx}", "lx": -2.5, "ly": off, "w": 0.9, "h": 0.25})
            idx += 1
            pads.append({"pin": str(idx), "net": f"N{idx}", "lx": 2.5, "ly": off, "w": 0.9, "h": 0.25})
            idx += 1
        return pads

    b = _base_board()
    b["comps"]["U_QFP"] = _make_comp(0.0, 0.0, 6.0, 6.0, _qfp16_pads(), pkg="LQFP-16_P0.50")
    # Crowd 3 sides (N, E, W) within 0.40 mm (< 0.60 mm threshold)
    b["comps"]["R_N"] = _make_comp(0.0, 3.8, 3.0, 0.8, [{"pin": "1", "net": "N2"}], pkg="R0603")
    b["comps"]["R_E"] = _make_comp(3.8, 0.0, 0.8, 3.0, [{"pin": "1", "net": "N4"}], pkg="R0603")
    b["comps"]["R_W"] = _make_comp(-3.8, 0.0, 0.8, 3.0, [{"pin": "1", "net": "N3"}], pkg="R0603")

    rep_bad = audit_placement(b)
    esc_bad = rep_bad["engineering"]["escape_congestion"]
    assert esc_bad["ics_checked"] == 1
    assert esc_bad["congested_count"] == 1
    assert esc_bad["violations"][0]["crowded_sides"] == 3
    assert any(f["category"] == "IC_ESCAPE_CONGESTED" and f["ref"] == "U_QFP" for f in rep_bad["findings"])

    # Push neighbors back >= 1.2 mm -> clean escape
    b_ok = copy.deepcopy(b)
    b_ok["comps"]["R_N"] = _make_comp(0.0, 5.2, 3.0, 0.8, [{"pin": "1", "net": "N2"}], pkg="R0603")
    b_ok["comps"]["R_E"] = _make_comp(5.2, 0.0, 0.8, 3.0, [{"pin": "1", "net": "N4"}], pkg="R0603")
    b_ok["comps"]["R_W"] = _make_comp(-5.2, 0.0, 0.8, 3.0, [{"pin": "1", "net": "N3"}], pkg="R0603")
    rep_ok = audit_placement(b_ok)
    assert rep_ok["engineering"]["escape_congestion"]["congested_count"] == 0


def test_verify_freeze_pass_and_tamper_detection(tmp_path: Path):
    placed = _base_board()
    placed["npth_holes"] = [{"x": -5.0, "y": -5.0, "dia": 0.65}]
    placed["comps"]["U1"] = _make_comp(0.0, 0.0, 6.0, 6.0, [{"pin": "1", "net": "SIG", "lx": -1.0}], pkg="QFN-16")
    placed["comps"]["_FREE_PADS"] = {
        "x": 0.0, "y": 0.0, "rot": 0.0, "side": "TOP", "mirror": False, "aoutline": [],
        "pads": [{"pin": "1", "net": "GND", "w": 4.6, "h": 4.6, "shape": "circle", "hole": 2.5, "th": True, "layers": ["TOP", "BOT"], "ax": 10.0, "ay": 10.0, "arot": 0.0}],
    }
    routed = copy.deepcopy(placed)
    routed["tracks"].append(["TOP", "SIG", 0.15, [[-1.0, 0.0], [5.0, 0.0]]])
    routed["vias"].append(["SIG", 5.0, 0.0, 0.55, 0.30, "TOP", "BOT"])

    res_ok = verify_placement_freeze(placed, routed, locked_refs=["U1", "_FREE_PADS"])
    assert res_ok["ok"] is True
    assert res_ok["max_pose_drift_mm"] == 0.0
    assert res_ok["locked_refs_ok"] is True

    # Tamper multiple frozen fields
    bad = copy.deepcopy(routed)
    bad["comps"]["U1"]["x"] = 0.001
    bad["comps"]["U1"]["aoutline"][0][0] += 0.05
    bad["comps"]["U1"]["pads"][0]["net"] = "ALT_SIG"
    bad["outline"][0][0] -= 0.1
    bad["stackup"]["total_thickness_mm"] = 1.2
    bad["npth_holes"][0]["dia"] = 0.80
    res_bad = verify_placement_freeze(placed, bad, locked_refs=["U1", "_FREE_PADS", "MISSING_REF"])
    assert res_bad["ok"] is False
    kinds = {v["kind"] for v in res_bad["violations"]}
    assert {"POSE_DRIFT", "AOUTLINE_DRIFT", "PAD_DRIFT", "OUTLINE_DRIFT", "STACKUP_DRIFT", "NPTH_HOLES_DRIFT", "LOCKED_REF_MISSING"} <= kinds
    assert res_bad["locked_refs_ok"] is False
    assert "U1" in res_bad["locked_refs_drifted"]

    # CLI check (pass -> exit 0, fail -> exit 2)
    p_file = tmp_path / "placed.json"
    r_file = tmp_path / "routed.json"
    b_file = tmp_path / "bad.json"
    p_file.write_text(json.dumps(placed), encoding="utf-8")
    r_file.write_text(json.dumps(routed), encoding="utf-8")
    b_file.write_text(json.dumps(bad), encoding="utf-8")
    kit_root = Path(__file__).resolve().parent.parent
    proc_ok = subprocess.run(
        [sys.executable, "-B", "-m", "pcbtwin", "verify-freeze", str(p_file), str(r_file), "--locked-refs", "U1,_FREE_PADS"],
        cwd=str(kit_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert json.loads(proc_ok.stdout)["ok"] is True

    proc_bad = subprocess.run(
        [sys.executable, "-B", "-m", "pcbtwin", "verify-freeze", str(p_file), str(b_file), "--locked-refs", "U1,_FREE_PADS"],
        cwd=str(kit_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc_bad.returncode == 2
    assert json.loads(proc_bad.stdout)["ok"] is False
