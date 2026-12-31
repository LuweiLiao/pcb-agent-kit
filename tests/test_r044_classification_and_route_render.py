"""Generic unit tests for SMD diode connector guards, sensor/magnetometer/R* IC classification,
package-first non-IC U* handling, power modules, and headless `pcbtwin route-render`."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from pcbtwin.checks.placement_audit import (
    _is_rf_coax_connector,
    audit_placement,
    classify_component_zone,
)
from pcbtwin.checks.route_render import render_route_layers
from pcbtwin.cli import main


def _rect_outline(cx: float, cy: float, w: float, h: float) -> list[list[float]]:
    hw, hh = w * 0.5, h * 0.5
    return [[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]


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
        is_th = bool(p.get("th", False))
        out_pads.append(
            {
                "pin": str(p.get("pin", i + 1)),
                "net": str(p.get("net", "")),
                "layers": ["TOP", "L2", "L3", "BOT"] if is_th else list(p.get("layers") or [side.upper()]),
                "th": is_th,
                "plated": bool(p.get("plated", True)),
                "hole": float(p.get("hole", 0.0)),
                "ax": ax,
                "ay": ay,
                "arot": vrot,
                "shape": str(p.get("shape", "rect")),
                "w": float(p.get("w", 0.6)),
                "h": float(p.get("h", 0.6)),
                "lx": lx,
                "ly": ly,
                "lrot": 0.0,
            }
        )
    loc = _rect_outline(0.0, 0.0, w, h)
    return {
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
        "outline": loc,
        "aoutline": [list(_xform(px, py)) for px, py in loc],
    }


def _four_layer_board() -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": _rect_outline(0.0, 0.0, 40.0, 30.0),
        "cutouts": [_rect_outline(12.0, -9.0, 3.0, 2.0)],
        "keepouts": [],
        "npth_holes": [
            {"ref": "H1", "x": -16.0, "y": 11.0, "dia": 2.2, "r": 1.1},
        ],
        "comps": {
            "U_MCU": _make_comp(
                -6.0, 2.0, 5.0, 5.0,
                [
                    {"pin": "1", "net": "SIG_TOP", "lx": -2.0, "ly": 1.0},
                    {"pin": "2", "net": "SIG_MID", "lx": -2.0, "ly": -1.0},
                    {"pin": "3", "net": "GND", "lx": 2.0, "ly": 0.0},
                ],
                pkg="QFN-16",
            ),
            "J_TH": _make_comp(
                14.0, 4.0, 3.0, 6.0,
                [
                    {"pin": "1", "net": "SIG_TOP", "lx": 0.0, "ly": -1.5, "th": True, "hole": 0.9, "shape": "circle", "w": 1.6, "h": 1.6},
                    {"pin": "2", "net": "SIG_BOT", "lx": 0.0, "ly": 1.5, "th": True, "hole": 0.9, "shape": "circle", "w": 1.6, "h": 1.6},
                ],
                pkg="HDR-TH_2P",
            ),
            "C_BOT": _make_comp(
                -6.0, -8.0, 1.6, 0.8,
                [
                    {"pin": "1", "net": "SIG_BOT", "lx": -0.6, "ly": 0.0},
                    {"pin": "2", "net": "GND", "lx": 0.6, "ly": 0.0},
                ],
                pkg="C0603",
                side="BOT",
            ),
        },
        "nets": {},
        "tracks": [
            ["TOP", "SIG_TOP", -8.0, 3.0, -2.0, 3.0, 0.25],
            ["TOP", "SIG_TOP", -2.0, 3.0, 14.0, 2.5, 0.25],
            ["L2", "SIG_MID", -8.0, 1.0, 4.0, 1.0, 0.20],
            ["L3", "PWR_3V3", -10.0, -4.0, 8.0, -4.0, 0.45],
            ["BOT", "SIG_BOT", -5.4, -8.0, 6.0, -8.0, 0.22],
            ["BOT", "SIG_BOT", 6.0, -8.0, 14.0, 5.5, 0.22],
        ],
        "arcs": [
            ["TOP", "SIG_TOP", -2.0, 2.5, 0.5, 0.0, 90.0, 0.25],
        ],
        "vias": [
            [4.0, 1.0, 0.55, 0.28, "SIG_MID", "TOP", "BOT"],
            [8.0, -4.0, 0.60, 0.30, "PWR_3V3", "L2", "L3"],
            [6.0, -8.0, 0.55, 0.28, "SIG_BOT", "TOP", "BOT"],
        ],
        "regions": [
            [
                "TOP",
                "GND",
                [[-18.0, -13.0], [18.0, -13.0], [18.0, 13.0], [-18.0, 13.0]],
                [[[-10.0, -10.0], [-2.0, -10.0], [-2.0, -5.0], [-10.0, -5.0]]],
            ],
            [
                "L3",
                "PWR_3V3",
                [[-12.0, -6.0], [10.0, -6.0], [10.0, 0.0], [-12.0, 0.0]],
            ],
            [
                "BOT",
                "GND",
                [[-17.0, -12.0], [17.0, -12.0], [17.0, 12.0], [-17.0, 12.0]],
            ],
        ],
    }


def test_sma_smb_diode_guard_and_real_connector_preservation():
    d_sma = _make_comp(0, 0, 4.3, 2.6, [{"pin": "1", "net": "VIN"}, {"pin": "2", "net": "VBUS"}], pkg="SMA_L4.3-W2.6-LS5.0-FD", mpn="SS36")
    d_smaf = _make_comp(0, 0, 3.5, 2.6, [{"pin": "1", "net": "A"}, {"pin": "2", "net": "K"}], pkg="SMAF_L3.5-W2.6-LS4.7-RD", mpn="SSL34F")
    d_smb = _make_comp(0, 0, 4.5, 3.6, [{"pin": "1", "net": "VIN"}, {"pin": "2", "net": "GND"}], pkg="SMB(DO-214AA)", mpn="SMBJ36CA")
    d_sod = _make_comp(0, 0, 2.7, 1.6, [{"pin": "1", "net": "SIG"}, {"pin": "2", "net": "GND"}], pkg="SOD-123", mpn="1N4148W")
    c_small = _make_comp(0, 0, 3.2, 1.6, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "GND"}], pkg="C1206_SMALL", mpn="CL31A106")

    assert classify_component_zone("D1", d_sma) != "CONNECTOR"
    assert classify_component_zone("D2", d_smaf) != "CONNECTOR"
    assert classify_component_zone("D3", d_smb) != "CONNECTOR"
    assert classify_component_zone("D4", d_sod) != "CONNECTOR"
    assert classify_component_zone("C1", c_small) == "DECAP"
    assert _is_rf_coax_connector("D1", d_sma) is False
    assert _is_rf_coax_connector("D3", d_smb) is False

    # Real RF SMA coaxial connectors and RJ45 connectors named D* stay CONNECTOR
    rf_sma_ke = _make_comp(
        0, 0, 6.0, 6.0,
        [{"pin": str(i + 1), "net": "GND" if i else "RF_IN"} for i in range(5)],
        pkg="SMA-TH_SMA-KE-P901",
    )
    rf_sma_jw = _make_comp(
        0, 0, 6.0, 6.0,
        [{"pin": str(i + 1), "net": "GND" if i else "OUT"} for i in range(5)],
        pkg="SMA-TH_EDGE-JW",
    )
    rj45_d = _make_comp(
        0, 0, 16.0, 16.0,
        [{"pin": str(i + 1), "net": f"ETH{i}"} for i in range(12)],
        pkg="RJ45-TH_HR915310A",
    )
    assert classify_component_zone("RF1", rf_sma_ke) == "CONNECTOR"
    assert classify_component_zone("U99", rf_sma_jw) == "CONNECTOR"
    assert classify_component_zone("D1", rj45_d) == "CONNECTOR"


def test_magnetometers_and_r_named_sensor_ic_override_without_res_array_fp():
    mag_ist = _make_comp(0, 0, 3.0, 3.0, [{"pin": str(i + 1), "net": f"N{i}"} for i in range(16)], pkg="LGA-16_L3.0-W3.0-P0.5-BL", mpn="IST8310")
    mag_qmc = _make_comp(0, 0, 3.0, 3.0, [{"pin": str(i + 1), "net": f"N{i}"} for i in range(16)], pkg="LGA-16_L3.0-W3.0-P0.50-BL_SQ", mpn="QMC5883L")
    mag_mmc = _make_comp(0, 0, 3.0, 3.0, [{"pin": str(i + 1), "net": f"N{i}"} for i in range(16)], pkg="LGA-16", mpn="MMC5983MA")
    mag_bmm = _make_comp(0, 0, 2.0, 2.0, [{"pin": str(i + 1), "net": f"N{i}"} for i in range(12)], pkg="WLCSP-12", mpn="BMM150")
    assert classify_component_zone("U10", mag_ist) == "ANALOG_SENS"
    assert classify_component_zone("U11", mag_qmc) == "ANALOG_SENS"
    assert classify_component_zone("U12", mag_mmc) == "ANALOG_SENS"
    assert classify_component_zone("U13", mag_bmm) == "ANALOG_SENS"

    # R*-named LGA-14 IMU -> ANALOG_SENS
    r_imu = _make_comp(
        0, 0, 3.0, 2.5,
        [{"pin": str(i + 1), "net": "3V3" if i == 0 else ("GND" if i == 1 else f"SPI{i}")} for i in range(14)],
        pkg="LGA-14_L3.0-W2.5-P0.50-TL",
        mpn="ICM-42688-P",
    )
    assert classify_component_zone("R42", r_imu) == "ANALOG_SENS"

    # Negative controls: resistor array and standard 2-pad resistor stay PASSIVE
    rn_arr = _make_comp(
        0, 0, 3.2, 1.6,
        [{"pin": str(i + 1), "net": f"D{i}"} for i in range(8)],
        pkg="RES-ARRAY-SMD_8P-L3.2-W1.6",
        mpn="4D03WGJ0103T5E",
    )
    r_std = _make_comp(0, 0, 1.6, 0.8, [{"pin": "1", "net": "A"}, {"pin": "2", "net": "B"}], pkg="R0603", comment="10k")
    r_imu_named_rn = _make_comp(
        0, 0, 3.2, 1.6,
        [{"pin": str(i + 1), "net": f"D{i}"} for i in range(8)],
        pkg="DFN-8",
        comment="RES-ARRAY HALL",
    )
    assert classify_component_zone("RN1", rn_arr) == "PASSIVE"
    assert classify_component_zone("R1", r_std) == "PASSIVE"
    assert classify_component_zone("R5", r_imu_named_rn) == "PASSIVE"


def test_package_first_non_ic_u_and_power_module_classification():
    u_fuse = _make_comp(0, 0, 1.6, 0.8, [{"pin": "1", "net": "VBUS"}, {"pin": "2", "net": "VIN"}], pkg="F0603", mpn="BSMD0603L-200")
    u_fuse_pptc = _make_comp(0, 0, 3.2, 1.6, [{"pin": "1", "net": "+5V"}, {"pin": "2", "net": "VIN"}], pkg="F1206", comment="PPTC")
    u_shunt_2p = _make_comp(0, 0, 6.3, 3.2, [{"pin": "1", "net": "VIN1"}, {"pin": "2", "net": "ISNS1"}], pkg="R2512", comment="10mR")
    u_shunt_4p = _make_comp(0, 0, 3.8, 3.0, [{"pin": "1", "net": "IA+"}, {"pin": "2", "net": "IA-"}, {"pin": "3", "net": "PH_A"}, {"pin": "4", "net": "M_A"}], pkg="RES-SMD_4P-L3.0-W3.8", mpn="SHUNT_2mR")
    u_shunt_small = _make_comp(0, 0, 3.2, 1.6, [{"pin": "1", "net": "IA+"}, {"pin": "2", "net": "PGND"}], pkg="R1206_SMALL", comment="5mR")
    u_mmcx = _make_comp(0, 0, 4.5, 4.5, [{"pin": str(i + 1), "net": "GND" if i else "RF_ANT"} for i in range(5)], pkg="MMCX-TH_GENERIC")
    u_ufl = _make_comp(0, 0, 2.6, 2.6, [{"pin": "1", "net": "RF_ANT"}, {"pin": "2", "net": "GND"}], pkg="COAX_U.FL-R-SMT")
    u_bat = _make_comp(0, 0, 6.8, 6.8, [{"pin": "1", "net": "V_BCKP"}, {"pin": "2", "net": "GND"}], pkg="BAT-SMD_CELL", mpn="MS621T-GENERIC")
    u_ind = _make_comp(0, 0, 1.8, 1.2, [{"pin": "1", "net": "SIG_X"}, {"pin": "2", "net": "+3V3"}], pkg="IND-SMD_L1.8-W1.2", comment="68nH")
    u_mod = _make_comp(
        0, 0, 3.0, 2.8,
        [{"pin": str(i + 1), "net": "+3V3" if i == 0 else ("VCC" if i == 1 else ("GND" if i == 2 else f"M{i}"))} for i in range(9)],
        pkg="USIP-8_L3.0-W2.8-P0.65",
        mpn="TPS82130SILR",
    )

    assert classify_component_zone("U50", u_fuse) == "PASSIVE"
    assert classify_component_zone("U51", u_fuse_pptc) == "PASSIVE"
    assert classify_component_zone("U52", u_shunt_2p) == "PASSIVE"
    assert classify_component_zone("U53", u_shunt_4p) == "PASSIVE"
    assert classify_component_zone("U54", u_shunt_small) == "PASSIVE"
    assert classify_component_zone("U55", u_mmcx) == "CONNECTOR"
    assert classify_component_zone("U56", u_ufl) == "CONNECTOR"
    assert classify_component_zone("U57", u_bat) == "PASSIVE"
    assert classify_component_zone("U58", u_ind) == "PASSIVE"
    assert classify_component_zone("U58", u_ind, switching_nets={"SIG_X"}) == "POWER_SW"
    assert classify_component_zone("U59", u_mod) == "POWER_SW"

    # Integration check: full audit_placement assigns zones identically
    b = _four_layer_board()
    b["comps"]["U50"] = u_fuse
    b["comps"]["U59"] = u_mod
    rep = audit_placement(b)
    assert rep["zones"]["U50"] == "PASSIVE"
    assert rep["zones"]["U59"] == "POWER_SW"


def test_route_render_cli_layers_distinct_zoom_and_compare(tmp_path: Path, capsys):
    board = _four_layer_board()
    other = _four_layer_board()
    other["tracks"] = [["TOP", "SIG_TOP", -8.0, 3.0, 14.0, 2.5, 0.25]]
    other["regions"] = []

    bp = tmp_path / "board_a.json"
    op = tmp_path / "board_b.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    op.write_text(json.dumps(other), encoding="utf-8")

    out_dir = tmp_path / "layers"
    rc = main(["route-render", str(bp), "--out-dir", str(out_dir), "--layers", "TOP,L2,L3,BOT,composite", "--dpi", "110"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["ok"] is True
    assert len(res["outputs"]) == 5

    hashes = {}
    counts_by_layer = {}
    for item in res["outputs"]:
        p = Path(item["path"])
        assert p.exists() and p.stat().st_size > 1000
        h = hashlib.sha256(p.read_bytes()).hexdigest()
        assert h == item["sha256"]
        hashes[item["layer"]] = h
        counts_by_layer[item["layer"]] = item["counts"]

    # Every layer image and composite must be distinct
    assert len(set(hashes.values())) == 5

    # Per-layer filtering accuracy (blind/buried via [L2..L3] excluded from TOP & BOT; SMD pads filtered by layer)
    assert counts_by_layer["TOP"]["tracks"] == 2
    assert counts_by_layer["TOP"]["arcs"] == 1
    assert counts_by_layer["TOP"]["regions"] == 1
    assert counts_by_layer["TOP"]["vias"] == 2
    assert counts_by_layer["L2"]["tracks"] == 1
    assert counts_by_layer["L2"]["arcs"] == 0
    assert counts_by_layer["L2"]["vias"] == 3
    assert counts_by_layer["L3"]["tracks"] == 1
    assert counts_by_layer["L3"]["regions"] == 1
    assert counts_by_layer["L3"]["vias"] == 3
    assert counts_by_layer["BOT"]["tracks"] == 2
    assert counts_by_layer["BOT"]["regions"] == 1
    assert counts_by_layer["BOT"]["vias"] == 2
    assert counts_by_layer["composite"]["tracks"] == 6
    assert counts_by_layer["composite"]["vias"] == 3
    assert counts_by_layer["composite"]["regions"] == 3

    # Single-layer --out + --zoom (including negative coordinates via '=')
    zoom_png = tmp_path / "zoom_top.png"
    assert main(["route-render", str(bp), "--layer", "TOP", "--zoom=-10,-2,16,8", "--out", str(zoom_png), "--dpi", "110"]) == 0
    zoom_res = json.loads(capsys.readouterr().out)
    assert zoom_res["zoom"] == [-10.0, -2.0, 16.0, 8.0]
    assert zoom_png.exists() and hashlib.sha256(zoom_png.read_bytes()).hexdigest() != hashes["TOP"]

    # Side-by-side --compare --titles
    cmp_png = tmp_path / "cmp.png"
    assert main([
        "route-render", str(bp), "--compare", str(op), "--titles", "Left Board,Right Board",
        "--layer", "composite", "--out", str(cmp_png), "--dpi", "100",
    ]) == 0
    cmp_res = json.loads(capsys.readouterr().out)
    assert cmp_res["compare"] is True
    assert cmp_res["outputs"][0]["compare_counts"]["tracks"] == 1
    assert cmp_res["outputs"][0]["compare_counts"]["regions"] == 0
    assert cmp_png.exists() and cmp_res["outputs"][0]["width_px"] > res["outputs"][4]["width_px"]

    # Direct Python API sanity check
    api_png = tmp_path / "api_l2.png"
    api_res = render_route_layers(board, layer="L2", out_file=api_png, dpi=100)
    assert api_res["ok"] is True and api_png.exists()
