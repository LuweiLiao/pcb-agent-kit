"""Generic cross-board tests for topological switching-inductor detection and POWER_SW IC input decoupling."""
from __future__ import annotations

import copy
import math

from pcbtwin.checks.placement_audit import (
    _collect_switching_nets,
    _collect_switching_topology,
    audit_placement,
    classify_component_zone,
)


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
        "outline": loc_corners,
        "aoutline": aout,
    }


def _base_board(w: float = 70.0, h: float = 40.0) -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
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


def test_anonymous_sw_inductor_and_buck_ic_classified_by_topology():
    b = _base_board()
    b["comps"]["J1"] = _make_comp(
        -30.0, 0.0, 4.0, 8.0,
        [{"pin": "1", "net": "+5V", "lx": 1.0}, {"pin": "2", "net": "GND", "lx": -1.0}],
        pkg="CONN-2P",
    )
    # Generic 7-pin regulator with NO switching keyword in package/mpn/comment
    b["comps"]["U2"] = _make_comp(
        -10.0, 0.0, 2.0, 2.0,
        [
            {"pin": "1", "net": "+5V", "lx": -0.7, "ly": 0.5},
            {"pin": "2", "net": "$9N101", "lx": 0.7, "ly": 0.5},
            {"pin": "3", "net": "GND", "lx": -0.7, "ly": -0.5},
            {"pin": "4", "net": "FB_A", "lx": 0.7, "ly": -0.5},
            {"pin": "5", "net": "EN_A", "lx": 0.0, "ly": 0.5},
            {"pin": "6", "net": "NC", "lx": 0.0, "ly": -0.5},
            {"pin": "7", "net": "GND", "lx": 0.0, "ly": 0.0},
        ],
        pkg="DFN2020-6",
        mpn="GENERIC_REG_X",
    )
    b["comps"]["L1"] = _make_comp(
        -5.0, 0.0, 2.5, 2.0,
        [{"pin": "1", "net": "$9N101", "lx": -0.9}, {"pin": "2", "net": "PW_CORE_1V2", "lx": 0.9}],
        pkg="IND-2520",
        comment="1.5uH",
    )
    # Priority _POWER_SW_NET_RE inductor bridging SW_5V <-> VCC_5V stays POWER_SW
    b["comps"]["L2"] = _make_comp(
        -5.0, 8.0, 4.0, 4.0,
        [{"pin": "1", "net": "SW_5V", "lx": -1.5}, {"pin": "2", "net": "VCC_5V", "lx": 1.5}],
        pkg="IND-4040",
        comment="4.7uH",
    )
    b["comps"]["U1"] = _make_comp(
        15.0, 0.0, 8.0, 8.0,
        [{"pin": str(i + 1), "net": "PW_CORE_1V2" if i == 0 else ("GND" if i == 1 else f"SIG{i}")} for i in range(16)],
        pkg="QFN-16",
    )
    b["comps"]["X1"] = _make_comp(
        15.0, -9.0, 3.2, 2.5,
        [{"pin": "1", "net": "SIG2", "lx": -1.0}, {"pin": "2", "net": "SIG3", "lx": 1.0}],
        pkg="XTAL-3225",
    )

    sw_nets, topo_ics, ind_pwr = _collect_switching_topology(b["comps"])
    assert "$9N101" in sw_nets
    assert "$9N101" in _collect_switching_nets(b["comps"])
    assert "U2" in topo_ics
    assert ind_pwr["U2"] == {"PW_CORE_1V2"}

    rep = audit_placement(b)
    assert rep["zones"]["L1"] == "POWER_SW"
    assert rep["zones"]["L2"] == "POWER_SW"
    assert rep["zones"]["U2"] == "POWER_SW"
    assert rep["engineering"]["power_flow_score"] is not None
    assert rep["engineering"]["clock_details"][0]["power_sw_dist_mm"] is not None


def test_inductor_topology_exclusions_have_zero_false_positives():
    b = _base_board()
    # 1. Ferrite bead labeled L* with bead metadata (even on a switching-looking node)
    b["comps"]["L_FB"] = _make_comp(
        -20.0, 0.0, 1.6, 0.8,
        [{"pin": "1", "net": "$8N10"}, {"pin": "2", "net": "3V3"}],
        pkg="L0603",
        mpn="BLM18PG121SN1",
    )
    # 2. Explicit FB* refdes
    b["comps"]["FB1"] = _make_comp(
        -20.0, 4.0, 1.6, 0.8,
        [{"pin": "1", "net": "$8N10"}, {"pin": "2", "net": "3V3"}],
        pkg="L0603",
        comment="FERRITE_BEAD",
    )
    # 3. Dual-power-rail DC filter inductor (3V3 <-> A3V3)
    b["comps"]["L_FILT"] = _make_comp(
        -10.0, 0.0, 2.0, 1.2,
        [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "A3V3"}],
        pkg="L0805",
        comment="10uH",
    )
    # 4. GND-connected inductor
    b["comps"]["L_GND"] = _make_comp(
        -10.0, 4.0, 2.0, 1.2,
        [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "GND"}],
        pkg="L0805",
    )
    # 5. Signal inductor and RF inductor (neither side is power)
    b["comps"]["L_SIG"] = _make_comp(
        -10.0, -8.0, 1.0, 0.5,
        [{"pin": "1", "net": "SIG_A"}, {"pin": "2", "net": "SIG_B"}],
        pkg="L0402",
        comment="4.7nH",
    )
    b["comps"]["L_RF"] = _make_comp(
        -10.0, -4.0, 1.0, 0.5,
        [{"pin": "1", "net": "RF_A"}, {"pin": "2", "net": "RF_B"}],
        pkg="L0402",
        comment="4.7nH",
    )
    # 6. LDO IC wired to anonymous node + inductor must NOT promote
    b["comps"]["U_LDO"] = _make_comp(
        5.0, 0.0, 3.0, 3.0,
        [
            {"pin": "1", "net": "+5V"},
            {"pin": "2", "net": "GND"},
            {"pin": "3", "net": "$8N20"},
            {"pin": "4", "net": "OUT_A"},
        ],
        pkg="SOT-223",
        comment="LDO",
    )
    b["comps"]["L_AFTER_LDO"] = _make_comp(
        10.0, 0.0, 2.0, 1.2,
        [{"pin": "1", "net": "$8N20"}, {"pin": "2", "net": "3V3"}],
        pkg="L0805",
        comment="10uH",
    )
    # 7. Analog IC wired to anonymous node + inductor must NOT promote
    b["comps"]["U_ANA"] = _make_comp(
        5.0, 8.0, 4.0, 4.0,
        [
            {"pin": "1", "net": "+5V"},
            {"pin": "2", "net": "GND"},
            {"pin": "3", "net": "$8N30"},
            {"pin": "4", "net": "AIN1"},
        ],
        pkg="SOIC-8",
        comment="OPAMP",
    )
    b["comps"]["L_AFTER_ANA"] = _make_comp(
        10.0, 8.0, 2.0, 1.2,
        [{"pin": "1", "net": "$8N30"}, {"pin": "2", "net": "A3V3"}],
        pkg="L0805",
    )
    # 8. Connector named USB* / J* must NOT promote
    b["comps"]["J_PWR"] = _make_comp(
        20.0, 0.0, 6.0, 6.0,
        [{"pin": "1", "net": "+5V"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "$8N40"}],
        pkg="CONN-3P",
    )
    b["comps"]["L_AFTER_CONN"] = _make_comp(
        25.0, 0.0, 2.0, 1.2,
        [{"pin": "1", "net": "$8N40"}, {"pin": "2", "net": "3V3"}],
        pkg="L0805",
    )
    # 9. Oversized 32-pin IC must NOT promote
    b["comps"]["U_BIG"] = _make_comp(
        20.0, 10.0, 7.0, 7.0,
        [{"pin": str(i + 1), "net": "+5V" if i == 0 else ("GND" if i == 1 else ("$8N50" if i == 2 else f"IO{i}"))} for i in range(32)],
        pkg="QFN-32",
    )
    b["comps"]["L_AFTER_BIG"] = _make_comp(
        26.0, 10.0, 2.0, 1.2,
        [{"pin": "1", "net": "$8N50"}, {"pin": "2", "net": "3V3"}],
        pkg="L0805",
    )
    # 10. Dummy IC sharing $8N10 to confirm ferrite bead exclusion holds even with a valid peer IC
    b["comps"]["U_SW_FAKE"] = _make_comp(
        -25.0, 0.0, 3.0, 3.0,
        [
            {"pin": "1", "net": "+5V"},
            {"pin": "2", "net": "GND"},
            {"pin": "3", "net": "$8N10"},
            {"pin": "4", "net": "FB_X"},
        ],
        pkg="SOT-23-6",
    )

    sw_nets, topo_ics, _ind_pwr = _collect_switching_topology(b["comps"])
    assert sw_nets == set()
    assert topo_ics == set()

    rep = audit_placement(b)
    for ref in ("L_FB", "FB1", "L_FILT", "L_GND", "L_SIG", "L_AFTER_LDO", "L_AFTER_ANA", "L_AFTER_CONN", "L_AFTER_BIG"):
        assert rep["zones"][ref] == "PASSIVE", f"{ref} unexpectedly classified as {rep['zones'][ref]}"
    assert rep["zones"]["L_RF"] == "RF"
    assert rep["zones"]["U_LDO"] != "POWER_SW"
    assert rep["zones"]["U_ANA"] == "ANALOG_SENS"
    assert rep["zones"]["U_BIG"] == "MCU_DIG"
    assert classify_component_zone("L_FB", b["comps"]["L_FB"], switching_nets={"$8N10"}) == "PASSIVE"


def test_power_sw_ic_input_decap_enforced_and_inductors_excluded():
    b = _base_board(w=80.0, h=40.0)
    # 7-pin (< 8 pins!) Buck regulator U_SML with input +5V and inductor-side OUT_1V2
    b["comps"]["U_SML"] = _make_comp(
        -15.0, 0.0, 2.0, 2.0,
        [
            {"pin": "1", "net": "+5V", "lx": -0.7, "ly": 0.5},
            {"pin": "2", "net": "$7N1", "lx": 0.7, "ly": 0.5},
            {"pin": "3", "net": "GND", "lx": -0.7, "ly": -0.5},
            {"pin": "4", "net": "FB1", "lx": 0.7, "ly": -0.5},
            {"pin": "5", "net": "EN1", "lx": 0.0, "ly": 0.5},
            {"pin": "6", "net": "NC", "lx": 0.0, "ly": -0.5},
            {"pin": "7", "net": "GND", "lx": 0.0, "ly": 0.0},
        ],
        pkg="DFN2020-6",
    )
    b["comps"]["L_SML"] = _make_comp(
        -11.0, 0.0, 2.5, 2.0,
        [{"pin": "1", "net": "$7N1", "lx": -0.9}, {"pin": "2", "net": "OUT_1V2", "lx": 0.9}],
        pkg="IND-2520",
    )
    # 16-pin Buck regulator U_MID with input +5V and inductor-side OUT_3V3
    b["comps"]["U_MID"] = _make_comp(
        5.0, 0.0, 3.0, 3.0,
        [
            {"pin": "1", "net": "+5V", "lx": -1.2, "ly": 0.5},
            {"pin": "2", "net": "$7N2", "lx": 1.2, "ly": 0.5},
            {"pin": "3", "net": "OUT_3V3", "lx": 1.2, "ly": -0.5},
            {"pin": "4", "net": "GND", "lx": -1.2, "ly": -0.5},
        ]
        + [{"pin": str(i), "net": f"AUX{i}", "lx": 0.0, "ly": 0.0} for i in range(5, 17)],
        pkg="QFN-16",
    )
    b["comps"]["L_MID"] = _make_comp(
        9.5, 0.0, 4.0, 4.0,
        [{"pin": "1", "net": "$7N2", "lx": -1.5}, {"pin": "2", "net": "OUT_3V3", "lx": 1.5}],
        pkg="IND-4040",
    )
    # Decaps right next to both regulators
    b["comps"]["C_IN1"] = _make_comp(
        -17.0, 0.5, 1.6, 0.8,
        [{"pin": "1", "net": "+5V", "lx": 0.5}, {"pin": "2", "net": "GND", "lx": -0.5}],
        pkg="C0603",
    )
    b["comps"]["C_IN2"] = _make_comp(
        2.5, 0.5, 1.6, 0.8,
        [{"pin": "1", "net": "+5V", "lx": 0.5}, {"pin": "2", "net": "GND", "lx": -0.5}],
        pkg="C0603",
    )
    # Output cap at ~8.2 mm from U_MID output pin -> passes 10.0 mm general output limit
    b["comps"]["C_OUT2"] = _make_comp(
        14.4, -0.5, 1.6, 0.8,
        [{"pin": "1", "net": "OUT_3V3", "lx": 0.0}, {"pin": "2", "net": "GND", "lx": 0.6}],
        pkg="C0603",
    )
    # Non-topological POWER_SW IC (meta-matched, no inductor) uses standard 10.0 mm limit
    b["comps"]["U_META_SW"] = _make_comp(
        24.0, 10.0, 3.0, 3.0,
        [
            {"pin": "1", "net": "VBUS", "lx": -1.0},
            {"pin": "2", "net": "GND", "lx": 1.0},
            {"pin": "3", "net": "LX_X", "lx": 0.0, "ly": 1.0},
            {"pin": "4", "net": "FB_X", "lx": 0.0, "ly": -1.0},
        ],
        pkg="SOT-23-6",
        comment="BUCK",
    )
    b["comps"]["C_VBUS"] = _make_comp(
        31.5, 10.0, 1.6, 0.8,
        [{"pin": "1", "net": "VBUS", "lx": 0.0}, {"pin": "2", "net": "GND", "lx": 0.6}],
        pkg="C0603",
    )

    rep_ok = audit_placement(b)
    ic_ok = rep_ok["engineering"]["ic_power_pin_decap"]
    assert ic_ok["far_rail_count"] == 0
    checked_refs = {d["ic_ref"] for d in ic_ok["details"]}
    assert {"U_SML", "U_MID", "U_META_SW"} <= checked_refs
    assert "L_SML" not in checked_refs
    assert "L_MID" not in checked_refs

    # Move both +5V input caps away: U_MID at ~7.8 mm (> 7.0 mm) and U_SML at ~18.5 mm (> 7.0 mm)
    b_bad = copy.deepcopy(b)
    b_bad["comps"]["C_IN1"] = _make_comp(
        -1.5, 8.0, 1.6, 0.8,
        [{"pin": "1", "net": "+5V", "lx": 0.0}, {"pin": "2", "net": "GND", "lx": 0.6}],
        pkg="C0603",
    )
    b_bad["comps"]["C_IN2"] = _make_comp(
        -1.5, 6.0, 1.6, 0.8,
        [{"pin": "1", "net": "+5V", "lx": 0.0}, {"pin": "2", "net": "GND", "lx": 0.6}],
        pkg="C0603",
    )
    rep_bad = audit_placement(b_bad)
    ic_bad = rep_bad["engineering"]["ic_power_pin_decap"]
    viol_map = {(v["ic_ref"], v["rail"]): v for v in ic_bad["violations"]}
    assert ("U_SML", "+5V") in viol_map
    assert ("U_MID", "+5V") in viol_map
    assert viol_map[("U_SML", "+5V")]["limit_mm"] == 7.0
    assert viol_map[("U_MID", "+5V")]["limit_mm"] == 7.0
    assert ("U_MID", "OUT_3V3") not in viol_map
    assert ("U_META_SW", "VBUS") not in viol_map
    assert all(v["ic_ref"] not in ("L_SML", "L_MID") for v in ic_bad["violations"])
    assert any(f["category"] == "IC_POWER_PIN_DECAP_FAR" and f["ref"] == "U_SML" for f in rep_bad["findings"])
    assert any(f["category"] == "IC_POWER_PIN_DECAP_FAR" and f["ref"] == "U_MID" for f in rep_bad["findings"])
    assert rep_bad["score_100"] < rep_ok["score_100"]
