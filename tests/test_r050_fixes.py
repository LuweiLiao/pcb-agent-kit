"""Synthetic regression tests for unified power-rail coverage, analog IC recognition, and rotated escape probes."""
from __future__ import annotations

import math

from pcbtwin.checks import _geom, fab_dfm, net_audit
from pcbtwin.checks.placement_audit import (
    _collect_one_hop_analog_refs,
    audit_placement,
    classify_component_zone,
)
from pcbtwin.core import route_check


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.6,
    *,
    layer: str = "TOP",
    arot: float = 0.0,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "plated": True,
        "hole": 0.0,
        "ax": ax,
        "ay": ay,
        "arot": arot,
        "shape": "rect",
        "w": w,
        "h": h,
        "lx": 0.0,
        "ly": 0.0,
        "lrot": 0.0,
    }


def _rot_pt(lx: float, ly: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return (lx * c - ly * s, lx * s + ly * c)


def _comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "SOIC-8",
    comment: str = "",
    mpn: str = "",
    side: str = "TOP",
    rot: float = 0.0,
) -> dict:
    mir = side == "BOT"
    vrot = (-rot if mir else rot) % 360.0
    sx = -1.0 if mir else 1.0
    corners_local = [(-w / 2.0, -h / 2.0), (w / 2.0, -h / 2.0), (w / 2.0, h / 2.0), (-w / 2.0, h / 2.0)]
    aoutline = []
    for lx, ly in corners_local:
        rx, ry = _rot_pt(lx * sx, ly, vrot)
        aoutline.append([cx + rx, cy + ry])
    placed = []
    for idx, spec in enumerate(pads):
        lx = float(spec.get("lx", 0.0))
        ly = float(spec.get("ly", 0.0))
        rx, ry = _rot_pt(lx * sx, ly, vrot)
        p = _pad(
            str(spec.get("pin", idx + 1)),
            str(spec.get("net", "")),
            cx + rx,
            cy + ry,
            float(spec.get("w", 0.45)),
            float(spec.get("h", 0.45)),
            layer=side,
            arot=vrot,
        )
        p["lx"] = lx
        p["ly"] = ly
        placed.append(p)
    return {
        "pkg": pkg,
        "comment": comment,
        "mpn": mpn,
        "side": side,
        "x": cx,
        "y": cy,
        "rot": rot,
        "mirror": mir,
        "vrot": vrot,
        "outline": [[lx, ly] for lx, ly in corners_local],
        "aoutline": aoutline,
        "pads": placed,
    }


def _board(comps: dict, *, w: float = 60.0, h: float = 60.0) -> dict:
    hw, hh = w / 2.0, h / 2.0
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]],
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [],
        "comps": comps,
        "tracks": [],
        "vias": [],
        "arcs": [],
        "regions": [],
    }


def _make_qfn_pads(n_per_side: int = 4, body_size: float = 10.0, pitch: float = 0.5) -> list[dict]:
    pads = []
    half = body_size * 0.5
    span = (n_per_side - 1) * pitch
    pin = 1
    for i in range(n_per_side):
        pos = -span * 0.5 + i * pitch
        pads.append({"pin": str(pin), "net": f"SIG_S{i}", "lx": pos, "ly": -half + 0.3, "w": 0.25, "h": 0.5})
        pin += 1
    for i in range(n_per_side):
        pos = -span * 0.5 + i * pitch
        pads.append({"pin": str(pin), "net": f"SIG_E{i}", "lx": half - 0.3, "ly": pos, "w": 0.5, "h": 0.25})
        pin += 1
    for i in range(n_per_side):
        pos = -span * 0.5 + i * pitch
        pads.append({"pin": str(pin), "net": f"SIG_N{i}", "lx": pos, "ly": half - 0.3, "w": 0.25, "h": 0.5})
        pin += 1
    for i in range(n_per_side):
        pos = -span * 0.5 + i * pitch
        pads.append({"pin": str(pin), "net": f"SIG_W{i}", "lx": -half + 0.3, "ly": pos, "w": 0.5, "h": 0.25})
        pin += 1
    pads.append({"pin": str(pin), "net": "GND", "lx": 0.0, "ly": 0.0, "w": 4.0, "h": 4.0})
    return pads


def test_power_rail_regex_expanded_and_zero_false_positives() -> None:
    assert _geom.POWER_OR_GND_NET_RE is route_check.POWER_OR_GND_NET_RE
    assert fab_dfm._DEFAULT_POWER_GND_RE is route_check.POWER_OR_GND_NET_RE
    assert net_audit._POWER_NET_RE is route_check.POWER_OR_GND_NET_RE

    positives = (
        "BAT",
        "BAT1",
        "BAT2",
        "BAT3",
        "V_BAT",
        "DC_IN",
        "DCIN",
        "LDO33_OUT",
        "LDO_IN",
        "VBUSC_1",
        "VBUSC_2",
        "VBUSC_3",
        "VBUSC_4",
        "VCC3V3A",
        "VCCIN",
        "VCCIO",
        "VCCIO5",
        "VCCIO6",
        "VCCIO_ACODEC",
        "VCCIO_SD",
        "VDD12A",
        "VDD33TXRX1",
        "VDD33TXRX2",
        "VDDCR",
        "VREF_2.5",
        "DDR0_VREF",
        "JTAG_VREF",
        "VREF",
    )
    for net in positives:
        assert route_check.is_power(net) is True, f"route_check missed {net}"
        assert _geom.is_power_or_gnd_net(net) is True, f"_geom missed {net}"

    negatives = (
        "+5_FB",
        "FB_5V",
        "FB_9V",
        "SW_5V",
        "SW_10V",
        "SW_POWER",
        "EN_AVDD_P",
        "VCC_EN",
        "VBUS_DET",
        "VBUS_VSENSE",
        "BAT_ADC",
        "BAT_FG",
        "BAT_SENSE",
        "LDO_EN",
        "LDO_PG",
        "LED_BAT_A",
        "LED_5V_A",
        "USB_D+",
        "LVDS_CLK+",
        "MDI0+",
        "TX0+",
    )
    for net in negatives:
        assert route_check.is_power(net) is False, f"route_check false-positive on {net}"
        assert _geom.is_power_or_gnd_net(net) is False, f"_geom false-positive on {net}"

    # Verify 2-pin cap bridging VDD12A <-> GND classifies as DECAP.
    decap = _comp(
        0.0,
        0.0,
        1.6,
        0.8,
        [{"pin": "1", "net": "VDD12A", "lx": -0.5}, {"pin": "2", "net": "GND", "lx": 0.5}],
        pkg="C0402",
    )
    assert classify_component_zone("C10", decap) == "DECAP"


def test_analog_ic_meta_and_one_hop_passive_inference() -> None:
    # 1. Generic metadata prefixes for op-amps, ADC drivers, and high-speed ADCs.
    for ref, mpn, pkg, npads in (
        ("U10", "GS8504-TR", "TSSOP-14", 14),
        ("U11", "SGM8701XS8G/TR", "SOIC-8", 8),
        ("U12", "LTC2202IUP#TRPBF", "QFN-64", 65),
        ("U13", "ADA4901-1ACPZ-R7", "LFCSP-16", 17),
    ):
        pads = [{"pin": str(i + 1), "net": f"SIG_{i}"} for i in range(npads)]
        comp = _comp(0.0, 0.0, 5.0, 5.0, pads, pkg=pkg, mpn=mpn)
        assert classify_component_zone(ref, comp) == "ANALOG_SENS", (ref, mpn)

    # 2. Unknown small op-amp bridged through 2-pin R/C passives to HSADC/ADC nets -> ANALOG_SENS
    #    and rf_analog_to_power_min_mm computes a non-null distance to switching stage.
    comps = {
        "U20": _comp(
            -12.0,
            0.0,
            4.9,
            3.9,
            [
                {"pin": "1", "net": "$N1", "lx": -1.8, "ly": -1.2},
                {"pin": "2", "net": "$N2", "lx": -1.8, "ly": -0.4},
                {"pin": "3", "net": "GND", "lx": -1.8, "ly": 0.4},
                {"pin": "4", "net": "3V3", "lx": -1.8, "ly": 1.2},
                {"pin": "5", "net": "$N3", "lx": 1.8, "ly": 1.2},
                {"pin": "6", "net": "IN0", "lx": 1.8, "ly": 0.4},
                {"pin": "7", "net": "IN1", "lx": 1.8, "ly": -0.4},
                {"pin": "8", "net": "3V3", "lx": 1.8, "ly": -1.2},
            ],
            pkg="SOP-8",
            mpn="GENERIC_DUAL_IC",
        ),
        "R20": _comp(
            -7.0,
            0.0,
            1.6,
            0.8,
            [{"pin": "1", "net": "$N1", "lx": -0.5}, {"pin": "2", "net": "HSADC0", "lx": 0.5}],
            pkg="R0402",
        ),
        "C20": _comp(
            -7.0,
            2.0,
            1.6,
            0.8,
            [{"pin": "1", "net": "$N2", "lx": -0.5}, {"pin": "2", "net": "ADC0_IN", "lx": 0.5}],
            pkg="C0402",
        ),
        # Negative controls: digital MCU, Flash memory, USB bridge, and SMPS regulator must NOT match 1-hop.
        "U30": _comp(
            0.0,
            12.0,
            5.0,
            5.0,
            [{"pin": str(i + 1), "net": "$N1" if i == 0 else f"PA{i}"} for i in range(8)],
            pkg="SOP-8",
            mpn="STM32G011",
        ),
        "U31": _comp(
            10.0,
            12.0,
            5.0,
            5.0,
            [{"pin": str(i + 1), "net": "$N1" if i == 0 else f"IO{i}"} for i in range(8)],
            pkg="SOP-8",
            mpn="W25Q64JV",
        ),
        "U32": _comp(
            20.0,
            12.0,
            5.0,
            5.0,
            [{"pin": str(i + 1), "net": "$N1" if i == 0 else f"TX{i}"} for i in range(10)],
            pkg="SOP-10",
            mpn="CH340N",
        ),
        "U40": _comp(
            15.0,
            0.0,
            4.0,
            4.0,
            [
                {"pin": "1", "net": "SW_BUCK", "lx": -1.5, "ly": -1.0},
                {"pin": "2", "net": "GND", "lx": -1.5, "ly": 1.0},
                {"pin": "3", "net": "VIN", "lx": 1.5, "ly": 1.0},
                {"pin": "4", "net": "FB_BUCK", "lx": 1.5, "ly": -1.0},
            ],
            pkg="SOT23-6",
            mpn="BUCK_REG",
        ),
        "U41": _comp(
            15.0,
            -10.0,
            4.0,
            4.0,
            [
                {"pin": "1", "net": "SW_BUCK", "lx": -1.5, "ly": -1.0},
                {"pin": "2", "net": "GND", "lx": -1.5, "ly": 1.0},
                {"pin": "3", "net": "3V3", "lx": 1.5, "ly": 1.0},
                {"pin": "4", "net": "$N1", "lx": 1.5, "ly": -1.0},
            ],
            pkg="SOT23-6",
            mpn="GENERIC_SW",
        ),
        "L40": _comp(
            20.0,
            0.0,
            4.0,
            4.0,
            [{"pin": "1", "net": "SW_BUCK", "lx": -1.5}, {"pin": "2", "net": "3V3", "lx": 1.5}],
            pkg="IND-SMD",
            comment="4.7uH",
        ),
    }
    inferred = _collect_one_hop_analog_refs(comps, switching_nets={"SW_BUCK"})
    assert inferred == {"U20"}

    rep = audit_placement(_board(comps))
    assert rep["zones"]["U20"] == "ANALOG_SENS"
    assert rep["zones"]["U30"] == "MCU_DIG"
    assert rep["zones"]["U31"] == "MCU_DIG"
    assert rep["zones"]["U32"] == "MCU_DIG"
    assert rep["zones"]["U40"] == "POWER_SW"
    assert rep["zones"]["U41"] == "POWER_SW"
    iso_mm = rep["engineering"]["rf_analog_to_power_min_mm"]
    assert iso_mm is not None and 20.0 < iso_mm < 26.0


def test_rotated_escape_congestion_probes_and_orthogonal_parity() -> None:
    qfn_pads = _make_qfn_pads(n_per_side=4, body_size=10.0, pitch=0.5)

    # Orthogonal reference (0 deg): neighbor placed 0.70 mm outside local +Y face (y = 5.0 + 0.70 + 0.50 = 6.20)
    b_ortho = _board(
        {
            "U_IC": _comp(0.0, 0.0, 10.0, 10.0, qfn_pads, pkg="QFN-16", rot=0.0),
            "C_N": _comp(0.0, 6.2, 1.0, 1.0, [{"pin": "1", "net": "GND", "lx": -0.3}, {"pin": "2", "net": "3V3", "lx": 0.3}], pkg="C0402"),
        }
    )
    rep_ortho = audit_placement(b_ortho)
    det_ortho = next(d for d in rep_ortho["engineering"]["escape_congestion"]["details"] if d["ref"] == "U_IC")
    assert det_ortho["probe_frame"] == "axis_aligned"
    assert abs(det_ortho["side_min_gap_mm"]["N"] - 0.70) < 0.02
    assert det_ortho["side_min_gap_mm"]["E"] == 1.5
    assert det_ortho["side_min_gap_mm"]["S"] == 1.5
    assert det_ortho["side_min_gap_mm"]["W"] == 1.5

    # Rotated 135 deg on TOP and 225 deg on BOT: rotate the same neighbor identically in local frame!
    for rot_deg, side in ((135.0, "TOP"), (225.0, "BOT"), (45.0, "TOP"), (315.0, "TOP")):
        mir = side == "BOT"
        vrot = (-rot_deg if mir else rot_deg) % 360.0
        nx, ny = _rot_pt(0.0, 6.2, vrot)
        b_rot = _board(
            {
                "U_IC": _comp(0.0, 0.0, 10.0, 10.0, qfn_pads, pkg="QFN-16", rot=rot_deg, side=side),
                "C_N": _comp(
                    nx,
                    ny,
                    1.0,
                    1.0,
                    [{"pin": "1", "net": "GND", "lx": -0.3}, {"pin": "2", "net": "3V3", "lx": 0.3}],
                    pkg="C0402",
                    rot=rot_deg,
                    side=side,
                ),
            }
        )
        rep_rot = audit_placement(b_rot)
        det_rot = next(d for d in rep_rot["engineering"]["escape_congestion"]["details"] if d["ref"] == "U_IC")
        assert det_rot["probe_frame"] == "rotated", (rot_deg, side)
        assert abs(det_rot["side_min_gap_mm"]["N"] - 0.70) < 0.02, (rot_deg, side, det_rot["side_min_gap_mm"])
        assert det_rot["side_min_gap_mm"]["E"] == 1.5
        assert det_rot["side_min_gap_mm"]["S"] == 1.5
        assert det_rot["side_min_gap_mm"]["W"] == 1.5
        assert abs(det_rot["free_margin_min_mm"] - 0.70) < 0.02

    # Ensure corner-dead-zone diagonal neighbor placed near the true edge (0.65 mm out) is detected,
    # whereas an empty corner void outside the rotated edge square is NOT falsely charged to another edge.
    vrot = 135.0
    dx, dy = _rot_pt(-5.0 - 0.65 - 0.4, 0.0, vrot)
    cx_void, cy_void = _rot_pt(6.0, 6.0, vrot)
    b_diag = _board(
        {
            "U_IC": _comp(0.0, 0.0, 10.0, 10.0, qfn_pads, pkg="QFN-16", rot=135.0),
            "TP_W": _comp(dx, dy, 0.8, 0.8, [{"pin": "1", "net": "S0"}], pkg="TP08", rot=135.0),
            "C_CORNER": _comp(cx_void, cy_void, 0.8, 0.8, [{"pin": "1", "net": "GND", "lx": -0.2}, {"pin": "2", "net": "3V3", "lx": 0.2}], pkg="C0402"),
        }
    )
    rep_diag = audit_placement(b_diag)
    det_diag = next(d for d in rep_diag["engineering"]["escape_congestion"]["details"] if d["ref"] == "U_IC")
    assert det_diag["probe_frame"] == "rotated"
    assert abs(det_diag["side_min_gap_mm"]["W"] - 0.65) < 0.02
    assert det_diag["side_min_gap_mm"]["E"] == 1.5
    assert det_diag["side_min_gap_mm"]["N"] == 1.5
    assert det_diag["side_min_gap_mm"]["S"] == 1.5


def test_switching_buck_precedence_and_tlv_family_guards() -> None:
    # 1. TLV62130-style switching Buck with VCCIN + SW inductor + VCC1V8 must be POWER_SW,
    #    never ANALOG_SENS, and must not raise RF_POWER_ISOLATION against a nearby POWER_SW IC.
    comps = {
        "U_BUCK": _comp(
            0.0,
            0.0,
            3.0,
            3.0,
            [
                {"pin": "1", "net": "NetL_SW", "lx": -1.2, "ly": -0.5},
                {"pin": "2", "net": "NetL_SW", "lx": -1.2, "ly": 0.0},
                {"pin": "3", "net": "NetL_SW", "lx": -1.2, "ly": 0.5},
                {"pin": "4", "net": "1V8_PG", "lx": -0.5, "ly": 1.2},
                {"pin": "5", "net": "NetR_FB", "lx": 0.5, "ly": 1.2},
                {"pin": "6", "net": "GND", "lx": 1.2, "ly": 0.5},
                {"pin": "7", "net": "VCCIN", "lx": 1.2, "ly": 0.0},
                {"pin": "8", "net": "VCC1V8", "lx": 1.2, "ly": -0.5},
            ],
            pkg="QFN-16_L3.0-W3.0-P0.50-TL-EP",
            comment="TLV62130RGT",
        ),
        "L_BUCK": _comp(
            -5.0,
            0.0,
            3.0,
            3.0,
            [{"pin": "1", "net": "NetL_SW", "lx": -1.0}, {"pin": "2", "net": "VCC1V8", "lx": 1.0}],
            pkg="IND-SMD_L3.0-W3.0",
            comment="2.2uH",
        ),
        "U_NEIGHBOR_SW": _comp(
            5.0,
            0.0,
            3.0,
            3.0,
            [
                {"pin": "1", "net": "VCC3V3", "lx": -1.0, "ly": -0.6},
                {"pin": "2", "net": "VCC1V5", "lx": -1.0, "ly": 0.6},
                {"pin": "3", "net": "DDRVTT", "lx": 1.0, "ly": 0.6},
                {"pin": "4", "net": "GND", "lx": 1.0, "ly": -0.6},
            ],
            pkg="WSON-10",
            comment="TPS51200DRCR",
        ),
        # 2. Multi-pin SW-node topology precedence: even an IC whose MPN hits an analog prefix
        #    (TLV350) must resolve to POWER_SW when multiple SW pins drive a 2-pin power inductor.
        "U_TOPO_BUCK": _comp(
            -12.0,
            10.0,
            3.0,
            3.0,
            [
                {"pin": "1", "net": "NetL_T", "lx": -1.0, "ly": -0.6},
                {"pin": "2", "net": "NetL_T", "lx": -1.0, "ly": 0.0},
                {"pin": "3", "net": "GND", "lx": -1.0, "ly": 0.6},
                {"pin": "4", "net": "VCCIN", "lx": 1.0, "ly": 0.5},
                {"pin": "5", "net": "VCC1V2", "lx": 1.0, "ly": -0.5},
            ],
            pkg="QFN-8",
            mpn="TLV350_SW_SYNTH",
        ),
        "L_TOPO": _comp(
            -17.0,
            10.0,
            3.0,
            3.0,
            [{"pin": "1", "net": "NetL_T", "lx": -1.0}, {"pin": "2", "net": "VCC1V2", "lx": 1.0}],
            pkg="IND-SMD",
            comment="1uH",
        ),
    }
    rep = audit_placement(_board(comps))
    assert rep["zones"]["U_BUCK"] == "POWER_SW"
    assert rep["zones"]["U_TOPO_BUCK"] == "POWER_SW"
    assert not any(f["category"] == "RF_POWER_ISOLATION" for f in rep["findings"])

    # 3. TLV62569 / TLV61xxx Buck/Boost and TLV7xx / TLV1117 LDOs must NOT classify as ANALOG_SENS.
    sw_sot = _comp(
        0.0,
        0.0,
        3.0,
        1.7,
        [{"pin": str(i + 1), "net": "GND" if i == 1 else f"$N{i}"} for i in range(5)],
        pkg="SOT-23-5",
        mpn="TLV62569DBVR",
    )
    assert classify_component_zone("U_SW_SOT", sw_sot) == "POWER_SW"

    boost_sot = _comp(
        0.0,
        0.0,
        3.0,
        1.7,
        [{"pin": str(i + 1), "net": "GND" if i == 1 else f"$B{i}"} for i in range(6)],
        pkg="SOT-23-6",
        mpn="TLV61023DRLR",
    )
    assert classify_component_zone("U_BST_SOT", boost_sot) == "POWER_SW"

    for ldo_ref, ldo_mpn in (("U_LDO1", "TLV75533PDBVR"), ("U_LDO2", "TLV1117-33IDCYR")):
        ldo = _comp(
            0.0,
            0.0,
            3.0,
            1.7,
            [{"pin": str(i + 1), "net": "GND" if i == 1 else f"PWR_{i}"} for i in range(5)],
            pkg="SOT-23-5",
            mpn=ldo_mpn,
        )
        assert classify_component_zone(ldo_ref, ldo) != "ANALOG_SENS", ldo_mpn

    # 4. Genuine TI TLV analog op-amps / comparators / voltage references MUST remain ANALOG_SENS.
    for ana_ref, ana_mpn, npads in (
        ("U_OP1", "TLV9152IDR", 8),
        ("U_OP2", "TLV2372IDR", 8),
        ("U_OP3", "TLV9062IDR", 8),
        ("U_OP4", "TLV6001IDBVR", 5),
        ("U_REF", "TLV431AIDBZR", 3),
    ):
        ana = _comp(
            0.0,
            0.0,
            4.9,
            3.9,
            [{"pin": str(i + 1), "net": f"SIG_{i}"} for i in range(npads)],
            pkg="SOIC-8" if npads == 8 else "SOT-23-5",
            mpn=ana_mpn,
        )
        assert classify_component_zone(ana_ref, ana) == "ANALOG_SENS", ana_mpn

