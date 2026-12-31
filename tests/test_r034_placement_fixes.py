"""Generic cross-board tests for mixed-signal, HMI, crystal, RF, and domain-boundary placement audits."""
from __future__ import annotations

import copy
import math

from pcbtwin.checks.placement_audit import audit_placement, classify_component_zone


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
    params: dict | None = None,
    height_mm: float | None = None,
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
        out_pads.append(
            {
                "pin": str(p.get("pin", i + 1)),
                "net": str(p.get("net", "")),
                "layers": ["TOP", "BOT"] if p.get("th") else [side.upper()],
                "th": bool(p.get("th", False)),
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
        )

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
    if height_mm is not None:
        comp["height_mm"] = height_mm
    return comp


def _base_board(w: float = 80.0, h: float = 50.0) -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "BOT"],
        "outline": _rect_outline(0.0, 0.0, w, h),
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


def test_filter_inductor_not_classified_as_power_sw():
    b = _base_board()
    b["comps"]["L1"] = _make_comp(
        0.0, 0.0, 2.0, 1.2,
        [{"pin": "1", "net": "3V3", "lx": -0.7}, {"pin": "2", "net": "A3V3", "lx": 0.7}],
        pkg="L0805",
        comment="10uH",
    )
    b["comps"]["L2"] = _make_comp(
        10.0, 0.0, 4.0, 4.0,
        [{"pin": "1", "net": "LX1", "lx": -1.5}, {"pin": "2", "net": "3V3", "lx": 1.5}],
        pkg="IND_4X4",
        comment="4.7uH",
    )
    # Anonymous switching node connected directly to a buck IC
    b["comps"]["U_BK"] = _make_comp(
        20.0, 0.0, 3.0, 3.0,
        [
            {"pin": "1", "net": "VIN", "lx": -1.0, "ly": 1.0},
            {"pin": "2", "net": "$1N88", "lx": 1.0, "ly": 1.0},
            {"pin": "3", "net": "3V3", "lx": 1.0, "ly": -1.0},
            {"pin": "4", "net": "GND", "lx": -1.0, "ly": -1.0},
        ],
        pkg="SOT23-6",
        mpn="TPS54331",
    )
    b["comps"]["L3"] = _make_comp(
        26.0, 0.0, 4.0, 4.0,
        [{"pin": "1", "net": "$1N88", "lx": -1.5}, {"pin": "2", "net": "3V3", "lx": 1.5}],
        pkg="IND_4X4",
        comment="10uH",
    )
    # Analog op-amp right next to L1 (filter inductor) must NOT trigger RF_POWER_ISOLATION
    b["comps"]["U_OA"] = _make_comp(
        -3.0, 3.5, 4.0, 4.0,
        [{"pin": "1", "net": "A3V3"}, {"pin": "2", "net": "AGND"}, {"pin": "3", "net": "AIN1"}],
        pkg="SOIC-8",
        mpn="OPA2365",
    )
    rep = audit_placement(b)
    assert rep["zones"]["L1"] == "PASSIVE"
    assert rep["zones"]["L2"] == "POWER_SW"
    assert rep["zones"]["L3"] == "POWER_SW"
    assert rep["zones"]["U_OA"] == "ANALOG_SENS"
    assert not any(
        v["sens_ref"] == "U_OA" and v["power_ref"] == "L1"
        for v in rep["engineering"]["isolation_violations"]
    )
    assert rep["engineering"]["rf_analog_to_power_min_mm"] > 6.0


def test_sparse_board_min_neighbor_gap_not_null():
    b = _base_board()
    b["comps"]["R1"] = _make_comp(0.0, 0.0, 2.0, 1.0, [{"pin": "1", "net": "A"}], pkg="R0603")
    b["comps"]["R2"] = _make_comp(3.0, 0.0, 2.0, 1.0, [{"pin": "1", "net": "B"}], pkg="R0603")
    b["comps"]["R3"] = _make_comp(15.0, 10.0, 2.0, 1.0, [{"pin": "1", "net": "C"}], pkg="R0603")
    rep = audit_placement(b)
    gap = rep["routability"]["min_neighbor_gap_mm"]
    assert gap is not None
    assert abs(gap - 1.0) < 0.01


def test_ldo_recognition_local_bypass_and_ic_power_pin_decap():
    b = _base_board()
    for ref, mpn in (
        ("U10", "LP2992IM5-3.3"),
        ("U11", "VLP2992-3.3"),
        ("U12", "TPS7A2033"),
        ("U13", "AMS1117-3.3"),
        ("U14", "XC6206P332MR"),
        ("U15", "ME6211C33"),
        ("U16", "RT9013-33"),
        ("U17", "AP2112K-3.3"),
        ("U18", "SGM2019-3.3"),
        ("U19", "MCP1700-3302"),
    ):
        c = _make_comp(
            0.0, 0.0, 3.0, 2.0,
            [{"pin": "1", "net": "VIN"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "3V3"}],
            pkg="SOT-23-5",
            mpn=mpn,
        )
        assert classify_component_zone(ref, c) == "PASSIVE", f"{ref} ({mpn}) should not be POWER_SW"

    # Internal regulator V3 cap and private 2-pad NR cap placed far (> 3.0 mm)
    b["comps"]["U_BR"] = _make_comp(
        -20.0, 0.0, 4.0, 4.0,
        [
            {"pin": "1", "net": "V3", "lx": 1.5, "ly": 1.0},
            {"pin": "2", "net": "3V3", "lx": 1.5, "ly": -1.0},
            {"pin": "3", "net": "GND", "lx": -1.5, "ly": 0.0},
            {"pin": "4", "net": "USB_DP", "lx": -1.5, "ly": 1.0},
        ],
        pkg="QFN-16",
        mpn="BRIDGE_IC",
    )
    b["comps"]["C_V3"] = _make_comp(
        -13.0, 1.0, 1.6, 0.8,
        [{"pin": "1", "net": "V3", "lx": -0.5}, {"pin": "2", "net": "GND", "lx": 0.5}],
        pkg="C0603",
    )
    b["comps"]["U_VR"] = _make_comp(
        0.0, 10.0, 5.0, 4.0,
        [
            {"pin": "1", "net": "AVDD", "lx": -2.0, "ly": 1.0},
            {"pin": "2", "net": "AGND", "lx": -2.0, "ly": -1.0},
            {"pin": "3", "net": "$1N55", "lx": 2.0, "ly": 1.0},
            {"pin": "4", "net": "VREF_OUT", "lx": 2.0, "ly": -1.0},
        ],
        pkg="SOIC-8",
        mpn="REF5025",
    )
    b["comps"]["C_NR"] = _make_comp(
        7.5, 11.0, 1.6, 0.8,
        [{"pin": "1", "net": "$1N55", "lx": -0.5}, {"pin": "2", "net": "AGND", "lx": 0.5}],
        pkg="C0603",
    )
    # MCU with 3V3 decap far (> 10 mm) AND an un-decoupled 1V8 rail (zero caps on BOM -> no false penalty)
    b["comps"]["U_MCU"] = _make_comp(
        10.0, -5.0, 7.0, 7.0,
        [
            {"pin": "1", "net": "3V3", "lx": -3.0, "ly": 0.0},
            {"pin": "2", "net": "1V8", "lx": 3.0, "ly": 0.0},
            {"pin": "3", "net": "GND", "lx": 0.0, "ly": -3.0},
            {"pin": "4", "net": "GPIO0", "lx": 0.0, "ly": 3.0},
            {"pin": "5", "net": "GPIO1", "lx": 1.0, "ly": 3.0},
            {"pin": "6", "net": "GPIO2", "lx": 2.0, "ly": 3.0},
            {"pin": "7", "net": "GPIO3", "lx": -1.0, "ly": 3.0},
            {"pin": "8", "net": "GPIO4", "lx": -2.0, "ly": 3.0},
        ],
        pkg="QFN-48",
    )
    # Place the single 3V3 decap right next to U_BR (not U_MCU!)
    b["comps"]["C_3V3"] = _make_comp(
        -16.5, -1.0, 1.6, 0.8,
        [{"pin": "1", "net": "3V3", "lx": -0.5}, {"pin": "2", "net": "GND", "lx": 0.5}],
        pkg="C0603",
    )
    rep = audit_placement(b)
    eng = rep["engineering"]
    assert eng["local_bypass_caps"]["total"] == 2
    assert eng["local_bypass_caps"]["far_count"] == 2
    lb_refs = {v["ref"] for v in eng["local_bypass_caps"]["violations"]}
    assert lb_refs == {"C_V3", "C_NR"}
    assert eng["ic_power_pin_far_count"] >= 1
    assert eng["ic_power_pin_decap_max_mm"] > 20.0
    far_rails = {(v["ic_ref"], v["rail"]) for v in eng["ic_power_pin_decap"]["violations"]}
    assert ("U_MCU", "3V3") in far_rails
    assert ("U_MCU", "1V8") not in far_rails


def test_xtal_pair_crossing_and_load_cap_far():
    b = _base_board()
    b["comps"]["U_M"] = _make_comp(
        0.0, 0.0, 8.0, 8.0,
        [
            {"pin": "1", "net": "XTAL_IN", "lx": -1.0, "ly": -3.5},
            {"pin": "2", "net": "XTAL_OUT", "lx": 1.0, "ly": -3.5},
            {"pin": "3", "net": "GND", "lx": 0.0, "ly": 3.5},
            {"pin": "4", "net": "3V3", "lx": -3.5, "ly": 0.0},
            {"pin": "5", "net": "IO0", "lx": 3.5, "ly": 0.0},
            {"pin": "6", "net": "IO1", "lx": 3.5, "ly": 1.0},
            {"pin": "7", "net": "IO2", "lx": 3.5, "ly": -1.0},
            {"pin": "8", "net": "IO3", "lx": -3.5, "ly": 1.0},
        ],
        pkg="LQFP-48",
    )
    # Inverted X1 pads cause X-crossover between XTAL_IN and XTAL_OUT
    b["comps"]["X1"] = _make_comp(
        0.0, -7.0, 3.2, 2.5,
        [
            {"pin": "1", "net": "XTAL_OUT", "lx": -1.1, "ly": 0.8},
            {"pin": "2", "net": "GND", "lx": 1.1, "ly": -0.8},
            {"pin": "3", "net": "XTAL_IN", "lx": 1.1, "ly": 0.8},
            {"pin": "4", "net": "GND", "lx": -1.1, "ly": -0.8},
        ],
        pkg="XTAL_3225",
    )
    b["comps"]["C_L1"] = _make_comp(
        2.5, -6.2, 1.0, 0.6,
        [{"pin": "1", "net": "XTAL_IN", "lx": -0.4}, {"pin": "2", "net": "GND", "lx": 0.4}],
        pkg="C0402",
    )
    b["comps"]["C_L2"] = _make_comp(
        -6.5, -6.2, 1.0, 0.6,
        [{"pin": "1", "net": "XTAL_OUT", "lx": 0.4}, {"pin": "2", "net": "GND", "lx": -0.4}],
        pkg="C0402",
    )
    rep_bad = audit_placement(b)
    assert rep_bad["engineering"]["clock_crossings"] == 1
    assert any(f["severity"] == "high" and f["category"] == "XTAL_PAIR_CROSSING" for f in rep_bad["findings"])
    assert rep_bad["engineering"]["load_cap_far_count"] == 1
    assert any(f["category"] == "XTAL_LOAD_CAP_FAR" and f["ref"] == "C_L2" for f in rep_bad["findings"])

    # Un-cross by mirroring/swapping XTAL_IN & XTAL_OUT and move C_L2 next to X1
    b_ok = copy.deepcopy(b)
    b_ok["comps"]["X1"] = _make_comp(
        0.0, -7.0, 3.2, 2.5,
        [
            {"pin": "1", "net": "XTAL_IN", "lx": -1.1, "ly": 0.8},
            {"pin": "2", "net": "GND", "lx": 1.1, "ly": -0.8},
            {"pin": "3", "net": "XTAL_OUT", "lx": 1.1, "ly": 0.8},
            {"pin": "4", "net": "GND", "lx": -1.1, "ly": -0.8},
        ],
        pkg="XTAL_3225",
    )
    b_ok["comps"]["C_L1"] = _make_comp(
        -2.5, -6.2, 1.0, 0.6,
        [{"pin": "1", "net": "XTAL_IN", "lx": 0.4}, {"pin": "2", "net": "GND", "lx": -0.4}],
        pkg="C0402",
    )
    b_ok["comps"]["C_L2"] = _make_comp(
        2.5, -6.2, 1.0, 0.6,
        [{"pin": "1", "net": "XTAL_OUT", "lx": -0.4}, {"pin": "2", "net": "GND", "lx": 0.4}],
        pkg="C0402",
    )
    rep_ok = audit_placement(b_ok)
    assert rep_ok["engineering"]["clock_crossings"] == 0
    assert rep_ok["engineering"]["load_cap_far_count"] == 0
    assert rep_ok["score_100"] > rep_bad["score_100"] + 6.0


def test_hmi_display_envelope_rotary_pitch_rc_and_rf_connectors():
    b = _base_board(w=90.0, h=50.0)
    pads_30 = [{"pin": str(i + 1), "net": "GND" if i == 0 else f"D{i}", "lx": -9.0 + i * 0.62, "ly": 0.0} for i in range(30)]
    # Placed near north edge (overhangs +N) with tactile switch right below (-N blocked)
    b["comps"]["U_DISP"] = _make_comp(0.0, 21.0, 20.8, 3.1, pads_30, pkg="SSD1306-30PIN_FPC", comment="0.96-OLED")
    b["comps"]["BOOT"] = _make_comp(0.0, 12.0, 4.0, 2.5, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "BOOT"}], pkg="SW-SMD")
    # Two encoders too close (< 20 mm) with stranded RC passive (> 12 mm)
    enc_pads = [
        {"pin": "A", "net": "ENC_A", "lx": -2.5, "ly": -5.0, "th": True, "hole": 1.0},
        {"pin": "B", "net": "ENC_B", "lx": 2.5, "ly": -5.0, "th": True, "hole": 1.0},
        {"pin": "C", "net": "GND", "lx": 0.0, "ly": -5.0, "th": True, "hole": 1.0},
    ]
    b["comps"]["SW_A"] = _make_comp(-30.0, -10.0, 12.0, 14.0, enc_pads, pkg="SW-TH_EC11", comment="EC11")
    b["comps"]["SW_B"] = _make_comp(-12.0, -10.0, 12.0, 14.0, enc_pads, pkg="SW-TH_EC11", comment="EC11")
    b["comps"]["R_ENC"] = _make_comp(15.0, -10.0, 1.6, 0.8, [{"pin": "1", "net": "ENC_A"}, {"pin": "2", "net": "3V3"}], pkg="R0603")
    # Two co-edge SMA connectors too close (< 10 mm) with one rotated inward (180 deg on east edge)
    sma_pads = [{"pin": "1", "net": "SIG_RF", "th": True, "hole": 1.2}]
    tf_east = "600,300,0,0,0,0,190,0,-130"
    b["comps"]["RF1"] = _make_comp(40.0, 8.0, 7.0, 7.0, sma_pads, pkg="SMA-TH_EDGE", rot=0.0, params={"3D Model Transform": tf_east})
    b["comps"]["RF2"] = _make_comp(40.0, 0.0, 7.0, 7.0, sma_pads, pkg="SMA-TH_EDGE", rot=180.0, params={"3D Model Transform": tf_east})

    rep_bad = audit_placement(b)
    assert rep_bad["zones"]["U_DISP"] == "HMI_DISPLAY"
    cats = {f["category"] for f in rep_bad["findings"]}
    assert "DISPLAY_ENVELOPE_OCCLUSION" in cats
    assert "ROTARY_KNOB_COLLISION" in cats
    assert "ENCODER_RC_FAR" in cats
    assert "RF_CONNECTOR_PITCH_TIGHT" in cats
    assert "RF_CONNECTOR_INWARD" in cats

    # Fix all four: move display south-east with free north fold, space encoders 22 mm (MED tight), move RC close, fix SMA pitch & orientation
    b_mid = copy.deepcopy(b)
    b_mid["comps"]["U_DISP"] = _make_comp(14.0, -14.0, 20.8, 3.1, pads_30, pkg="SSD1306-30PIN_FPC", comment="0.96-OLED")
    b_mid["comps"]["BOOT"] = _make_comp(20.0, 18.0, 4.0, 2.5, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "BOOT"}], pkg="SW-SMD")
    b_mid["comps"]["SW_B"] = _make_comp(-8.0, -10.0, 12.0, 14.0, enc_pads, pkg="SW-TH_EC11", comment="EC11")
    b_mid["comps"]["R_ENC"] = _make_comp(-29.0, -18.0, 1.6, 0.8, [{"pin": "1", "net": "ENC_A"}, {"pin": "2", "net": "3V3"}], pkg="R0603")
    b_mid["comps"]["RF2"] = _make_comp(40.0, -6.0, 7.0, 7.0, sma_pads, pkg="SMA-TH_EDGE", rot=0.0, params={"3D Model Transform": tf_east})
    rep_mid = audit_placement(b_mid)
    mid_cats = {f["category"] for f in rep_mid["findings"]}
    assert "DISPLAY_ENVELOPE_OCCLUSION" not in mid_cats
    assert "ROTARY_KNOB_COLLISION" not in mid_cats
    assert "ROTARY_KNOB_PITCH_TIGHT" in mid_cats
    assert "RF_CONNECTOR_PITCH_TIGHT" not in mid_cats
    assert "RF_CONNECTOR_INWARD" not in mid_cats

    # Negative controls: varistor RV1 and USB-C TYPEC12PINCONN must NOT be treated as rotary encoders
    b_neg = _base_board(w=60.0, h=40.0)
    b_neg["comps"]["RV1"] = _make_comp(-10.0, 0.0, 10.0, 5.0, [{"pin": "1", "net": "AC_L"}, {"pin": "2", "net": "AC_N"}], pkg="Varistor_10D_W4.4_P7.5mm", comment="10D621K")
    b_neg["comps"]["USB1"] = _make_comp(0.0, 0.0, 9.0, 7.0, [{"pin": "1", "net": "VBUS", "th": True, "hole": 0.6}], pkg="USB-C-SMD_TYPE-C16PIN", mpn="TYPEC12PINCONN")
    # BOT-side SMA connector facing north (rot=180 -> outward) vs south (rot=0 -> inward)
    tf_north_bot = "250,448,0,180,0,0,0,192,-110"
    b_neg["comps"]["SMA_OK"] = _make_comp(-10.0, 17.5, 6.0, 5.0, sma_pads, pkg="SMA-TH_EDGE", side="BOT", rot=180.0, params={"3D Model Transform": tf_north_bot})
    b_neg["comps"]["SMA_IN"] = _make_comp(10.0, 17.5, 6.0, 5.0, sma_pads, pkg="SMA-TH_EDGE", side="BOT", rot=0.0, params={"3D Model Transform": tf_north_bot})
    rep_neg = audit_placement(b_neg)
    assert rep_neg["engineering"]["rotary_encoders"]["encoder_count"] == 0
    inward_refs = [v["ref"] for v in rep_neg["engineering"]["rf_connectors"]["inward_violations"]]
    assert inward_refs == ["SMA_IN"]
    # Positive control: stripped pkg-only rotary encoder with underscore before EC11 still detected
    b_pkg_only = _base_board(w=60.0, h=40.0)
    b_pkg_only["comps"]["SW_X"] = _make_comp(0.0, 0.0, 13.0, 16.0, enc_pads, pkg="SW-TH_EC11XXXXXXXX")
    rep_po = audit_placement(b_pkg_only)
    assert rep_po["engineering"]["rotary_encoders"]["encoder_refs"] == ["SW_X"]


def test_domain_boundary_stranded_bridge_and_calibrated_crossing_penalty():
    b = _base_board(w=90.0, h=50.0)
    # Digital cluster on west
    for idx in range(4):
        b["comps"][f"RD{idx}"] = _make_comp(
            -30.0 + idx * 3.0, 0.0, 2.0, 1.0,
            [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "GND"}],
            pkg="R0603",
        )
    # Analog cluster on east
    for idx in range(4):
        b["comps"][f"RA{idx}"] = _make_comp(
            20.0 + idx * 3.0, 0.0, 2.0, 1.0,
            [{"pin": "1", "net": "A3V3"}, {"pin": "2", "net": "AGND"}],
            pkg="R0603",
        )
    # Stranded 0-ohm bridge & filter inductor on far west (> 15 mm from analog hull at x >= 19)
    b["comps"]["R_BR"] = _make_comp(-40.0, 5.0, 2.0, 1.0, [{"pin": "1", "net": "GND"}, {"pin": "2", "net": "AGND"}], pkg="R0805", comment="0R")
    b["comps"]["L_FLT"] = _make_comp(-40.0, 8.0, 2.0, 1.2, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "A3V3"}], pkg="L0805", comment="10uH")
    rep_bad = audit_placement(b)
    dom_bad = rep_bad["engineering"]["domain_boundary"]
    assert dom_bad["split_detected"] is True
    assert dom_bad["stranded_count"] == 2
    assert {v["ref"] for v in dom_bad["stranded_bridges"]} == {"R_BR", "L_FLT"}
    assert any(f["severity"] == "high" and f["category"] == "DOMAIN_BRIDGE_STRANDED" for f in rep_bad["findings"])

    # Move bridges onto the analog/digital boundary
    b_ok = copy.deepcopy(b)
    b_ok["comps"]["R_BR"] = _make_comp(14.0, 0.0, 2.0, 1.0, [{"pin": "1", "net": "GND"}, {"pin": "2", "net": "AGND"}], pkg="R0805", comment="0R")
    b_ok["comps"]["L_FLT"] = _make_comp(14.0, 3.0, 2.0, 1.2, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "A3V3"}], pkg="L0805", comment="10uH")
    rep_ok = audit_placement(b_ok)
    assert rep_ok["engineering"]["domain_boundary"]["stranded_count"] == 0
    assert rep_ok["score_100"] > rep_bad["score_100"] + 10.0

    # Verify crossing penalty scales meaningfully above the old 6.0 cap
    bc = _base_board(w=60.0, h=60.0)
    # Construct 10 mutually crossing pairs (5 vertical x 5 horizontal = 25 crossings across 10 nets -> ratio 2.5 -> ~8.75 pts > 6.0)
    for k in range(5):
        bc["comps"][f"VX{k}A"] = _make_comp(-4.0 + k * 2.0, -15.0, 1.0, 1.0, [{"pin": "1", "net": f"VN{k}"}], pkg="R0402")
        bc["comps"][f"VX{k}B"] = _make_comp(-4.0 + k * 2.0, 15.0, 1.0, 1.0, [{"pin": "1", "net": f"VN{k}"}], pkg="R0402")
        bc["comps"][f"HZ{k}A"] = _make_comp(-15.0, -4.0 + k * 2.0, 1.0, 1.0, [{"pin": "1", "net": f"HN{k}"}], pkg="R0402")
        bc["comps"][f"HZ{k}B"] = _make_comp(15.0, -4.0 + k * 2.0, 1.0, 1.0, [{"pin": "1", "net": f"HN{k}"}], pkg="R0402")
    rep_cx = audit_placement(bc)
    assert rep_cx["routability"]["ratsnest_crossings"] == 25
    assert rep_cx["score_100"] < 93.0
