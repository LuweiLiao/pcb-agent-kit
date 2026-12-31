"""Generic unit tests for unified power-rail regex, async Boost topology, display/FET guards, and Boost decap pairing."""
from __future__ import annotations

from pcbtwin.checks import _geom, fab_dfm, net_audit
from pcbtwin.checks.placement_audit import (
    _collect_switching_topology,
    _collect_switching_topology_ex,
    audit_placement,
    classify_component_zone,
)
from pcbtwin.core import route_check


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.8,
    h: float = 0.8,
    *,
    layer: str = "TOP",
    th: bool = False,
    hole: float = 0.0,
) -> dict:
    layers = ["TOP", "BOT"] if th else [layer]
    return {
        "pin": pin,
        "net": net,
        "layers": layers,
        "th": th,
        "plated": True,
        "hole": hole,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "circle" if th else "rect",
        "w": w,
        "h": h,
        "lx": 0.0,
        "ly": 0.0,
        "lrot": 0.0,
    }


def _comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "QFN-16",
    comment: str = "",
    mpn: str = "",
    side: str = "TOP",
) -> dict:
    placed = []
    for i, spec in enumerate(pads):
        lx = float(spec.get("lx", 0.0))
        ly = float(spec.get("ly", 0.0))
        placed.append(
            _pad(
                str(spec.get("pin", i + 1)),
                str(spec.get("net", "")),
                cx + lx,
                cy + ly,
                float(spec.get("w", 0.6)),
                float(spec.get("h", 0.6)),
                layer=side,
                th=bool(spec.get("th", False)),
                hole=float(spec.get("hole", 0.0)),
            )
        )
    return {
        "pkg": pkg,
        "comment": comment,
        "mpn": mpn,
        "side": side,
        "x": cx,
        "y": cy,
        "rot": 0.0,
        "mirror": False,
        "vrot": 0.0,
        "aoutline": [
            [cx - w / 2.0, cy - h / 2.0],
            [cx + w / 2.0, cy - h / 2.0],
            [cx + w / 2.0, cy + h / 2.0],
            [cx - w / 2.0, cy + h / 2.0],
        ],
        "pads": placed,
    }


def _board(comps: dict, *, w: float = 90.0, h: float = 60.0, npth_holes: list | None = None) -> dict:
    hw, hh = w / 2.0, h / 2.0
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]],
        "cutouts": [],
        "keepouts": [],
        "npth_holes": list(npth_holes or []),
        "comps": comps,
        "tracks": [],
        "vias": [],
        "arcs": [],
        "regions": [],
    }


# ---------------------------------------------------------------------------
# 1. Unified single-source power-rail regex & elimination of '+' false positives
# ---------------------------------------------------------------------------


def test_unified_power_rail_regex_single_source() -> None:
    assert _geom.POWER_OR_GND_NET_RE is route_check.POWER_OR_GND_NET_RE
    assert fab_dfm._DEFAULT_POWER_GND_RE is route_check.POWER_OR_GND_NET_RE
    assert net_audit._POWER_NET_RE is route_check.POWER_OR_GND_NET_RE


def test_power_rail_positives_and_negatives() -> None:
    positives = (
        "B+",
        "BAT+",
        "VBAT+",
        "D3.3",
        "A3.3",
        "P5.0",
        "M1.8",
        "VIN+",
        "VLED_P+",
        "VOUT+",
        "VREF+",
        "AVDD_P+",
        "LDO_5V",
        "A1.9V",
        "A3.3V",
        "C_A3.3V",
        "C_D3.3V",
        "D1.9V",
        "D3.3V",
        "+5V",
        "VDD_IO",
        "VBUS",
        "VCAP1",
        "VREF",
        "VCC",
        "VSYS",
    )
    for net in positives:
        assert _geom.is_power_or_gnd_net(net) is True, net
        assert route_check.is_power(net) is True, net

    # Ground aliases with _ADC suffix must remain recognized as power/ground.
    assert _geom.is_power_or_gnd_net("AGND_ADC") is True
    assert route_check.is_power("AGND_ADC") is True

    # Comprehensive negative set covering typical differential/ADC/encoder/current '+' nets
    # and ADC_/control prefixes that must NEVER classify as power rails.
    negatives = (
        "D+",
        "USB+",
        "USBD+",
        "USB_D+",
        "CH340_D+",
        "HOST_USB+",
        "JTAG_USB_D+",
        "SOC_USB0+",
        "SOC_USB1+",
        "TYPEC_USB0+",
        "TYPEC_USB1+",
        "U2D+",
        "U2_D+",
        "LVDS_CLK+",
        "LVDS_D0+",
        "LVDS_D1+",
        "LVDS_D2+",
        "LVDS_D3+",
        "I_MIPI_CLK+",
        "I_MIPI_D0+",
        "I_MIPI_D1+",
        "MDI0+",
        "MDI1+",
        "MDI2+",
        "MDI3+",
        "MDI00+",
        "MDI01+",
        "MDI02+",
        "MDI03+",
        "MDI10+",
        "MDI11+",
        "MDI12+",
        "MDI13+",
        "PERX0+",
        "PERX1+",
        "PETX0+",
        "PETX1+",
        "SSRX0+",
        "SSRX1+",
        "SSTX0+",
        "SSTX1+",
        "U3RX+",
        "U3TX+",
        "U3TX0+",
        "U3TX1+",
        "REFCLK+",
        "REFCLK0+",
        "REFCLK1+",
        "REFCLK2+",
        "CLKIN+",
        "ENCODER_A+",
        "ENCODER_B+",
        "ENCODER_Z+",
        "ENCODE_CLK+",
        "ENCODE_DATA+",
        "IA+",
        "IB+",
        "IC+",
        "M_IU+",
        "M_IV+",
        "M_IW+",
        "AIN+",
        "I+",
        "I00+",
        "I01+",
        "I02+",
        "I03+",
        "I10+",
        "I11+",
        "I12+",
        "I13+",
        "DC_CURRENT+",
        "HSI0+",
        "HSI1+",
        "HSI2+",
        "HSO1+",
        "HSO2+",
        "RX0+",
        "RX1+",
        "RX2+",
        "TX0+",
        "TX1+",
        "TX2+",
        "ADC_VBAT1",
        "ADC_VBAT2",
        "ADC_VIN",
        "ADC_VOUT",
        "ADC_VREF",
        "AUX_12V_ADC",
        "AUX_5V_ADC",
        "+5_FB",
        "VBUS_DET",
        "VBUS_MON",
        "VBUS_MON_D",
        "VBUS_MON_U",
        "D3.3_EN",
        "BAT+_SENSE",
        "PE2",
        "SPI_CLK",
    )
    for net in negatives:
        assert _geom.is_power_or_gnd_net(net) is False, f"_geom flagged {net}"
        assert route_check.is_power(net) is False, f"route_check flagged {net}"


# ---------------------------------------------------------------------------
# 2. Asynchronous diode-rectified Boost topology
# ---------------------------------------------------------------------------


def test_async_boost_topology_positive_and_backward_compat() -> None:
    b = _board(
        {
            "L10": _comp(
                0.0,
                0.0,
                4.4,
                4.2,
                [{"pin": "1", "net": "D3.3", "lx": -1.5}, {"pin": "2", "net": "$SW1", "lx": 1.5}],
                pkg="IND-SMD_L4.4-W4.2",
                comment="10uH",
            ),
            "U10": _comp(
                6.0,
                0.0,
                3.0,
                2.8,
                [
                    {"pin": "1", "net": "$SW1", "lx": -1.0, "ly": -0.9},
                    {"pin": "2", "net": "DGND", "lx": -1.0, "ly": 0.0},
                    {"pin": "3", "net": "$FB1", "lx": -1.0, "ly": 0.9},
                    {"pin": "4", "net": "D3.3", "lx": 1.0, "ly": 0.9},
                    {"pin": "5", "net": "D3.3", "lx": 1.0, "ly": 0.0},
                    {"pin": "6", "net": "DGND", "lx": 1.0, "ly": -0.9},
                ],
                pkg="SOT23-6L",
                comment="STEPUP_IC",
            ),
            "D10": _comp(
                10.0,
                0.0,
                3.6,
                1.6,
                [{"pin": "1", "net": "$SW1", "lx": -1.2}, {"pin": "2", "net": "OUT_5V", "lx": 1.2}],
                pkg="SOD-123",
                comment="SCHOTTKY_DIODE",
            ),
        }
    )
    sw_nets3, topo_ics3, ind_pwr3 = _collect_switching_topology(b["comps"])
    sw_nets, topo_ics, ind_pwr, rectifiers = _collect_switching_topology_ex(b["comps"])
    assert (sw_nets3, topo_ics3, ind_pwr3) == (sw_nets, topo_ics, ind_pwr)
    assert "$SW1" in sw_nets
    assert "U10" in topo_ics
    assert ind_pwr["U10"] == {"D3.3"}
    assert rectifiers == {"OUT_5V": ["D10"]}

    rep = audit_placement(b)
    assert rep["zones"]["L10"] == "POWER_SW"
    assert rep["zones"]["U10"] == "POWER_SW"
    assert rep["zones"]["D10"] == "POWER_SW"


def test_async_boost_topology_rejects_led_gnd_diode_and_ldo() -> None:
    b = _board(
        {
            # LED on SW -> output rail must NOT promote as async Boost rectifier
            "L_LED": _comp(
                -20.0, 0.0, 2.0, 1.2, [{"pin": "1", "net": "D3.3"}, {"pin": "2", "net": "$SW_LED"}],
                pkg="IND-SMD", comment="10uH",
            ),
            "U_LED": _comp(
                -15.0, 0.0, 3.0, 2.8,
                [{"pin": "1", "net": "$SW_LED"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "D3.3"}, {"pin": "4", "net": "FB_A"}],
                pkg="SOT23-6L", comment="CTRL_A",
            ),
            "D_LED": _comp(
                -10.0, 0.0, 1.6, 0.8, [{"pin": "1", "net": "$SW_LED"}, {"pin": "2", "net": "OUT_5V"}],
                pkg="LED-SMD_0603", comment="GREEN_LED",
            ),
            # Diode returning to GND (no distinct output power rail) must NOT promote
            "L_GND": _comp(
                -20.0, 10.0, 2.0, 1.2, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "$SW_GND"}],
                pkg="IND-SMD", comment="10uH",
            ),
            "U_GND": _comp(
                -15.0, 10.0, 3.0, 2.8,
                [{"pin": "1", "net": "$SW_GND"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "3V3"}, {"pin": "4", "net": "FB_B"}],
                pkg="SOT23-6L", comment="CTRL_B",
            ),
            "D_GND": _comp(
                -10.0, 10.0, 3.6, 1.6, [{"pin": "1", "net": "$SW_GND"}, {"pin": "2", "net": "GND"}],
                pkg="SOD-123", comment="SCHOTTKY",
            ),
            # LDO IC with external diode must NOT promote
            "L_LDO": _comp(
                10.0, 0.0, 2.0, 1.2, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "$SW_LDO"}],
                pkg="IND-SMD", comment="10uH",
            ),
            "U_LDO": _comp(
                15.0, 0.0, 3.0, 2.8,
                [{"pin": "1", "net": "$SW_LDO"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "3V3"}, {"pin": "4", "net": "SIG_X"}],
                pkg="SOT-223", comment="LDO",
            ),
            "D_LDO": _comp(
                20.0, 0.0, 3.6, 1.6, [{"pin": "1", "net": "$SW_LDO"}, {"pin": "2", "net": "5V"}],
                pkg="SOD-123", comment="SCHOTTKY",
            ),
            # Ferrite bead labeled L* must NOT promote
            "L_FB": _comp(
                10.0, 10.0, 1.6, 0.8, [{"pin": "1", "net": "3V3"}, {"pin": "2", "net": "$SW_FB"}],
                pkg="L0603", mpn="BLM18PG121SN1",
            ),
            "U_FB": _comp(
                15.0, 10.0, 3.0, 2.8,
                [{"pin": "1", "net": "$SW_FB"}, {"pin": "2", "net": "GND"}, {"pin": "3", "net": "3V3"}],
                pkg="SOT23-6L", comment="CTRL_C",
            ),
            "D_FB": _comp(
                20.0, 10.0, 3.6, 1.6, [{"pin": "1", "net": "$SW_FB"}, {"pin": "2", "net": "5V"}],
                pkg="SOD-123", comment="SCHOTTKY",
            ),
        }
    )
    sw_nets, topo_ics, ind_pwr, rectifiers = _collect_switching_topology_ex(b["comps"])
    assert sw_nets == set()
    assert topo_ics == set()
    assert ind_pwr == {}
    assert rectifiers == {}


# ---------------------------------------------------------------------------
# 3. Display metadata regex CJK / digit / underscore boundaries
# ---------------------------------------------------------------------------


def test_display_meta_regex_boundaries() -> None:
    pads_8 = [{"pin": str(i + 1), "net": f"SIG{i}"} for i in range(8)]
    for ref, pkg, comment in (
        ("U20", "通用2.8触摸TFT", "2.8TFT"),
        ("DISP1", "焊接式_TFT_1.14_135X240_13PIN", "TFT_1.14"),
        ("U21", "2.8寸TFT触摸显示液晶模块", ""),
        ("U22", "0.96OLED_4P", ""),
        ("U23", "IPS_LCD_240", ""),
    ):
        comp = _comp(0.0, 0.0, 20.0, 10.0, pads_8, pkg=pkg, comment=comment)
        assert classify_component_zone(ref, comp) == "HMI_DISPLAY", (ref, pkg)

    for ref, pkg, comment in (
        ("U30", "QFN-32", "MYTFTCTRL"),
        ("U31", "SOIC-8", "ALCDRV_IC"),
        ("U32", "QFN-16", "SOLED_SENSOR"),
    ):
        comp = _comp(0.0, 0.0, 5.0, 5.0, pads_8, pkg=pkg, comment=comment)
        assert classify_component_zone(ref, comp) != "HMI_DISPLAY", (ref, pkg, comment)


# ---------------------------------------------------------------------------
# 4. U*-numbered small-signal SOT-23 MOSFET exemption
# ---------------------------------------------------------------------------


def test_u_small_signal_sot23_mosfet_exempted_from_power_sw() -> None:
    b = _board(
        {
            "U_FET": _comp(
                0.0,
                0.0,
                2.9,
                2.4,
                [
                    {"pin": "1", "net": "GND", "lx": -0.95, "ly": -0.9},
                    {"pin": "2", "net": "SIG_G", "lx": 0.95, "ly": -0.9},
                    {"pin": "3", "net": "SIG_D", "lx": 0.0, "ly": 0.9},
                ],
                pkg="SOT23-3L",
                comment="AO3404A",
            ),
            "U_SW": _comp(
                25.0,
                0.0,
                3.0,
                2.8,
                [
                    {"pin": "1", "net": "$SW_NODE", "lx": -1.0, "ly": -0.9},
                    {"pin": "2", "net": "GND", "lx": -1.0, "ly": 0.0},
                    {"pin": "3", "net": "FB_NODE", "lx": -1.0, "ly": 0.9},
                    {"pin": "4", "net": "3V3", "lx": 1.0, "ly": 0.9},
                    {"pin": "5", "net": "3V3", "lx": 1.0, "ly": 0.0},
                    {"pin": "6", "net": "GND", "lx": 1.0, "ly": -0.9},
                ],
                pkg="SOT23-6L",
                comment="BOOST_IC",
            ),
            "U_SW_PIN": _comp(
                -20.0,
                0.0,
                2.9,
                2.4,
                [
                    {"pin": "1", "net": "GND"},
                    {"pin": "2", "net": "SW_OUT"},
                    {"pin": "3", "net": "VIN"},
                ],
                pkg="SOT23-3L",
                comment="AO3404A",
            ),
            "U_SMPS3": _comp(
                -20.0,
                10.0,
                2.9,
                2.4,
                [
                    {"pin": "1", "net": "GND"},
                    {"pin": "2", "net": "CTRL_X"},
                    {"pin": "3", "net": "OUT_X"},
                ],
                pkg="SOT23-3L",
                comment="BUCK_CTRL",
            ),
            "U_MCU": _comp(
                0.0,
                -15.0,
                10.0,
                10.0,
                [
                    {"pin": str(i + 1), "net": "OSC_IN" if i == 0 else ("OSC_OUT" if i == 1 else f"IO{i}")}
                    for i in range(16)
                ],
                pkg="LQFP-16",
            ),
            "Y1": _comp(
                0.0,
                -5.0,
                3.2,
                2.5,
                [{"pin": "1", "net": "OSC_IN", "lx": -1.0}, {"pin": "2", "net": "OSC_OUT", "lx": 1.0}],
                pkg="XTAL-3225",
            ),
        }
    )
    rep = audit_placement(b)
    assert rep["zones"]["U_FET"] == "PASSIVE"
    assert rep["zones"]["U_SW"] == "POWER_SW"
    assert rep["zones"]["U_SW_PIN"] == "POWER_SW"
    assert rep["zones"]["U_SMPS3"] == "POWER_SW"
    # Clock distance must reflect the real POWER_SW parts (~18-24 mm), not U_FET (~2.6 mm).
    assert rep["engineering"]["clock_details"][0]["power_sw_dist_mm"] > 10.0


# ---------------------------------------------------------------------------
# 5a. Display mounting-hole envelope TH intrusion detection
# ---------------------------------------------------------------------------


def test_display_envelope_th_intrusion_positive_and_negative() -> None:
    disp_holes = [
        {"ref": "DISP_MOD", "x": -20.0, "y": -15.0, "r": 0.75, "dia": 1.5, "kind": "npth_hole"},
        {"ref": "DISP_MOD", "x": -20.0, "y": 15.0, "r": 0.75, "dia": 1.5, "kind": "npth_hole"},
        {"ref": "DISP_MOD", "x": 20.0, "y": 15.0, "r": 0.75, "dia": 1.5, "kind": "npth_hole"},
    ]
    disp_comp = _comp(
        0.0,
        0.0,
        36.0,
        14.0,
        [{"pin": str(i + 1), "net": f"LCD_S{i}"} for i in range(12)],
        pkg="通用2.8触摸TFT",
        comment="2.8TFT",
        side="TOP",
    )
    th_inside = _comp(
        -10.0,
        10.0,
        10.0,
        2.5,
        [{"pin": str(i + 1), "net": f"SWD_{i}", "lx": -3.8 + i * 2.54, "th": True, "hole": 1.0} for i in range(4)],
        pkg="HDR-TH_4P",
        side="BOT",
    )
    smd_inside = _comp(
        5.0,
        5.0,
        2.0,
        1.2,
        [{"pin": "1", "net": "S1", "lx": -0.6}, {"pin": "2", "net": "S2", "lx": 0.6}],
        pkg="R0603",
        side="BOT",
    )
    th_outside = _comp(
        -30.0,
        0.0,
        2.5,
        10.0,
        [{"pin": str(i + 1), "net": f"EXT_{i}", "ly": -3.8 + i * 2.54, "th": True, "hole": 1.0} for i in range(4)],
        pkg="HDR-TH_4P",
        side="TOP",
    )

    rep_bad = audit_placement(
        _board({"DISP_MOD": disp_comp, "J_IN": th_inside, "R_OK": smd_inside, "J_OUT": th_outside}, npth_holes=disp_holes)
    )
    th_int = rep_bad["engineering"]["display_envelopes"]["th_intrusions"]
    assert len(th_int) == 1
    assert th_int[0]["display_ref"] == "DISP_MOD"
    assert th_int[0]["intruder_ref"] == "J_IN"
    assert th_int[0]["pin_count"] == 4
    findings = [f for f in rep_bad["findings"] if f["category"] == "DISPLAY_ENVELOPE_TH_INTRUSION"]
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"

    # Clean board (no TH header inside envelope) + insufficient holes (2 holes) must emit 0.
    rep_ok = audit_placement(
        _board({"DISP_MOD": disp_comp, "R_OK": smd_inside, "J_OUT": th_outside}, npth_holes=disp_holes)
    )
    assert rep_ok["engineering"]["display_envelopes"]["th_intrusion_count"] == 0
    assert not [f for f in rep_ok["findings"] if f["category"] == "DISPLAY_ENVELOPE_TH_INTRUSION"]
    assert rep_ok["score_100"] - rep_bad["score_100"] == 8.0

    rep_2h = audit_placement(
        _board({"DISP_MOD": disp_comp, "J_IN": th_inside}, npth_holes=disp_holes[:2])
    )
    assert rep_2h["engineering"]["display_envelopes"]["th_intrusion_count"] == 0


# ---------------------------------------------------------------------------
# 5b. Async Boost rectifier output capacitor pairing
# ---------------------------------------------------------------------------


def _make_boost_cap_board(cap_x: float, cap_y: float) -> dict:
    return _board(
        {
            "L10": _comp(
                -24.0, 0.0, 4.4, 4.2,
                [{"pin": "1", "net": "D3.3", "lx": -1.5}, {"pin": "2", "net": "$SW_B", "lx": 1.5}],
                pkg="IND-SMD_L4.4-W4.2", comment="10uH",
            ),
            "U10": _comp(
                -20.0, -5.0, 3.0, 2.8,
                [
                    {"pin": "1", "net": "$SW_B", "lx": -1.0, "ly": -0.9},
                    {"pin": "2", "net": "DGND", "lx": -1.0, "ly": 0.0},
                    {"pin": "3", "net": "$FB_B", "lx": -1.0, "ly": 0.9},
                    {"pin": "4", "net": "D3.3", "lx": 1.0, "ly": 0.9},
                ],
                pkg="SOT23-6L", comment="BOOST_DRV",
            ),
            "D10": _comp(
                -16.0, 0.0, 3.6, 1.6,
                [{"pin": "1", "net": "$SW_B", "lx": -1.2}, {"pin": "2", "net": "BOOST_5V", "lx": 1.2}],
                pkg="SOD-123", comment="SCHOTTKY",
            ),
            "U_LDO": _comp(
                22.0, 0.0, 4.0, 4.0,
                [
                    {"pin": "1", "net": "BOOST_5V", "lx": -1.5},
                    {"pin": "2", "net": "DGND", "lx": 0.0},
                    {"pin": "3", "net": "D3.3", "lx": 1.5},
                    {"pin": "4", "net": "EN_LDO", "lx": 1.5, "ly": 1.0},
                ],
                pkg="QFN-16", comment="LDO_5TO3",
            ),
            "C_OUT": _comp(
                cap_x, cap_y, 3.2, 1.6,
                [{"pin": "1", "net": "BOOST_5V", "lx": -1.0}, {"pin": "2", "net": "DGND", "lx": 1.0}],
                pkg="C1206", comment="10uF",
            ),
        },
        w=80.0,
        h=40.0,
    )


def test_async_boost_output_cap_pairs_to_rectifier_diode() -> None:
    # Cap 6.0 mm from D10.2 (-14.8, 0.0) and ~30.3 mm from U_LDO.1 (20.5, 0.0) -> PASS
    rep_good = audit_placement(_make_boost_cap_board(-7.8, 0.0))
    assert not [v for v in rep_good["engineering"]["decap_violations"] if v["ref"] == "C_OUT"]

    # Cap far from D10.2 (~22.8 mm) and far from U_LDO.1 (~13.5 mm) -> FAIL with rectifier metrics
    rep_bad = audit_placement(_make_boost_cap_board(8.0, 0.0))
    viols = [v for v in rep_bad["engineering"]["decap_violations"] if v["ref"] == "C_OUT"]
    assert len(viols) == 1
    assert viols[0]["nearest_rectifier"] == "D10"
    assert viols[0]["nearest_rectifier_dist_mm"] > 8.0
