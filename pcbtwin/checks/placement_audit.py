"""EDA-agnostic, zero-trust PCB placement auditor and side-by-side comparison renderer.

Provides strictly read-only geometric auditing and headless PNG visualization across
four quantitative dimensions (with zero auto-placement or auto-routing mutation):

1. **Hard Mechanical Zero-Collision (``mechanical``)**:
   same-side 2D courtyard/body overlaps, optional 3D body overlaps (via ``body_3d``),
   out-of-board protrusions (distinguishing intentional edge-connector overhang as
   ``info``), mounting-hole / NPTH screw-head keepout intrusions, and component
   keepout / internal cutout intrusions.
2. **Routability Metrics (``routability``)**:
   category-weighted HPWL (``diff_pair``, ``clock``, ``analog``, ``power``, ``signal``;
   global GND planes tracked separately), Prim-MST ratsnest crossing count via Shapely
   ``STRtree``, per-side occupancy density, and tight rework spacing gaps.
3. **Hardware Engineering Partitioning (``engineering``)**:
   connector edge alignment and exit-corridor blocking, decoupling capacitor proximity
   to paired IC power pins, crystal/clock proximity to paired IC / edge / switching
   power, RF/analog-to-switching-power isolation, and power-chain flow monotonicity.
4. **Reference Delta Comparison (``vs_reference``)**:
   optional side-by-side metric ratios and deltas against a human reference board.

All coordinates follow canonical ``pcbtwin`` ``board.json`` conventions (mm, +Y up).
"""
from __future__ import annotations

import collections
import math
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    _transform_pad_poly,
    effective_pad_geoms,
    is_power_or_gnd_net,
    resolve_comp_pose,
    transform_local_points,
)
from pcbtwin.checks.body_3d import (
    _normalize_body_entry,
    check_body_collisions,
    is_component_dnp,
    transform_body_to_board,
)
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs
from pcbtwin.core.route_check import is_gnd_plane_net

# Functional zone palette for dark-slate engineering rendering (hex RGB)
ZONE_PALETTE: dict[str, str] = {
    "CONNECTOR": "#38BDF8",
    "POWER_SW": "#F97316",
    "MCU_DIG": "#818CF8",
    "ANALOG_SENS": "#2DD4BF",
    "RF": "#E879F9",
    "CLOCK": "#FACC15",
    "DECAP": "#4ADE80",
    "MOUNTING": "#94A3B8",
    "PASSIVE": "#CBD5E1",
}

ZONE_ORDER: tuple[str, ...] = (
    "CONNECTOR",
    "POWER_SW",
    "MCU_DIG",
    "ANALOG_SENS",
    "RF",
    "CLOCK",
    "DECAP",
    "MOUNTING",
    "PASSIVE",
)

HPWL_WEIGHTS: dict[str, float] = {
    "diff_pair": 2.5,
    "clock": 2.5,
    "analog": 2.0,
    "power": 1.5,
    "signal": 1.0,
}

# Component reference & metadata regexes
_REF_PREFIX_RE = re.compile(r"^([A-Za-z]+)")
_MOUNTING_REF_RE = re.compile(r"^(?:MH|MTG|SCREW|HOLE|NPTH|M[2-6])(?:\d|_|$)", re.IGNORECASE)
_H_MOUNTING_REF_RE = re.compile(r"^H\d+$", re.IGNORECASE)
_MOUNTING_PKG_RE = re.compile(r"(?:MOUNT|MHOLE|SCREW|STANDOFF|NPTH|HOLE_M[2-6]|^M[2-6](?:$|[_-]))", re.IGNORECASE)

_ENCLOSURE_SHIELD_REF_RE = re.compile(r"^(?:SH|SHD|SHIELD|HS|HEATSINK)(?:\d|_|$)", re.IGNORECASE)
_ENCLOSURE_SHIELD_PKG_RE = re.compile(r"(?:SHIELD|RF.?CAN|HEATSINK|HEAT.?SINK)", re.IGNORECASE)
_TP_FID_REF_RE = re.compile(r"^(?:TP|FID|MARK|MK)(?:\d|_|$)", re.IGNORECASE)
_TP_FID_PKG_RE = re.compile(r"(?:TEST.?POINT|FIDUCIAL)", re.IGNORECASE)

_CONNECTOR_REF_RE = re.compile(
    r"^(?:J|CN|CON|CONN|USB|HDMI|RJ|SMA|BT|BTN|KEY|SW|TYPEC|FPC|FFC|SD|TF|SIM)(?:\d|_|$)|^P(?:\d|_|$)",
    re.IGNORECASE,
)
_CONNECTOR_PKG_RE = re.compile(
    r"(?:CONN|HDR|HEADER|USB|TYPE.?C|HDMI|RJ45|RJ11|SMA|BNC|FPC|FFC|TERMINAL|"
    r"SOCKET|PLUG|JACK|XT30|XT60|JST|GH1\.25|SH1\.0|PH2\.0|XH2\.54|PIN.?HDR|"
    r"SWITCH|TACT|PUSH.?BTN|KEY_|BATTERY|BAT.?HOLD|SD.?CARD|SIM.?CARD|EDGE.?CONN)",
    re.IGNORECASE,
)
_CLOCK_REF_RE = re.compile(r"^(?:Y|XTAL|OSC)(?:\d|_|$)|^X(?:\d|_|$)", re.IGNORECASE)
_CLOCK_META_RE = re.compile(r"(?:XTAL|CRYSTAL|OSCILLATOR|TCXO|VCXO|RESONATOR|MEMS.?OSC|\bOSC\b)", re.IGNORECASE)
_CLOCK_NET_RE = re.compile(
    r"(?:^|[_-])(?:OSC|XTAL|CLK|SCLK|BCLK|MCLK|LRCLK|PCLK|HCLK|SYSCLK|REFCLK|SWCLK|TCK|HSE|LSE)(?:$|[-_\d])",
    re.IGNORECASE,
)

_RF_REF_RE = re.compile(r"^(?:ANT|RF|BAL|FL)(?:\d|_|$)", re.IGNORECASE)
_RF_META_RE = re.compile(
    r"(?:ANTENNA|\bANT\b|BALUN|\bLNA\b|SUBGHZ|WIFI|WI-FI|\bBLE\b|LORA|ZIGBEE|"
    r"ESP32|NRF5\d|SX12\d\d|CC11\d\d|CC26\d\d|RF.?MOD|GPS|GNSS|UWB|2\.4G|5\.8G)",
    re.IGNORECASE,
)
_RF_NET_RE = re.compile(
    r"(?:^|[_-])(?:RF|ANT|LNA|WIFI|SUBGHZ|BLE|LORA|ZIGBEE|BT)(?:$|[-_\d])",
    re.IGNORECASE,
)

_CTRL_SUFFIX_RE = re.compile(
    r"(?:^|[_-])(?:EN|DIS|DET|MON|SEL|RST|RESET|CTRL|CTL|SENSE|SNS|FAULT|FLT|FLAG|"
    r"PG|OK|STAT|STATUS|SHDN|ON|OFF|INT|NINT|IRQ|RDY|ALERT|LED|MODE|CFG|TX|RX)(?:$|[_-])",
    re.IGNORECASE,
)

_POWER_SW_NET_RE = re.compile(
    r"(?:^|[_-])(?:SW|LX|PHASE|PH|BST|BOOT|VSW|GATE|DRV|PWMH|PWML|HDRV|LDRV|BUCK|BOOST)(?:$|[-_\d])",
    re.IGNORECASE,
)
_POWER_RAIL_INPUT_NET_RE = re.compile(
    r"(?:^|[_-])(?:VIN|VBUS|VBAT|VPWR|DCBUS|AC|HV|V_IN|VSYS)(?:$|[-_\d])",
    re.IGNORECASE,
)
_POWER_IC_META_RE = re.compile(
    r"(?:BUCK|BOOST|SMPS|PMIC|DCDC|DC.?DC|SWITCHER|TPS5\d|TPS6\d|LM25|LM26|MP15|MP23|"
    r"SY8\d|XL4\d|MT36|RT8\d|SCT2\d|IP23|IP53|BQ2\d|DRV8\d|MOSFET|IRF\d|AO34|SI23|"
    r"GATE.?DRV|HALF.?BRIDGE|H.?BRIDGE|RECTIF)",
    re.IGNORECASE,
)
_SMALL_SIGNAL_FET_PKG_RE = re.compile(
    r"(?:SOT-?23|SOT-?323|SOT-?363|SOT-?523|SOT-?563|SOT-?666|SC-?70|SC-?89|"
    r"DFN1006|DFN1010|DFN1212|DFN1616|WDFN-?6)",
    re.IGNORECASE,
)
_POWER_FET_META_RE = re.compile(
    r"(?:IRF\d|AO34|SI23|BSC\d|NVMFS|TO-?220|TO-?252|TO-?263|DPAK|D2PAK|"
    r"DFN5X6|PDFN|SO-?8|SOP-?8|POWER.?MOS|HALF.?BRIDGE|H.?BRIDGE|SMPS|BUCK|BOOST)",
    re.IGNORECASE,
)
_LDO_META_RE = re.compile(
    r"(?:\bLDO\b|AMS1117|LM1117|NCP1117|ME6211|ME6206|RT9013|AP2112|TPS7\d|MIC52|XC62|SPX3819)",
    re.IGNORECASE,
)
_REGULATOR_REF_RE = re.compile(r"^(?:LDO|REG|VR|VREG|PMIC)(?:\d|_|$)", re.IGNORECASE)
_RECESSED_CONN_META_RE = re.compile(
    r"(?:沉板|RECESSED|MID.?MOUNT|SHIELD|METAL.?SHELL|TYPE.?C|USB|HDMI|RJ45|RJ11|SD.?CARD|SIM.?CARD|FPC)",
    re.IGNORECASE,
)
_FASTENER_METRIC_RE = re.compile(
    r"(?<![A-Za-z0-9])M(1\.2|1\.4|1\.6|2(?:\.0)?|2\.5|3(?:\.0)?|3\.5|4(?:\.0)?|5(?:\.0)?|6(?:\.0)?)(?![0-9.])",
    re.IGNORECASE,
)
_FASTENER_HEAD_MM: dict[str, float] = {
    "1.2": 2.4,
    "1.4": 2.7,
    "1.6": 3.0,
    "2": 3.8,
    "2.0": 3.8,
    "2.5": 4.7,
    "3": 5.5,
    "3.0": 5.5,
    "3.5": 6.2,
    "4": 7.0,
    "4.0": 7.0,
    "5": 8.5,
    "5.0": 8.5,
    "6": 10.0,
    "6.0": 10.0,
}
_TP_PIN_RE = re.compile(r"^(?:TP|TEST)(?:\d|_|$)", re.IGNORECASE)
_POWER_DIODE_META_RE = re.compile(
    r"(?:SCHOTTKY|SS14|SS24|SS34|SS54|B340|B540|MBR|1N58\d\d|SR[1235]\d\d|SMBJ|SMAJ|RECTIF)",
    re.IGNORECASE,
)
_LED_REF_RE = re.compile(r"^LED(?:\d|_|$)", re.IGNORECASE)
_INDUCTOR_REF_RE = re.compile(r"^L(?:\d|_|$)", re.IGNORECASE)
_MOSFET_REF_RE = re.compile(r"^Q(?:\d|_|$)", re.IGNORECASE)
_DIODE_REF_RE = re.compile(r"^D(?:\d|_|$)", re.IGNORECASE)
_CAP_REF_RE = re.compile(r"^(?:C|EC|CP|CT)(?:\d|_|$)", re.IGNORECASE)
_IC_REF_RE = re.compile(r"^(?:U|IC)(?:\d|_|$)", re.IGNORECASE)
_PASSIVE_REF_RE = re.compile(r"^(?:R|RN|C|EC|CP|CT|FB|LED|TP|FID|MK|J|CN|P)(?:\d|_|$)", re.IGNORECASE)

_ANALOG_META_RE = re.compile(
    r"(?:INA\d|OPA\d|ADS\d|AMC\d|AD\d{3,4}|LM358|LM324|MCP60|TLV\d{3}|OP.?AMP|"
    r"VREF|REF\d{2,4}|\bADC\b|\bDAC\b|HALL|IMU|GYRO|ACCEL|BMP\d|BME\d|SHT\d|"
    r"TMP\d|MIC|MEMS.?MIC|AUDIO|CODEC|PCM\d|WM89|ES83|TAS5|CURRENT.?SENSE)",
    re.IGNORECASE,
)
_ANALOG_NET_RE = re.compile(
    r"(?:^|[_-])(?:ADC|AIN|DAC|AOUT|VREF|AGND|AVSS|AVDD|MIC|AUDIO|SENSE|SNS|ISNS|VSNS|CSA|NTC)(?:$|[-_\d])",
    re.IGNORECASE,
)
_NC_NET_RE = re.compile(r"^(?:NC|NO_?CONNECT|UNCONNECTED|UNUSED)$", re.IGNORECASE)
_PWR_INPUT_HIGH_RE = re.compile(
    r"(?:^|[_+-])(?:VIN|VBUS|VBAT|VPWR|DCBUS|AC|HV|V_IN|PWR|12V|24V|19V|15V|9V|5V|48V|36V)(?:$|[-_\d])",
    re.IGNORECASE,
)
_ANALOG_HPWL_NET_RE = re.compile(
    r"(?:^|[_-])(?:ADC|AIN|DAC|AOUT|VREF|MIC|AUDIO|SENSE|SNS|ISNS|VSNS|NTC|TEMP|RF|ANT|LNA)(?:$|[-_\d])",
    re.IGNORECASE,
)


def _r4(val: float) -> float:
    return round(float(val), 4)


def _hex_to_rgb(hx: str) -> tuple[int, int, int]:
    s = hx.lstrip("#")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _hex_to_rgba(hx: str, alpha: int) -> tuple[int, int, int, int]:
    r, g, b = _hex_to_rgb(hx)
    return (r, g, b, max(0, min(255, int(alpha))))


def _board_comps(board: dict[str, Any]) -> dict[str, dict[str, Any]]:
    comps = board.get("comps")
    if isinstance(comps, dict):
        return comps
    alt = board.get("components")
    if isinstance(alt, dict):
        return alt
    return {}


def _poly_from_spec(spec: Any) -> Polygon | None:
    """Parse a polygon point ring (or dict with ``pts``/``poly``) into a valid Shapely Polygon."""
    if isinstance(spec, dict):
        pts_raw = spec.get("poly") or spec.get("pts") or spec.get("outline") or []
    else:
        pts_raw = spec or []
    if not isinstance(pts_raw, (list, tuple)) or len(pts_raw) < 3:
        return None
    ring: list[tuple[float, float]] = []
    for pt in pts_raw:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return None
        try:
            ring.append((float(pt[0]), float(pt[1])))
        except (TypeError, ValueError):
            return None
    try:
        poly = Polygon(ring)
        if not poly.is_valid:
            poly = poly.buffer(0)
    except Exception:
        return None
    if poly.is_empty or float(poly.area) <= 1e-6:
        return None
    return poly


def _comp_meta_text(comp: dict[str, Any]) -> str:
    """Join searchable package/value/comment/mpn metadata for zone classification."""
    parts = [
        str(comp.get("pkg") or ""),
        str(comp.get("val") or ""),
        str(comp.get("comment") or ""),
        str(comp.get("mpn") or ""),
        str(comp.get("description") or ""),
    ]
    return " ".join(p for p in parts if p).strip()


def _max_pad_drill(comp: dict[str, Any]) -> float:
    best = 0.0
    for pad in comp.get("pads") or []:
        try:
            best = max(best, float(pad.get("hole", 0.0) or 0.0))
        except (TypeError, ValueError):
            continue
    return best


def _is_enclosure_shield(ref: str, comp: dict[str, Any]) -> bool:
    meta = _comp_meta_text(comp)
    return bool(_ENCLOSURE_SHIELD_REF_RE.match(ref) or _ENCLOSURE_SHIELD_PKG_RE.search(meta))


def _is_testpoint_or_fid(ref: str, comp: dict[str, Any]) -> bool:
    meta = _comp_meta_text(comp)
    return bool(_TP_FID_REF_RE.match(ref) or _TP_FID_PKG_RE.search(meta))


def _is_intentional_nested(
    ref_a: str,
    comp_a: dict[str, Any],
    poly_a: Any,
    ref_b: str,
    comp_b: dict[str, Any],
    poly_b: Any,
    inter_area: float,
) -> bool:
    """Return True for intentional nested shield-can, heatsink, or testpoint overlaps."""
    area_a = float(poly_a.area)
    area_b = float(poly_b.area)
    min_area = min(area_a, area_b)
    if min_area <= 1e-6:
        return True
    sh_a = _is_enclosure_shield(ref_a, comp_a)
    sh_b = _is_enclosure_shield(ref_b, comp_b)
    tp_a = _is_testpoint_or_fid(ref_a, comp_a)
    tp_b = _is_testpoint_or_fid(ref_b, comp_b)
    if sh_a or sh_b:
        if sh_a and not sh_b and area_a >= area_b and (inter_area / area_b) >= 0.50:
            return True
        if sh_b and not sh_a and area_b >= area_a and (inter_area / area_a) >= 0.50:
            return True
        if sh_a and sh_b:
            return False
    if (tp_a or tp_b) and (inter_area / min_area) >= 0.80:
        return True
    return False


def classify_component_zone(
    ref: str,
    comp: dict[str, Any],
    net_roles: dict[str, str] | None = None,
) -> str:
    """Classify a component into one of the canonical functional placement zones.

    Zones: ``CONNECTOR``, ``MOUNTING``, ``CLOCK``, ``RF``, ``POWER_SW``,
    ``ANALOG_SENS``, ``DECAP``, ``MCU_DIG``, ``PASSIVE``.
    """
    sref = str(ref or "").strip()
    pads = comp.get("pads") or []
    n_pads = len(pads)
    nets = [str(p.get("net") or "").strip() for p in pads if str(p.get("net") or "").strip()]
    net_set = set(nets)
    pkg = str(comp.get("pkg") or "")
    meta = _comp_meta_text(comp)
    max_drill = _max_pad_drill(comp)
    roles = net_roles or {}

    def _has_role(target: str) -> bool:
        return any(str(roles.get(n, "")).lower() == target for n in net_set)

    # 1. MOUNTING (check before generic prefixes so MH1/H1/M3 with large holes classify cleanly)
    if _MOUNTING_REF_RE.match(sref) and (max_drill >= 2.0 or n_pads <= 2):
        return "MOUNTING"
    if _H_MOUNTING_REF_RE.match(sref) and (max_drill >= 2.0 or n_pads <= 1):
        return "MOUNTING"
    if _MOUNTING_PKG_RE.search(pkg) and (max_drill >= 2.0 or n_pads <= 1):
        return "MOUNTING"
    if n_pads <= 1 and max_drill >= 2.0 and not _CONNECTOR_REF_RE.match(sref):
        return "MOUNTING"

    # 2. CONNECTOR (including edge-mounted connectors, switches, battery holders, SMA)
    if _CONNECTOR_REF_RE.match(sref) or _CONNECTOR_PKG_RE.search(pkg):
        return "CONNECTOR"
    # Note: pure PCB antennas named ANT* are classified under RF below unless tagged connector above

    # 3. CLOCK
    if _CLOCK_REF_RE.match(sref) or _CLOCK_META_RE.search(meta):
        return "CLOCK"
    if (
        (2 <= n_pads <= 6)
        and not _PASSIVE_REF_RE.match(sref)
        and not _INDUCTOR_REF_RE.match(sref)
        and not _DIODE_REF_RE.match(sref)
        and not _MOSFET_REF_RE.match(sref)
        and (_has_role("clock") or any(_CLOCK_NET_RE.search(n) for n in net_set))
    ):
        return "CLOCK"

    # 4. RF
    if _RF_REF_RE.match(sref) or _RF_META_RE.search(meta):
        return "RF"
    rf_sig_nets = [
        n
        for n in net_set
        if not is_power_or_gnd_net(n)
        and not _CTRL_SUFFIX_RE.search(n)
        and (roles.get(n, "").lower() == "rf" or _RF_NET_RE.search(n))
    ]
    if rf_sig_nets and (
        _IC_REF_RE.match(sref)
        or (n_pads <= 6 and not _CAP_REF_RE.match(sref) and not re.match(r"^R\d", sref, re.IGNORECASE))
    ):
        if not (_IC_REF_RE.match(sref) and n_pads >= 40 and not _RF_META_RE.search(meta)):
            return "RF"

    # 5. POWER_SW (switching inductors, MOSFETs, buck/boost/PMIC ICs, power diodes)
    has_sw_net = _has_role("power_sw") or any(
        _POWER_SW_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
    )
    has_pwr_in_net = any(
        _POWER_RAIL_INPUT_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
    )
    if _INDUCTOR_REF_RE.match(sref) and not _LED_REF_RE.match(sref):
        if has_sw_net or any(is_power_or_gnd_net(n) for n in net_set):
            return "POWER_SW"
    if _MOSFET_REF_RE.match(sref):
        # Tiny small-signal/CC-switch MOSFETs (SOT-23/SOT-363/SOT-563/SC-70) without
        # switching-node or power-input nets should NOT be misclassified as noisy SMPS switchers.
        is_small_pkg = bool(_SMALL_SIGNAL_FET_PKG_RE.search(pkg))
        if has_sw_net or has_pwr_in_net:
            return "POWER_SW"
        if not is_small_pkg and (_POWER_FET_META_RE.search(meta) or not pkg):
            return "POWER_SW"
        if not is_small_pkg and n_pads >= 4 and not any(
            tok in pkg.upper() for tok in ("SOT", "SC70", "SC-70", "DFN1", "DFN2")
        ):
            return "POWER_SW"
        return "PASSIVE"
    if _IC_REF_RE.match(sref):
        if _POWER_IC_META_RE.search(meta):
            return "POWER_SW"
        if has_sw_net and n_pads < 32:
            return "POWER_SW"
        if has_pwr_in_net and n_pads <= 16 and not _ANALOG_META_RE.search(meta) and not _LDO_META_RE.search(meta):
            return "POWER_SW"
    if _DIODE_REF_RE.match(sref) and not _LED_REF_RE.match(sref):
        if _POWER_DIODE_META_RE.search(meta) or has_sw_net:
            return "POWER_SW"
        if n_pads == 2 and any(_POWER_RAIL_INPUT_NET_RE.search(n) for n in net_set):
            return "POWER_SW"

    # 6. ANALOG_SENS
    if _IC_REF_RE.match(sref):
        if _ANALOG_META_RE.search(meta):
            return "ANALOG_SENS"
        has_analog_net = _has_role("analog") or any(
            _ANALOG_NET_RE.search(n) and not _CTRL_SUFFIX_RE.search(n) for n in net_set
        )
        if has_analog_net and n_pads < 32 and not _LDO_META_RE.search(meta):
            return "ANALOG_SENS"
    elif re.match(r"^(?:MIC|SEN|SNS|OPA|INA|ADS|AMC)(?:\d|_|$)", sref, re.IGNORECASE):
        return "ANALOG_SENS"
    elif _ANALOG_META_RE.search(meta) and not _CAP_REF_RE.match(sref) and not re.match(r"^R\d", sref, re.IGNORECASE):
        return "ANALOG_SENS"

    # 7. DECAP (2-pin C* bridging one GND net and one non-GND power rail)
    if _CAP_REF_RE.match(sref) and n_pads == 2:
        gnd_nets = [n for n in net_set if roles.get(n, "").lower() == "gnd" or is_gnd_plane_net(n)]
        pwr_nets = [
            n
            for n in net_set
            if n not in gnd_nets
            and (roles.get(n, "").lower() == "power" or (is_power_or_gnd_net(n) and not is_gnd_plane_net(n)))
        ]
        if len(net_set) == 2 and gnd_nets and pwr_nets:
            return "DECAP"

    # 8. MCU_DIG (multi-pin U* ICs >= 8 pins not already classified)
    if _IC_REF_RE.match(sref) and n_pads >= 8:
        return "MCU_DIG"

    # 9. PASSIVE (remaining R/C/FB/D/LED/TP and small auxiliary parts)
    return "PASSIVE"


def _compute_comp_body_poly(
    comp: dict[str, Any],
    ov: dict[str, Any] | None,
    comp_pads: list[dict[str, Any]],
) -> tuple[Polygon, tuple[float, float], str]:
    """Compute effective 2D courtyard/body Polygon in board coordinates.

    Priority: transformed ``aoutline`` -> transformed local ``outline`` ->
    union/convex-hull/bbox of effective pads -> minimal fallback box around ``(cx, cy)``.
    """
    cx, cy, _rot, mir, _vrot = resolve_comp_pose(comp, ov)
    side = "BOT" if mir else "TOP"

    aout = comp.get("aoutline")
    if isinstance(aout, (list, tuple)) and len(aout) >= 3:
        try:
            pts = _transform_pad_poly(list(aout), comp, ov) if ov is not None else [(float(p[0]), float(p[1])) for p in aout]
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and float(poly.area) > 1e-6:
                return poly, (cx, cy), side
        except (TypeError, ValueError, IndexError):
            pass

    loc_out = comp.get("outline")
    if isinstance(loc_out, (list, tuple)) and len(loc_out) >= 3:
        try:
            raw_loc = [(float(p[0]), float(p[1])) for p in loc_out]
            pts = transform_local_points(comp, raw_loc, placement=ov)
            poly = Polygon(pts)
            if not poly.is_valid:
                poly = poly.buffer(0)
            if not poly.is_empty and float(poly.area) > 1e-6:
                return poly, (cx, cy), side
        except (TypeError, ValueError, IndexError):
            pass

    pad_geoms = [p["g"] for p in comp_pads if p.get("g") is not None and not p["g"].is_empty]
    if pad_geoms:
        try:
            merged = unary_union(pad_geoms)
            hull = merged.convex_hull
            if isinstance(hull, Polygon) and not hull.is_empty and float(hull.area) > 1e-6:
                return hull, (cx, cy), side
            minx, miny, maxx, maxy = merged.bounds
            if maxx - minx < 0.2:
                cx_m = 0.5 * (minx + maxx)
                minx, maxx = cx_m - 0.1, cx_m + 0.1
            if maxy - miny < 0.2:
                cy_m = 0.5 * (miny + maxy)
                miny, maxy = cy_m - 0.1, cy_m + 0.1
            return box(minx, miny, maxx, maxy), (cx, cy), side
        except Exception:
            pass

    return box(cx - 0.5, cy - 0.5, cx + 0.5, cy + 0.5), (cx, cy), side


def _iter_geom_coords(geom: Any) -> list[tuple[float, float]]:
    """Collect exterior/interior vertex coordinates from any Shapely geometry."""
    coords: list[tuple[float, float]] = []
    if geom is None or geom.is_empty:
        return coords
    gt = geom.geom_type
    if gt == "Point":
        coords.append((float(geom.x), float(geom.y)))
    elif gt in ("LineString", "LinearRing"):
        coords.extend((float(x), float(y)) for x, y in geom.coords)
    elif gt == "Polygon":
        coords.extend((float(x), float(y)) for x, y in geom.exterior.coords)
        for ring in geom.interiors:
            coords.extend((float(x), float(y)) for x, y in ring.coords)
    elif hasattr(geom, "geoms"):
        for sub in geom.geoms:
            coords.extend(_iter_geom_coords(sub))
    return coords


def _parse_fastener_head_spec(
    ref: str,
    comp: dict[str, Any] | None,
    default_head_mm: float,
    drill_mm: float,
) -> tuple[float, str, str | None]:
    """Resolve realistic fastener head diameter (mm) from explicit metadata or metric size."""
    if isinstance(comp, dict):
        for key in ("head_dia_mm", "fastener_head_dia_mm"):
            raw = comp.get(key)
            if raw is not None:
                try:
                    val = float(raw)
                    if math.isfinite(val) and val > 0.1:
                        return max(val, float(drill_mm) + 0.3), "explicit", None
                except (TypeError, ValueError):
                    pass
        meta = f"{_comp_meta_text(comp)} {ref}".strip()
    else:
        meta = str(ref or "").strip()

    m = _FASTENER_METRIC_RE.search(meta)
    if m:
        spec_key = m.group(1)
        head_mm = _FASTENER_HEAD_MM.get(spec_key)
        if head_mm is not None:
            norm_spec = f"M{spec_key[:-2] if spec_key.endswith('.0') else spec_key}"
            return max(head_mm, float(drill_mm) + 0.5), "parsed_metric", norm_spec

    return max(float(default_head_mm), float(drill_mm) + 2.0), "default", None


def _collect_mounting_holes(
    board: dict[str, Any],
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    hole_head_diameter_mm: float,
) -> list[dict[str, Any]]:
    """Extract and deduplicate mounting/NPTH screw-head keepout zones with realistic fastener heads."""
    raw_holes: list[dict[str, Any]] = []

    def _add_round(
        href: str,
        hx: float,
        hy: float,
        drill_mm: float,
        source: str,
        *,
        comp: dict[str, Any] | None = None,
        side: str = "BOTH",
        is_th_keepout: bool = True,
    ) -> None:
        ko_d, head_source, fastener_spec = _parse_fastener_head_spec(
            href, comp, hole_head_diameter_mm, drill_mm
        )
        ko_r = ko_d / 2.0
        poly = Point(hx, hy).buffer(ko_r, quad_segs=24)
        raw_holes.append(
            {
                "ref": href,
                "x": hx,
                "y": hy,
                "drill_mm": drill_mm,
                "keepout_d": ko_d,
                "keepout_r": ko_r,
                "head_source": head_source,
                "fastener_spec": fastener_spec,
                "side": side,
                "is_th_keepout": is_th_keepout,
                "poly": poly,
                "source": source,
            }
        )

    # 1. Explicit board["npth_holes"]
    for idx, nh in enumerate(board.get("npth_holes") or []):
        if not isinstance(nh, dict):
            continue
        try:
            hx = float(nh["x"])
            hy = float(nh["y"])
        except (KeyError, TypeError, ValueError):
            continue
        href = str(nh.get("ref") or f"NPTH{idx + 1}")
        comp_obj = comps_info[href]["comp"] if href in comps_info else None
        if (
            str(nh.get("hole_shape") or "").lower() == "slot"
            and nh.get("slot_length") is not None
            and nh.get("slot_width") is not None
        ):
            try:
                slen = float(nh["slot_length"])
                swid = float(nh["slot_width"])
                srot = math.radians(float(nh.get("slot_rot") or 0.0))
                if swid > 1e-6 and slen > 1e-6:
                    is_mh_ref = (
                        href in comps_info and comps_info[href]["zone"] == "MOUNTING"
                    ) or bool(_MOUNTING_REF_RE.match(href))
                    if swid < 2.0 and not is_mh_ref:
                        continue
                    ko_d, head_source, fastener_spec = _parse_fastener_head_spec(
                        href, comp_obj, hole_head_diameter_mm, swid
                    )
                    half_seg = max(0.0, (slen - swid) / 2.0)
                    if half_seg > 1e-6:
                        dx, dy = half_seg * math.cos(srot), half_seg * math.sin(srot)
                        poly = LineString([(hx - dx, hy - dy), (hx + dx, hy + dy)]).buffer(
                            ko_d / 2.0, quad_segs=24
                        )
                    else:
                        poly = Point(hx, hy).buffer(ko_d / 2.0, quad_segs=24)
                    raw_holes.append(
                        {
                            "ref": href,
                            "x": hx,
                            "y": hy,
                            "drill_mm": swid,
                            "keepout_d": ko_d,
                            "keepout_r": ko_d / 2.0,
                            "head_source": head_source,
                            "fastener_spec": fastener_spec,
                            "side": "BOTH",
                            "is_th_keepout": True,
                            "poly": poly,
                            "source": "npth_slot",
                        }
                    )
                    continue
            except (TypeError, ValueError):
                pass
        try:
            dia = float(nh["dia"]) if nh.get("dia") is not None else float(nh.get("r", 0.0)) * 2.0
        except (TypeError, ValueError):
            continue
        is_mh_ref = (
            href in comps_info and comps_info[href]["zone"] == "MOUNTING"
        ) or bool(_MOUNTING_REF_RE.match(href))
        if dia >= 2.0 or (dia > 1e-6 and is_mh_ref):
            _add_round(href, hx, hy, dia, "npth_hole", comp=comp_obj, side="BOTH", is_th_keepout=True)

    # 2. MOUNTING-classified components
    for ref in sorted(comps_info.keys()):
        info = comps_info[ref]
        if info["zone"] != "MOUNTING":
            continue
        cpads = pads_by_ref.get(ref, [])
        big_pads = [p for p in cpads if float(p.get("hole", 0.0) or 0.0) >= 2.0]
        if big_pads:
            for p in big_pads:
                _add_round(
                    ref,
                    float(p["c"][0]),
                    float(p["c"][1]),
                    float(p["hole"]),
                    "mounting_comp",
                    comp=info["comp"],
                    side="BOTH",
                    is_th_keepout=True,
                )
        else:
            actual_drill = _max_pad_drill(info["comp"])
            if actual_drill > 1e-6:
                drill_est = actual_drill
            else:
                _, hsrc, _ = _parse_fastener_head_spec(ref, info["comp"], hole_head_diameter_mm, 0.0)
                drill_est = 1.2 if hsrc != "default" else max(float(hole_head_diameter_mm) - 2.0, 2.5)
            # Single-side SMD nut/standoff (drill < 2.0 mm): preserve component side
            _add_round(
                ref,
                float(info["cx"]),
                float(info["cy"]),
                drill_est,
                "mounting_comp",
                comp=info["comp"],
                side=info["side"],
                is_th_keepout=(actual_drill >= 2.0),
            )

    # 3. Large TH/NPTH pads (>= 2.0 mm drill) on synthetic _FREE* or mounting-named components
    for ref in sorted(pads_by_ref.keys()):
        cpads = pads_by_ref[ref]
        is_free_or_mh = ref.startswith("_") or bool(_MOUNTING_REF_RE.match(ref)) or bool(_H_MOUNTING_REF_RE.match(ref))
        if not is_free_or_mh:
            continue
        comp_obj = comps_info[ref]["comp"] if ref in comps_info else None
        for p in cpads:
            drill = float(p.get("hole", 0.0) or 0.0)
            if drill >= 2.0 and (p.get("th") or p.get("plated") is False):
                _add_round(
                    ref,
                    float(p["c"][0]),
                    float(p["c"][1]),
                    drill,
                    "large_th_pad",
                    comp=comp_obj,
                    side="BOTH",
                    is_th_keepout=True,
                )

    # Deduplicate holes within 0.15 mm center tolerance on compatible sides,
    # preferring explicit/parsed specs and TH keepouts.
    spec_rank = {"explicit": 2, "parsed_metric": 1, "default": 0}
    deduped: list[dict[str, Any]] = []
    for h in sorted(
        raw_holes,
        key=lambda r: (
            -spec_rank.get(r["head_source"], 0),
            -int(bool(r["is_th_keepout"])),
            -r["keepout_r"],
            r["ref"],
        ),
    ):
        matched = False
        for ex in deduped:
            same_or_both = (
                ex["side"] == h["side"] or ex["side"] == "BOTH" or h["side"] == "BOTH"
            )
            if same_or_both and math.hypot(h["x"] - ex["x"], h["y"] - ex["y"]) <= 0.15:
                if h["is_th_keepout"] and not ex["is_th_keepout"]:
                    ex["is_th_keepout"] = True
                    ex["side"] = "BOTH"
                matched = True
                break
        if not matched:
            deduped.append(h)
    deduped.sort(key=lambda r: (r["ref"], round(r["x"], 4), round(r["y"], 4), r["side"]))
    return deduped


def _classify_net_bucket(net: str, diff_nets: set[str]) -> str:
    if is_gnd_plane_net(net):
        return "gnd"
    if net in diff_nets:
        return "diff_pair"
    if _CLOCK_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net):
        return "clock"
    if _ANALOG_HPWL_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net) and not is_power_or_gnd_net(net):
        return "analog"
    if is_power_or_gnd_net(net) or (_POWER_SW_NET_RE.search(net) and not _CTRL_SUFFIX_RE.search(net)):
        return "power"
    return "signal"


def _prim_mst_edges(points: list[tuple[float, float]], *, max_pts: int = 250) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Compute deterministic Euclidean Prim MST edges over ``points`` (uniformly subsampled if > ``max_pts``)."""
    n = len(points)
    if n < 2:
        return []
    # Canonical lexicographic sort ensures 100% deterministic MST regardless of dict/pad order
    sorted_pts = sorted(points, key=lambda p: (round(float(p[0]), 4), round(float(p[1]), 4)))
    if n > max_pts:
        step = (n - 1) / float(max_pts - 1)
        pts = [sorted_pts[int(round(i * step))] for i in range(max_pts)]
        n = len(pts)
    else:
        pts = sorted_pts
    if n == 2:
        return [(pts[0], pts[1])]

    in_tree = [False] * n
    best_dist = [float("inf")] * n
    parent = [-1] * n
    in_tree[0] = True
    edges: list[tuple[tuple[float, float], tuple[float, float]]] = []
    px, py = pts[0]
    for j in range(1, n):
        dx = pts[j][0] - px
        dy = pts[j][1] - py
        best_dist[j] = round(dx * dx + dy * dy, 8)
        parent[j] = 0

    for _ in range(n - 1):
        u = -1
        best_key: tuple[float, int, int] = (float("inf"), 10**9, 10**9)
        for j in range(n):
            if not in_tree[j]:
                cand_key = (best_dist[j], parent[j], j)
                if cand_key < best_key:
                    best_key = cand_key
                    u = j
        if u == -1:
            break
        in_tree[u] = True
        p = parent[u]
        if p >= 0:
            a, b = pts[p], pts[u]
            if (round(a[0], 4), round(a[1], 4)) > (round(b[0], 4), round(b[1], 4)):
                a, b = b, a
            edges.append((a, b))
        ux, uy = pts[u]
        for j in range(n):
            if not in_tree[j]:
                dx = pts[j][0] - ux
                dy = pts[j][1] - uy
                d2 = round(dx * dx + dy * dy, 8)
                if d2 < best_dist[j] or (d2 == best_dist[j] and u < parent[j]):
                    best_dist[j] = d2
                    parent[j] = u
    edges.sort(key=lambda e: (round(e[0][0], 4), round(e[0][1], 4), round(e[1][0], 4), round(e[1][1], 4)))
    return edges


def _compute_net_hpwl_and_crossings(
    all_pads: list[dict[str, Any]],
    active_refs: set[str],
    diff_nets: set[str],
) -> tuple[dict[str, float], float, int, int, list[dict[str, Any]]]:
    """Deterministic HPWL, weighted HPWL, multipin count, and MST ratsnest crossings for ``active_refs``."""
    net_pts_seen: dict[str, dict[tuple[int, int], tuple[float, float]]] = collections.defaultdict(dict)
    for pad in all_pads:
        ref = str(pad["ref"])
        if ref not in active_refs:
            continue
        net = str(pad.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net):
            continue
        ax, ay = float(pad["c"][0]), float(pad["c"][1])
        key = (int(round(ax * 1000.0)), int(round(ay * 1000.0)))
        prev = net_pts_seen[net].get(key)
        cand = (round(ax, 5), round(ay, 5))
        if prev is None or cand < prev:
            net_pts_seen[net][key] = cand

    hpwl_buckets: dict[str, float] = {
        "diff_pair": 0.0,
        "clock": 0.0,
        "analog": 0.0,
        "power": 0.0,
        "signal": 0.0,
        "gnd": 0.0,
    }
    weighted_hpwl = 0.0
    multipin_net_count = 0
    mst_edges: list[dict[str, Any]] = []

    for net in sorted(net_pts_seen.keys()):
        pt_map = net_pts_seen[net]
        pts = sorted(pt_map.values(), key=lambda p: (round(p[0], 4), round(p[1], 4)))
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))
        bucket = _classify_net_bucket(net, diff_nets)
        hpwl_buckets[bucket] += hpwl
        if bucket == "gnd":
            continue
        multipin_net_count += 1
        weighted_hpwl += hpwl * HPWL_WEIGHTS[bucket]
        for a, b in _prim_mst_edges(pts):
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4:
                mst_edges.append({"net": net, "bucket": bucket, "a": a, "b": b})

    mst_edges.sort(
        key=lambda e: (
            e["net"],
            round(e["a"][0], 4),
            round(e["a"][1], 4),
            round(e["b"][0], 4),
            round(e["b"][1], 4),
        )
    )

    crossings = 0
    if len(mst_edges) >= 2:
        lines = [LineString([e["a"], e["b"]]) for e in mst_edges]
        tree = STRtree(lines)
        try:
            left_idx, right_idx = tree.query(lines, predicate="crosses")
            for li, ri in zip(left_idx.tolist(), right_idx.tolist()):
                if ri <= li:
                    continue
                if mst_edges[li]["net"] != mst_edges[ri]["net"]:
                    crossings += 1
        except Exception:
            for i, ls in enumerate(lines):
                for j in tree.query(ls, predicate="crosses"):
                    jj = int(j)
                    if jj > i and mst_edges[i]["net"] != mst_edges[jj]["net"]:
                        crossings += 1

    return hpwl_buckets, weighted_hpwl, multipin_net_count, crossings, mst_edges


def _compute_routability(
    board: dict[str, Any],
    all_pads: list[dict[str, Any]],
    active_refs: set[str],
    comps_info: dict[str, dict[str, Any]],
    outline_poly: Polygon | None,
    min_courtyard_gap_mm: float,
    density_target_pct: float,
    overlapping_pairs: set[tuple[str, str]],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], set[str]]:
    """Compute weighted HPWL, MST ratsnest crossings, density, and tight rework gaps."""
    try:
        detected_pairs = auto_detect_diff_pairs(board)
    except Exception:
        detected_pairs = []
    diff_nets: set[str] = set()
    for np_name, nn_name in detected_pairs:
        diff_nets.add(str(np_name))
        diff_nets.add(str(nn_name))

    hpwl_buckets, weighted_hpwl, multipin_net_count, crossings, mst_edges = (
        _compute_net_hpwl_and_crossings(all_pads, active_refs, diff_nets)
    )

    total_hpwl = (
        hpwl_buckets["diff_pair"]
        + hpwl_buckets["clock"]
        + hpwl_buckets["analog"]
        + hpwl_buckets["power"]
        + hpwl_buckets["signal"]
    )

    # Board area & per-side occupancy density
    outline_present = outline_poly is not None and float(outline_poly.area) > 1e-6
    if outline_present and outline_poly is not None:
        board_area = float(outline_poly.area)
    else:
        non_mtg_polys = [i["poly"] for i in comps_info.values() if i["zone"] != "MOUNTING"]
        if non_mtg_polys:
            minx, miny, maxx, maxy = unary_union(non_mtg_polys).bounds
            board_area = max(1.0, (maxx - minx + 2.0) * (maxy - miny + 2.0))
        else:
            board_area = 1.0

    side_polys: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
    for ref, info in comps_info.items():
        if info["zone"] == "MOUNTING":
            continue
        side_polys.setdefault(info["side"], []).append(info)

    def _side_density(side: str) -> float:
        polys = [it["poly"] for it in side_polys.get(side, [])]
        if not polys or board_area <= 1e-6:
            return 0.0
        try:
            area = float(unary_union(polys).area)
        except Exception:
            area = sum(float(p.area) for p in polys)
        return (area / board_area) * 100.0

    top_density = _side_density("TOP")
    bot_density = _side_density("BOT")
    max_side_density = max(top_density, bot_density)

    # Neighbor rework gaps (positive distances between non-overlapping, non-nested same-side comps)
    min_gap: float | None = None
    tight_gap_pairs: list[dict[str, Any]] = []
    search_r = max(float(min_courtyard_gap_mm), 0.5) + 0.05

    for side in ("TOP", "BOT"):
        items = side_polys.get(side, [])
        if len(items) < 2:
            continue
        geoms = [it["poly"] for it in items]
        tree = STRtree(geoms)
        seen_pairs: set[tuple[int, int]] = set()
        for i, a in enumerate(items):
            for j_raw in tree.query(a["poly"].buffer(search_r)):
                j = int(j_raw)
                if j <= i:
                    continue
                if (i, j) in seen_pairs:
                    continue
                seen_pairs.add((i, j))
                b = items[j]
                pkey = tuple(sorted((a["ref"], b["ref"])))
                if pkey in overlapping_pairs:
                    continue
                inter = a["poly"].intersection(b["poly"])
                inter_area = float(inter.area) if not inter.is_empty else 0.0
                if inter_area > 0.01:
                    continue
                if _is_intentional_nested(a["ref"], a["comp"], a["poly"], b["ref"], b["comp"], b["poly"], inter_area):
                    continue
                dist = float(a["poly"].distance(b["poly"]))
                if dist > 1e-6 and (min_gap is None or dist < min_gap):
                    min_gap = dist
                if dist < float(min_courtyard_gap_mm) - 1e-6:
                    ca, cb = a["poly"].centroid, b["poly"].centroid
                    tight_gap_pairs.append(
                        {
                            "ref_a": pkey[0],
                            "ref_b": pkey[1],
                            "side": side,
                            "gap_mm": _r4(dist),
                            "min_required_mm": _r4(min_courtyard_gap_mm),
                            "x": _r4(0.5 * (ca.x + cb.x)),
                            "y": _r4(0.5 * (ca.y + cb.y)),
                        }
                    )

        # If all neighbors are farther than search_r, compute true global min via query_nearest
        if min_gap is None:
            for i, a in enumerate(items):
                try:
                    raw_res = tree.query_nearest(a["poly"], all_matches=True)
                    cand_idxs = [int(v) for v in raw_res.tolist() if int(v) != i]
                except Exception:
                    cand_idxs = [k for k in range(len(items)) if k != i]
                best_i_dist: float | None = None
                for j in cand_idxs:
                    b = items[j]
                    pkey = tuple(sorted((a["ref"], b["ref"])))
                    if pkey in overlapping_pairs:
                        continue
                    dist = float(a["poly"].distance(b["poly"]))
                    if dist > 1e-6 and (best_i_dist is None or dist < best_i_dist):
                        best_i_dist = dist
                if best_i_dist is not None and (min_gap is None or best_i_dist < min_gap):
                    min_gap = best_i_dist

    tight_gap_pairs.sort(key=lambda r: (r["gap_mm"], r["ref_a"], r["ref_b"]))

    routability = {
        "multipin_net_count": multipin_net_count,
        "total_hpwl_mm": _r4(total_hpwl),
        "signal_hpwl_mm": _r4(hpwl_buckets["signal"]),
        "diff_pair_hpwl_mm": _r4(hpwl_buckets["diff_pair"]),
        "power_hpwl_mm": _r4(hpwl_buckets["power"]),
        "analog_hpwl_mm": _r4(hpwl_buckets["analog"]),
        "clock_hpwl_mm": _r4(hpwl_buckets["clock"]),
        "gnd_hpwl_mm": _r4(hpwl_buckets["gnd"]),
        "weighted_hpwl_mm": _r4(weighted_hpwl),
        "ratsnest_crossings": crossings,
        "board_area_mm2": _r4(board_area),
        "outline_present": outline_present,
        "top_density_pct": round(top_density, 2),
        "bot_density_pct": round(bot_density, 2),
        "max_side_density_pct": round(max_side_density, 2),
        "density_target_pct": round(float(density_target_pct), 2),
        "density_within_target": max_side_density <= float(density_target_pct),
        "min_neighbor_gap_mm": _r4(min_gap) if min_gap is not None else None,
        "tight_gap_count": len(tight_gap_pairs),
        "tight_gap_pairs": tight_gap_pairs,
    }
    return routability, mst_edges, tight_gap_pairs, diff_nets


def _is_active_ic_or_regulator(info: dict[str, Any], comp_pads: list[dict[str, Any]]) -> bool:
    """Return True if a component is an active IC, power regulator, or connector."""
    ref = info["ref"]
    zone = info["zone"]
    # Small 2-pin discrete protection/ESD/Schottky diodes are allowed behind connectors if clear of TH slots
    if _DIODE_REF_RE.match(ref) and len(comp_pads) <= 2 and float(info["poly"].area) <= 4.0:
        return False
    if zone in ("MCU_DIG", "POWER_SW", "ANALOG_SENS", "RF", "CLOCK", "CONNECTOR"):
        return True
    if _IC_REF_RE.match(ref) or _REGULATOR_REF_RE.match(ref):
        return True
    meta = _comp_meta_text(info["comp"])
    if _LDO_META_RE.search(meta) or _POWER_IC_META_RE.search(meta):
        return True
    # Catch 4+ pin active packages (SON/QFN/SOIC/SOT-23-5/6) that aren't passives/arrays/diodes/LEDs
    if len(comp_pads) >= 4 and not (
        _PASSIVE_REF_RE.match(ref)
        or _DIODE_REF_RE.match(ref)
        or _LED_REF_RE.match(ref)
        or _MOUNTING_REF_RE.match(ref)
        or _H_MOUNTING_REF_RE.match(ref)
    ):
        return True
    return False


def _connector_effective_edge_dist(
    conn: dict[str, Any],
    outline_poly: Polygon,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
) -> tuple[float, float, str]:
    """Compute raw 2D and 3D-envelope-aware edge distance (mm) for a connector."""
    ext = outline_poly.exterior
    body = conn["poly"]
    raw_dist = float(body.distance(ext))
    eff_dist = raw_dist
    source = "2d_body"
    comp = conn["comp"]
    ref = conn["ref"]
    ov = placements.get(ref)

    # 1. Explicit 3D body_db entry for this footprint
    pkg = str(comp.get("pkg") or "")
    if body_db and pkg and pkg in body_db:
        polys_3d: list[Polygon] = [body]
        for raw_entry in body_db.get(pkg) or []:
            norm = _normalize_body_entry(raw_entry)
            if norm is None:
                continue
            pts = transform_body_to_board(comp, norm["pts"], placement=ov)
            try:
                p3 = Polygon(pts)
                if not p3.is_valid:
                    p3 = p3.buffer(0)
                if not p3.is_empty and float(p3.area) > 1e-6:
                    polys_3d.append(p3)
            except Exception:
                continue
        if len(polys_3d) > 1:
            env = unary_union(polys_3d)
            d3 = float(env.distance(ext))
            if d3 < eff_dist - 1e-6:
                eff_dist = d3
                source = "body_3d_poly"
            return raw_dist, eff_dist, source

    # 2. Explicit per-component 3D / shell outline polygon
    for key, is_local in (
        ("shell_outline", False),
        ("body_3d_outline", False),
        ("envelope_3d_outline", False),
        ("local_shell_outline", True),
    ):
        spec = comp.get(key)
        if isinstance(spec, (list, tuple)) and len(spec) >= 3:
            try:
                if is_local:
                    raw_loc = [(float(p[0]), float(p[1])) for p in spec]
                    pts = transform_local_points(comp, raw_loc, placement=ov)
                    p3 = Polygon(pts)
                else:
                    p3 = _poly_from_spec(spec)
                if p3 is not None and not p3.is_empty and float(p3.area) > 1e-6:
                    d3 = float(unary_union([body, p3]).distance(ext))
                    if d3 < eff_dist - 1e-6:
                        eff_dist = d3
                        source = "body_3d_poly"
                    return raw_dist, eff_dist, source
            except Exception:
                pass

    # 3. Model bounding dimensions (explicit model_size_mm / envelope_3d_mm or EasyEDA 3D Model Transform)
    dims_mm: list[float] = []
    for key in ("model_size_mm", "envelope_3d_mm", "body_3d_size_mm"):
        raw_sz = comp.get(key)
        if isinstance(raw_sz, dict):
            for dk in ("w", "width", "depth", "depth_mm", "l", "length", "h", "height"):
                if raw_sz.get(dk) is not None:
                    try:
                        v = float(raw_sz[dk])
                        if math.isfinite(v) and v > 0.1:
                            dims_mm.append(v)
                    except (TypeError, ValueError):
                        pass
            if len(dims_mm) >= 2:
                break
        elif isinstance(raw_sz, (list, tuple)) and len(raw_sz) >= 2:
            try:
                cand_d = [float(v) for v in raw_sz[:3] if float(v) > 0.1]
                if len(cand_d) >= 2:
                    dims_mm = cand_d
                    break
            except (TypeError, ValueError):
                pass

    if not dims_mm:
        params = comp.get("params")
        if isinstance(params, dict):
            tf = params.get("3D Model Transform") or params.get("3d_model_transform")
            if isinstance(tf, str) and "," in tf:
                toks = [t.strip() for t in tf.split(",")]
                if len(toks) >= 3:
                    try:
                        cand_d = [abs(float(toks[i])) * 0.0254 for i in range(3)]
                        cand_d = [v for v in cand_d if math.isfinite(v) and v > 0.1]
                        if len(cand_d) >= 2:
                            dims_mm = cand_d
                    except (TypeError, ValueError):
                        pass

    if len(dims_mm) >= 2:
        dims_sorted = sorted(dims_mm, reverse=True)
        # Two largest dimensions are the horizontal shell footprint (width x mating depth)
        model_depth = dims_sorted[1]
        bminx, bminy, bmaxx, bmaxy = body.bounds
        bw_b = max(0.0, bmaxx - bminx)
        bh_b = max(0.0, bmaxy - bminy)
        body_short = min(bw_b, bh_b)
        if model_depth > body_short + 0.5:
            c_pt = body.centroid
            edge_pt = ext.interpolate(ext.project(c_pt))
            vx = abs(edge_pt.x - c_pt.x)
            vy = abs(edge_pt.y - c_pt.y)
            facing_edge = (bw_b <= bh_b and vx >= vy) or (bh_b <= bw_b and vy >= vx)
            if facing_edge:
                extra_depth = max(0.0, model_depth - body_short)
                d3 = max(0.0, raw_dist - extra_depth)
                if d3 < eff_dist - 1e-6:
                    eff_dist = d3
                    source = "3d_model_envelope"

    return raw_dist, eff_dist, source


def _largest_empty_band_fraction(
    intervals: list[tuple[float, float]],
    lo: float,
    hi: float,
) -> tuple[float, tuple[float, float] | None]:
    """Return (largest_uncovered_fraction, (gap_lo, gap_hi)) of [lo, hi]."""
    span = hi - lo
    if span <= 1e-6 or not intervals:
        return 0.0, None
    clipped: list[tuple[float, float]] = []
    for a, b in intervals:
        ca = max(lo, min(hi, float(a)))
        cb = max(lo, min(hi, float(b)))
        if cb > ca + 1e-6:
            clipped.append((ca, cb))
    if not clipped:
        return 1.0, (lo, hi)
    clipped.sort()
    merged: list[tuple[float, float]] = [clipped[0]]
    for a, b in clipped[1:]:
        pa, pb = merged[-1]
        if a <= pb + 1e-6:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))

    best_gap = 0.0
    best_range: tuple[float, float] | None = None
    cursor = lo
    for a, b in merged:
        if a - cursor > best_gap:
            best_gap = a - cursor
            best_range = (cursor, a)
        cursor = max(cursor, b)
    if hi - cursor > best_gap:
        best_gap = hi - cursor
        best_range = (cursor, hi)
    return min(1.0, max(0.0, best_gap / span)), best_range


def _compute_connector_backside_shadow(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    th_slot_min_clearance_mm: float = 1.0,
) -> dict[str, Any]:
    """Detect opposite-side components placed in the XY shadow of large/TH/recessed connectors."""
    flagged_connectors: list[dict[str, Any]] = []
    active_violations: list[dict[str, Any]] = []
    th_clearance_violations: list[dict[str, Any]] = []
    dense_shadow_violations: list[dict[str, Any]] = []
    connectors_checked = 0

    for ref in sorted(comps_info.keys()):
        conn = comps_info[ref]
        if conn["zone"] != "CONNECTOR":
            continue
        cpoly = conn["poly"]
        carea = float(cpoly.area)
        cpads = pads_by_ref.get(ref, [])
        th_pad_geoms = [
            p["g"]
            for p in cpads
            if (p.get("th") or float(p.get("hole", 0.0) or 0.0) > 1e-6)
            and p.get("g") is not None
            and not p["g"].is_empty
        ]
        has_th = len(th_pad_geoms) > 0
        meta = _comp_meta_text(conn["comp"])
        is_shadow_connector = has_th or carea >= 25.0 or (
            carea >= 12.0 and bool(_RECESSED_CONN_META_RE.search(meta))
        )
        if not is_shadow_connector:
            continue

        connectors_checked += 1
        shadow_comps: list[dict[str, Any]] = []
        overlap_polys: list[Polygon] = []
        active_refs: list[str] = []
        th_close_refs: list[str] = []

        for oref in sorted(comps_info.keys()):
            other = comps_info[oref]
            if oref == ref or other["zone"] == "MOUNTING" or other["side"] == conn["side"]:
                continue
            if not cpoly.intersects(other["poly"]):
                continue
            inter = cpoly.intersection(other["poly"])
            iarea = float(inter.area) if not inter.is_empty else 0.0
            if iarea <= 0.01:
                continue
            overlap_polys.append(inter)
            oarea = max(float(other["poly"].area), 1e-6)
            ov_ratio = min(1.0, iarea / oarea)
            min_th_d = (
                min(float(other["poly"].distance(tg)) for tg in th_pad_geoms)
                if th_pad_geoms
                else None
            )
            opads = pads_by_ref.get(oref, [])
            is_active = _is_active_ic_or_regulator(other, opads)
            ic = inter.centroid
            rec = {
                "ref": oref,
                "zone": other["zone"],
                "side": other["side"],
                "is_active": is_active,
                "overlap_mm2": _r4(iarea),
                "overlap_ratio": _r4(ov_ratio),
                "min_th_dist_mm": _r4(min_th_d) if min_th_d is not None else None,
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            shadow_comps.append(rec)

            if is_active and (ov_ratio >= 0.15 or iarea >= 0.5):
                active_refs.append(oref)
                active_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "ref": oref,
                        "zone": other["zone"],
                        "side": other["side"],
                        "overlap_mm2": _r4(iarea),
                        "overlap_ratio": _r4(ov_ratio),
                        "min_th_dist_mm": _r4(min_th_d) if min_th_d is not None else None,
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
            elif (
                not is_active
                and min_th_d is not None
                and min_th_d < float(th_slot_min_clearance_mm) - 1e-6
            ):
                th_close_refs.append(oref)
                th_clearance_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "ref": oref,
                        "zone": other["zone"],
                        "side": other["side"],
                        "min_th_dist_mm": _r4(min_th_d),
                        "min_required_mm": _r4(th_slot_min_clearance_mm),
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )

        if shadow_comps:
            try:
                shadow_area = float(unary_union(overlap_polys).area)
            except Exception:
                shadow_area = sum(float(p.area) for p in overlap_polys)
            shadow_ratio = min(1.0, shadow_area / max(carea, 1e-6))
            is_dense = shadow_ratio >= 0.25 and len(shadow_comps) >= 4
            if is_dense:
                cc = cpoly.centroid
                dense_shadow_violations.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "shadow_comp_count": len(shadow_comps),
                        "shadow_area_mm2": _r4(shadow_area),
                        "shadow_area_ratio": _r4(shadow_ratio),
                        "x": _r4(cc.x),
                        "y": _r4(cc.y),
                    }
                )
            if active_refs or th_close_refs or is_dense:
                flagged_connectors.append(
                    {
                        "connector_ref": ref,
                        "connector_side": conn["side"],
                        "connector_area_mm2": _r4(carea),
                        "has_th_slots": has_th,
                        "shadow_comp_count": len(shadow_comps),
                        "shadow_area_mm2": _r4(shadow_area),
                        "shadow_area_ratio": _r4(shadow_ratio),
                        "active_shadow_refs": sorted(active_refs),
                        "th_close_refs": sorted(th_close_refs),
                        "shadow_comps": shadow_comps,
                    }
                )

    active_violations.sort(key=lambda r: (-r["overlap_mm2"], r["connector_ref"], r["ref"]))
    th_clearance_violations.sort(key=lambda r: (r["min_th_dist_mm"], r["connector_ref"], r["ref"]))
    dense_shadow_violations.sort(key=lambda r: (-r["shadow_area_ratio"], r["connector_ref"]))
    return {
        "connectors_checked": connectors_checked,
        "th_slot_min_clearance_mm": _r4(th_slot_min_clearance_mm),
        "flagged_connectors": flagged_connectors,
        "active_violations": active_violations,
        "th_clearance_violations": th_clearance_violations,
        "dense_shadow_violations": dense_shadow_violations,
        "violation_count": len(active_violations) + len(th_clearance_violations) + len(dense_shadow_violations),
    }


def _compute_fixed_tp_stubs(
    all_pads: list[dict[str, Any]],
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    diff_nets: set[str],
    *,
    hs_limit_mm: float = 3.0,
    general_limit_mm: float = 8.0,
) -> dict[str, Any]:
    """Measure stub distances from fixed test points (_FREE* TP pads and TP* comps) to nearest active pad."""
    tp_refs: set[str] = set()
    for ref, info in comps_info.items():
        if re.match(r"^TP(?:\d|_|$)", ref, re.IGNORECASE) or re.search(
            r"TEST.?POINT", str(info["comp"].get("pkg") or ""), re.IGNORECASE
        ):
            if len(pads_by_ref.get(ref, [])) <= 2:
                tp_refs.add(ref)

    # Index all active real-component pads (excluding synthetic _FREE* and TP* itself) by net
    active_pads_by_net: dict[str, list[tuple[str, str, float, float]]] = collections.defaultdict(list)
    for p in all_pads:
        ref = str(p["ref"])
        if ref.startswith("_") or ref not in comps_info or ref in tp_refs:
            continue
        net = str(p.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
            continue
        active_pads_by_net[net].append(
            (ref, str(p.get("pin") or ""), float(p["c"][0]), float(p["c"][1]))
        )

    tp_entries: list[dict[str, Any]] = []
    # 1. Fixed _FREE* testpoint pads (non-GND, non-NC, TP-named or non-TH SMD pad)
    for p in all_pads:
        ref = str(p["ref"])
        if not ref.startswith("_"):
            continue
        net = str(p.get("net") or "").strip()
        if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
            continue
        pin = str(p.get("pin") or "").strip()
        is_th = bool(p.get("th")) or float(p.get("hole", 0.0) or 0.0) > 1e-6
        if not (_TP_PIN_RE.match(pin) or not is_th):
            continue
        layers = p.get("layers") or []
        side = "BOT" if ("BOT" in layers and "TOP" not in layers) else "TOP"
        tp_id = pin if _TP_PIN_RE.match(pin) else f"{ref}:{pin or net}"
        tp_entries.append(
            {
                "tp_id": tp_id,
                "source": "free_pad",
                "owner_ref": ref,
                "net": net,
                "side": side,
                "x": float(p["c"][0]),
                "y": float(p["c"][1]),
            }
        )

    # 2. Real TP* component pads
    for ref in sorted(tp_refs):
        info = comps_info[ref]
        for p in pads_by_ref.get(ref, []):
            net = str(p.get("net") or "").strip()
            if not net or _NC_NET_RE.match(net) or is_gnd_plane_net(net):
                continue
            tp_entries.append(
                {
                    "tp_id": ref,
                    "source": "tp_comp",
                    "owner_ref": ref,
                    "net": net,
                    "side": info["side"],
                    "x": float(p["c"][0]),
                    "y": float(p["c"][1]),
                }
            )

    details: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []
    within_count = 0

    for tp in sorted(tp_entries, key=lambda r: (r["tp_id"], r["net"], round(r["x"], 4), round(r["y"], 4))):
        cands = active_pads_by_net.get(tp["net"], [])
        if not cands:
            continue
        best_dist: float | None = None
        best_ref = ""
        best_pin = ""
        best_tx, best_ty = tp["x"], tp["y"]
        for cref, cpin, cx, cy in cands:
            d = math.hypot(tp["x"] - cx, tp["y"] - cy)
            if best_dist is None or d < best_dist - 1e-9 or (abs(d - best_dist) <= 1e-9 and (cref, cpin) < (best_ref, best_pin)):
                best_dist = d
                best_ref = cref
                best_pin = cpin
                best_tx, best_ty = cx, cy
        if best_dist is None:
            continue
        bucket = _classify_net_bucket(tp["net"], diff_nets)
        is_hs = bucket in ("diff_pair", "clock")
        limit = float(hs_limit_mm) if is_hs else float(general_limit_mm)
        ok = best_dist <= limit + 1e-6
        if ok:
            within_count += 1
        rec = {
            "tp_id": tp["tp_id"],
            "source": tp["source"],
            "net": tp["net"],
            "net_bucket": bucket,
            "is_high_speed": is_hs,
            "side": tp["side"],
            "x": _r4(tp["x"]),
            "y": _r4(tp["y"]),
            "target_x": _r4(best_tx),
            "target_y": _r4(best_ty),
            "nearest_ref": best_ref,
            "nearest_pin": best_pin,
            "stub_mm": _r4(best_dist),
            "limit_mm": _r4(limit),
            "within_limit": ok,
        }
        details.append(rec)
        if not ok:
            violations.append(rec)

    violations.sort(key=lambda r: (not r["is_high_speed"], -r["stub_mm"], r["tp_id"]))
    return {
        "tp_total": len(details),
        "tp_within_limit": within_count,
        "hs_limit_mm": _r4(hs_limit_mm),
        "general_limit_mm": _r4(general_limit_mm),
        "details": details,
        "violations": violations,
    }


def _compute_board_balance(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    outline_poly: Polygon | None,
    edge_aligned_conn_refs: set[str],
    *,
    empty_band_warn_frac: float = 0.35,
) -> dict[str, Any]:
    """Compute area-weighted centroid offset, contiguous empty board bands, and opposite-side stacking."""
    if outline_poly is not None and not outline_poly.is_empty:
        bminx, bminy, bmaxx, bmaxy = outline_poly.bounds
        bc = outline_poly.centroid
        bx_c, by_c = float(bc.x), float(bc.y)
    else:
        non_mtg = [i["poly"] for i in comps_info.values() if i["zone"] != "MOUNTING"]
        if non_mtg:
            u = unary_union(non_mtg)
            bminx, bminy, bmaxx, bmaxy = u.bounds
            bx_c, by_c = 0.5 * (bminx + bmaxx), 0.5 * (bminy + bmaxy)
        else:
            bminx, bminy, bmaxx, bmaxy = -1.0, -1.0, 1.0, 1.0
            bx_c, by_c = 0.0, 0.0

    bw = max(bmaxx - bminx, 1e-6)
    bh = max(bmaxy - bminy, 1e-6)

    # Interior components exclude MOUNTING and edge-aligned connectors
    interior: list[dict[str, Any]] = [
        comps_info[ref]
        for ref in sorted(comps_info.keys())
        if comps_info[ref]["zone"] != "MOUNTING" and ref not in edge_aligned_conn_refs
    ]

    weighted_centroid: list[float] | None = None
    centroid_offset_mm: float | None = None
    centroid_offset_x_mm: float | None = None
    centroid_offset_y_mm: float | None = None
    centroid_offset_ratio: float | None = None
    empty_x_frac = 0.0
    empty_y_frac = 0.0
    empty_x_range: tuple[float, float] | None = None
    empty_y_range: tuple[float, float] | None = None

    if interior:
        total_w = 0.0
        sum_x = 0.0
        sum_y = 0.0
        x_intervals: list[tuple[float, float]] = []
        y_intervals: list[tuple[float, float]] = []
        for info in interior:
            p = info["poly"]
            area = max(float(p.area), 0.05)
            c = p.centroid
            total_w += area
            sum_x += area * float(c.x)
            sum_y += area * float(c.y)
            ix0, iy0, ix1, iy1 = p.bounds
            x_intervals.append((ix0, ix1))
            y_intervals.append((iy0, iy1))
        cx_w = sum_x / total_w
        cy_w = sum_y / total_w
        dx = cx_w - bx_c
        dy = cy_w - by_c
        weighted_centroid = [_r4(cx_w), _r4(cy_w)]
        centroid_offset_x_mm = _r4(dx)
        centroid_offset_y_mm = _r4(dy)
        centroid_offset_mm = _r4(math.hypot(dx, dy))
        centroid_offset_ratio = _r4(max(abs(dx) / (0.5 * bw), abs(dy) / (0.5 * bh)))
        empty_x_frac, empty_x_range = _largest_empty_band_fraction(x_intervals, bminx, bmaxx)
        empty_y_frac, empty_y_range = _largest_empty_band_fraction(y_intervals, bminy, bmaxy)

    # Opposite-side body-to-body overlaps (TOP vs BOT, excluding MOUNTING)
    top_items = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["side"] == "TOP" and comps_info[r]["zone"] != "MOUNTING"]
    bot_items = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["side"] == "BOT" and comps_info[r]["zone"] != "MOUNTING"]
    opp_overlaps: list[dict[str, Any]] = []
    active_opp_count = 0
    if top_items and bot_items:
        bot_tree = STRtree([it["poly"] for it in bot_items])
        for t in top_items:
            t_active = _is_active_ic_or_regulator(t, pads_by_ref.get(t["ref"], [])) or bool(_LED_REF_RE.match(t["ref"])) or t["ref"].upper().startswith("RGB")
            for j_raw in bot_tree.query(t["poly"]):
                b = bot_items[int(j_raw)]
                if not t["poly"].intersects(b["poly"]):
                    continue
                inter = t["poly"].intersection(b["poly"])
                iarea = float(inter.area) if not inter.is_empty else 0.0
                if iarea <= 0.05:
                    continue
                b_active = _is_active_ic_or_regulator(b, pads_by_ref.get(b["ref"], [])) or bool(_LED_REF_RE.match(b["ref"])) or b["ref"].upper().startswith("RGB")
                involves_active = t_active or b_active
                if involves_active:
                    active_opp_count += 1
                ic = inter.centroid
                opp_overlaps.append(
                    {
                        "top_ref": t["ref"],
                        "bot_ref": b["ref"],
                        "top_zone": t["zone"],
                        "bot_zone": b["zone"],
                        "overlap_mm2": _r4(iarea),
                        "involves_active_or_led": involves_active,
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
    opp_overlaps.sort(key=lambda r: (-r["overlap_mm2"], r["top_ref"], r["bot_ref"]))

    max_empty_frac = max(empty_x_frac, empty_y_frac)
    empty_axis: str | None = None
    empty_range_out: list[float] | None = None
    if max_empty_frac > 1e-6:
        if empty_y_frac >= empty_x_frac:
            empty_axis = "y"
            empty_range_out = [_r4(empty_y_range[0]), _r4(empty_y_range[1])] if empty_y_range else None
        else:
            empty_axis = "x"
            empty_range_out = [_r4(empty_x_range[0]), _r4(empty_x_range[1])] if empty_x_range else None

    imbalanced = (
        len(interior) >= 4
        and max_empty_frac >= float(empty_band_warn_frac) - 1e-6
        and (len(opp_overlaps) >= 2 or active_opp_count >= 1)
    )

    return {
        "interior_comp_count": len(interior),
        "top_comp_count": len(top_items),
        "bot_comp_count": len(bot_items),
        "board_center_mm": [_r4(bx_c), _r4(by_c)],
        "weighted_centroid_mm": weighted_centroid,
        "centroid_offset_mm": centroid_offset_mm,
        "centroid_offset_x_mm": centroid_offset_x_mm,
        "centroid_offset_y_mm": centroid_offset_y_mm,
        "centroid_offset_ratio": centroid_offset_ratio,
        "empty_x_band_frac": _r4(empty_x_frac),
        "empty_y_band_frac": _r4(empty_y_frac),
        "max_empty_band_frac": _r4(max_empty_frac),
        "empty_band_axis": empty_axis,
        "empty_band_range_mm": empty_range_out,
        "opposite_side_overlap_count": len(opp_overlaps),
        "active_opposite_overlap_count": active_opp_count,
        "opposite_side_overlaps": opp_overlaps,
        "imbalanced": imbalanced,
    }


def _compute_fastener_envelope(
    mounting_holes: list[dict[str, Any]],
    comps_info: dict[str, dict[str, Any]],
    outline_poly: Polygon | None,
    *,
    connector_clearance_min_mm: float = 0.5,
) -> dict[str, Any]:
    """Audit fastener head overlap, board-edge protrusion, and adjacent connector clearance."""
    head_overlaps: list[dict[str, Any]] = []
    head_protrusions: list[dict[str, Any]] = []
    connector_clearances: list[dict[str, Any]] = []
    fasteners_out: list[dict[str, Any]] = []

    connectors = [
        comps_info[r]
        for r in sorted(comps_info.keys())
        if comps_info[r]["zone"] == "CONNECTOR"
    ]

    # Pairwise same-side fastener-to-fastener head overlap
    min_ff_gap: dict[int, float] = {}
    for i in range(len(mounting_holes)):
        a = mounting_holes[i]
        for j in range(i + 1, len(mounting_holes)):
            b = mounting_holes[j]
            same_side = (a["side"] == b["side"]) or a["side"] == "BOTH" or b["side"] == "BOTH"
            if not same_side:
                continue
            cdist = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
            sum_r = float(a["keepout_r"]) + float(b["keepout_r"])
            gap = cdist - sum_r
            if i not in min_ff_gap or gap < min_ff_gap[i]:
                min_ff_gap[i] = gap
            if j not in min_ff_gap or gap < min_ff_gap[j]:
                min_ff_gap[j] = gap
            if gap < -0.02:
                ra, rb = sorted((a["ref"], b["ref"]))
                side_lbl = a["side"] if a["side"] == b["side"] else "BOTH"
                head_overlaps.append(
                    {
                        "ref_a": ra,
                        "ref_b": rb,
                        "side": side_lbl,
                        "center_dist_mm": _r4(cdist),
                        "sum_radii_mm": _r4(sum_r),
                        "overlap_mm": _r4(-gap),
                        "x": _r4(0.5 * (a["x"] + b["x"])),
                        "y": _r4(0.5 * (a["y"] + b["y"])),
                    }
                )

    for idx, mh in enumerate(mounting_holes):
        hpoly = mh["poly"]
        edge_margin: float | None = None
        if outline_poly is not None:
            if outline_poly.contains(hpoly):
                edge_margin = float(hpoly.distance(outline_poly.exterior))
            else:
                outside = hpoly.difference(outline_poly)
                if not outside.is_empty and float(outside.area) > 1e-4:
                    out_pts = _iter_geom_coords(outside)
                    prot = max((float(outline_poly.distance(Point(px, py))) for px, py in out_pts), default=0.0)
                    edge_margin = -prot
                    if prot > 0.15:
                        oc = outside.centroid
                        head_protrusions.append(
                            {
                                "ref": mh["ref"],
                                "side": mh["side"],
                                "fastener_spec": mh["fastener_spec"],
                                "head_dia_mm": _r4(mh["keepout_d"]),
                                "protrusion_mm": _r4(prot),
                                "x": _r4(oc.x),
                                "y": _r4(oc.y),
                            }
                        )
                else:
                    edge_margin = 0.0

        min_conn_gap: float | None = None
        for conn in connectors:
            if mh["side"] != "BOTH" and conn["side"] != mh["side"]:
                continue
            d = float(hpoly.distance(conn["poly"]))
            if min_conn_gap is None or d < min_conn_gap:
                min_conn_gap = d
            if 1e-6 < d < float(connector_clearance_min_mm) - 1e-6:
                cc = conn["poly"].centroid
                connector_clearances.append(
                    {
                        "fastener_ref": mh["ref"],
                        "connector_ref": conn["ref"],
                        "side": conn["side"],
                        "gap_mm": _r4(d),
                        "min_required_mm": _r4(connector_clearance_min_mm),
                        "x": _r4(0.5 * (mh["x"] + cc.x)),
                        "y": _r4(0.5 * (mh["y"] + cc.y)),
                    }
                )

        fasteners_out.append(
            {
                "ref": mh["ref"],
                "side": mh["side"],
                "fastener_spec": mh["fastener_spec"],
                "head_dia_mm": _r4(mh["keepout_d"]),
                "head_source": mh["head_source"],
                "drill_mm": _r4(mh["drill_mm"]),
                "edge_margin_mm": _r4(edge_margin) if edge_margin is not None else None,
                "min_fastener_gap_mm": _r4(min_ff_gap[idx]) if idx in min_ff_gap else None,
                "min_connector_gap_mm": _r4(min_conn_gap) if min_conn_gap is not None else None,
            }
        )

    head_overlaps.sort(key=lambda r: (-r["overlap_mm"], r["ref_a"], r["ref_b"]))
    head_protrusions.sort(key=lambda r: (-r["protrusion_mm"], r["ref"]))
    connector_clearances.sort(key=lambda r: (r["gap_mm"], r["fastener_ref"], r["connector_ref"]))
    return {
        "fasteners": fasteners_out,
        "head_overlaps": head_overlaps,
        "head_protrusions": head_protrusions,
        "connector_clearances": connector_clearances,
        "violation_count": len(head_overlaps) + len(head_protrusions) + len(connector_clearances),
    }


def _compute_engineering(
    comps_info: dict[str, dict[str, Any]],
    pads_by_ref: dict[str, list[dict[str, Any]]],
    all_pads: list[dict[str, Any]],
    diff_nets: set[str],
    outline_poly: Polygon | None,
    body_db: dict[str, list[Any]] | None,
    placements: dict[str, Any],
    decap_max_mm: float,
    xtal_max_mm: float,
    rf_noise_min_mm: float,
) -> dict[str, Any]:
    """Evaluate connector ergonomics, decap/clock proximity, domain isolation, power flow, backside shadow, TP stubs, and board balance."""
    # IC pad lookup by net (for decap and crystal pairing)
    ic_pads_by_net: dict[str, list[tuple[str, tuple[float, float]]]] = collections.defaultdict(list)
    ic_refs: set[str] = set()
    for ref in sorted(comps_info.keys()):
        cpads = pads_by_ref.get(ref, [])
        if (_IC_REF_RE.match(ref) or _REGULATOR_REF_RE.match(ref)) and len(cpads) >= 4:
            ic_refs.add(ref)
            for p in cpads:
                net = str(p.get("net") or "").strip()
                if net and not _NC_NET_RE.match(net):
                    ic_pads_by_net[net].append((ref, (float(p["c"][0]), float(p["c"][1]))))

    # 1. Connectors & edge alignment / exit corridor blocking (with optional 3D envelope support)
    connectors = [comps_info[r] for r in sorted(comps_info.keys()) if comps_info[r]["zone"] == "CONNECTOR"]
    edge_aligned = 0
    corridor_blocked = 0
    edge_aligned_conn_refs: set[str] = set()
    connector_details: list[dict[str, Any]] = []
    if outline_poly is not None:
        ext = outline_poly.exterior
        blockers_by_side: dict[str, list[dict[str, Any]]] = {"TOP": [], "BOT": []}
        for ref in sorted(comps_info.keys()):
            info = comps_info[ref]
            if info["zone"] in ("CONNECTOR", "MOUNTING", "PASSIVE", "DECAP"):
                continue
            blockers_by_side.setdefault(info["side"], []).append(info)

        for conn in connectors:
            body = conn["poly"]
            raw_dist_edge, dist_edge, align_src = _connector_effective_edge_dist(
                conn, outline_poly, body_db, placements
            )
            aligned = dist_edge <= 3.0
            if aligned:
                edge_aligned += 1
                edge_aligned_conn_refs.add(conn["ref"])

            blocked_by: list[str] = []
            if 0.25 < dist_edge <= 20.0:
                c_pt = body.centroid
                proj_d = ext.project(c_pt)
                edge_pt = ext.interpolate(proj_d)
                seg = LineString([(c_pt.x, c_pt.y), (edge_pt.x, edge_pt.y)])
                bminx, bminy, bmaxx, bmaxy = body.bounds
                half_w = max(0.8, min(3.5, 0.35 * min(bmaxx - bminx, bmaxy - bminy)))
                corridor = seg.buffer(half_w, cap_style=2).difference(body)
                if not corridor.is_empty:
                    for blk in blockers_by_side.get(conn["side"], []):
                        if blk["ref"] == conn["ref"]:
                            continue
                        if blk["poly"].intersects(corridor) and blk["poly"].intersection(corridor).area > 0.05:
                            blocked_by.append(blk["ref"])
            if blocked_by:
                corridor_blocked += 1
            connector_details.append(
                {
                    "ref": conn["ref"],
                    "side": conn["side"],
                    "edge_dist_mm": _r4(dist_edge),
                    "raw_edge_dist_mm": _r4(raw_dist_edge),
                    "edge_aligned_source": align_src,
                    "edge_aligned": aligned,
                    "corridor_blockers": sorted(blocked_by),
                }
            )
    connector_details.sort(key=lambda r: (-r["edge_dist_mm"], r["ref"]))

    # 2. Decoupling capacitor proximity to nearest IC power pad on same rail
    decap_dists: list[float] = []
    decap_within = 0
    decap_violations: list[dict[str, Any]] = []
    decap_unpaired = 0
    for info in comps_info.values():
        if info["zone"] != "DECAP":
            continue
        cpads = pads_by_ref.get(info["ref"], [])
        pwr_pads = [
            p
            for p in cpads
            if (net := str(p.get("net") or "").strip())
            and is_power_or_gnd_net(net)
            and not is_gnd_plane_net(net)
        ]
        if not pwr_pads:
            continue
        best_dist: float | None = None
        best_ic = ""
        best_rail = ""
        best_xy = (info["cx"], info["cy"])
        for pp in pwr_pads:
            rail = str(pp["net"]).strip()
            px, py = float(pp["c"][0]), float(pp["c"][1])
            for ic_ref, (ix, iy) in ic_pads_by_net.get(rail, []):
                d = math.hypot(px - ix, py - iy)
                if best_dist is None or d < best_dist:
                    best_dist = d
                    best_ic = ic_ref
                    best_rail = rail
                    best_xy = (px, py)
        if best_dist is None:
            decap_unpaired += 1
            continue
        decap_dists.append(best_dist)
        if best_dist <= float(decap_max_mm) + 1e-6:
            decap_within += 1
        else:
            decap_violations.append(
                {
                    "ref": info["ref"],
                    "rail": best_rail,
                    "nearest_ic": best_ic,
                    "dist_mm": _r4(best_dist),
                    "limit_mm": _r4(decap_max_mm),
                    "x": _r4(best_xy[0]),
                    "y": _r4(best_xy[1]),
                }
            )
    decap_violations.sort(key=lambda r: (-r["dist_mm"], r["ref"]))

    # 3. Crystal / clock proximity to paired IC, board edge, and POWER_SW
    power_sw_comps = [info for info in comps_info.values() if info["zone"] == "POWER_SW"]
    clock_details: list[dict[str, Any]] = []
    clock_within = 0
    clock_paired_total = 0
    for info in comps_info.values():
        if info["zone"] != "CLOCK":
            continue
        cpads = pads_by_ref.get(info["ref"], [])
        sig_pads = [
            p
            for p in cpads
            if (net := str(p.get("net") or "").strip())
            and not _NC_NET_RE.match(net)
            and not is_power_or_gnd_net(net)
        ]
        best_dist = None
        best_ic = ""
        shared_nets: set[str] = set()
        for sp in sig_pads:
            net = str(sp["net"]).strip()
            sx, sy = float(sp["c"][0]), float(sp["c"][1])
            for ic_ref, (ix, iy) in ic_pads_by_net.get(net, []):
                if ic_ref == info["ref"]:
                    continue
                shared_nets.add(net)
                d = math.hypot(sx - ix, sy - iy)
                if best_dist is None or d < best_dist:
                    best_dist = d
                    best_ic = ic_ref
        edge_d = float(info["poly"].distance(outline_poly.exterior)) if outline_poly is not None else None
        pwr_d = min((float(info["poly"].distance(sw["poly"])) for sw in power_sw_comps), default=None)
        within_limit = True
        if best_dist is not None:
            clock_paired_total += 1
            within_limit = best_dist <= float(xtal_max_mm) + 1e-6
            if within_limit:
                clock_within += 1
        clock_details.append(
            {
                "ref": info["ref"],
                "nearest_ic": best_ic or None,
                "dist_to_ic_mm": _r4(best_dist) if best_dist is not None else None,
                "limit_mm": _r4(xtal_max_mm),
                "shared_nets": sorted(shared_nets),
                "edge_dist_mm": _r4(edge_d) if edge_d is not None else None,
                "power_sw_dist_mm": _r4(pwr_d) if pwr_d is not None else None,
                "within_limit": within_limit,
            }
        )
    clock_details.sort(key=lambda r: (r["within_limit"], -(r["dist_to_ic_mm"] or 0.0), r["ref"]))

    # 4. RF / Analog vs switching-power isolation
    sens_comps = [info for info in comps_info.values() if info["zone"] in ("RF", "ANALOG_SENS")]
    rf_analog_min: float | None = None
    isolation_violations: list[dict[str, Any]] = []
    for sens in sens_comps:
        for sw in power_sw_comps:
            if sens["ref"] == sw["ref"]:
                continue
            d = float(sens["poly"].distance(sw["poly"]))
            if rf_analog_min is None or d < rf_analog_min:
                rf_analog_min = d
            if d < float(rf_noise_min_mm) - 1e-6:
                sc, wc = sens["poly"].centroid, sw["poly"].centroid
                isolation_violations.append(
                    {
                        "sens_ref": sens["ref"],
                        "sens_zone": sens["zone"],
                        "power_ref": sw["ref"],
                        "dist_mm": _r4(d),
                        "min_required_mm": _r4(rf_noise_min_mm),
                        "x": _r4(0.5 * (sc.x + wc.x)),
                        "y": _r4(0.5 * (sc.y + wc.y)),
                    }
                )
    isolation_violations.sort(key=lambda r: (r["dist_mm"], r["sens_ref"], r["power_ref"]))

    # 5. Power / thermal flow monotonicity (power_input -> power_stage -> MCU_DIG)
    power_in_pts: list[tuple[float, float]] = []
    for conn in connectors:
        cpads = pads_by_ref.get(conn["ref"], [])
        if any(_PWR_INPUT_HIGH_RE.search(str(p.get("net") or "")) for p in cpads):
            power_in_pts.append((conn["cx"], conn["cy"]))
    if not power_in_pts:
        for conn in connectors:
            cpads = pads_by_ref.get(conn["ref"], [])
            if any(is_power_or_gnd_net(str(p.get("net") or "")) and not is_gnd_plane_net(str(p.get("net") or "")) for p in cpads):
                power_in_pts.append((conn["cx"], conn["cy"]))

    stage_pts = [(sw["cx"], sw["cy"]) for sw in power_sw_comps]
    if not stage_pts:
        for info in comps_info.values():
            if (_IC_REF_RE.match(info["ref"]) or _REGULATOR_REF_RE.match(info["ref"])) and (
                _REGULATOR_REF_RE.match(info["ref"]) or _LDO_META_RE.search(_comp_meta_text(info["comp"]))
            ):
                stage_pts.append((info["cx"], info["cy"]))

    load_pts = [(info["cx"], info["cy"]) for info in comps_info.values() if info["zone"] == "MCU_DIG"]

    def _mean_pt(pts: list[tuple[float, float]]) -> tuple[float, float]:
        return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))

    power_flow_score: float | None = None
    power_flow_chain: dict[str, list[float]] | None = None
    if power_in_pts and stage_pts and load_pts:
        p_in = _mean_pt(power_in_pts)
        p_sw = _mean_pt(stage_pts)
        p_ld = _mean_pt(load_pts)
        v1x, v1y = p_sw[0] - p_in[0], p_sw[1] - p_in[1]
        v2x, v2y = p_ld[0] - p_sw[0], p_ld[1] - p_sw[1]
        l1 = math.hypot(v1x, v1y)
        l2 = math.hypot(v2x, v2y)
        if l1 > 0.5 and l2 > 0.5:
            cos_theta = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
            power_flow_score = round(0.5 * (cos_theta + 1.0), 4)
            power_flow_chain = {
                "input": [_r4(p_in[0]), _r4(p_in[1])],
                "stage": [_r4(p_sw[0]), _r4(p_sw[1])],
                "load": [_r4(p_ld[0]), _r4(p_ld[1])],
            }

    # 6. Connector backside shadow (opposite-side components under large/TH/recessed connectors)
    connector_backside_shadow = _compute_connector_backside_shadow(comps_info, pads_by_ref)

    # 7. Fixed test-point stub lengths
    fixed_tp_stubs = _compute_fixed_tp_stubs(all_pads, comps_info, pads_by_ref, diff_nets)

    # 8. Board spatial balance & unnecessary double-sided stacking
    board_balance = _compute_board_balance(comps_info, pads_by_ref, outline_poly, edge_aligned_conn_refs)

    return {
        "edge_connectors_total": len(connectors),
        "edge_aligned_count": edge_aligned,
        "corridor_blocked_count": corridor_blocked,
        "connector_details": connector_details,
        "decap_total": len(decap_dists),
        "decap_unpaired_count": decap_unpaired,
        "decap_within_limit": decap_within,
        "decap_limit_mm": _r4(decap_max_mm),
        "decap_max_mm": _r4(max(decap_dists)) if decap_dists else None,
        "decap_avg_mm": _r4(sum(decap_dists) / len(decap_dists)) if decap_dists else None,
        "decap_violations": decap_violations,
        "clock_total": clock_paired_total,
        "clock_comp_count": len(clock_details),
        "clock_within_limit": clock_within,
        "clock_limit_mm": _r4(xtal_max_mm),
        "clock_details": clock_details,
        "rf_analog_to_power_min_mm": _r4(rf_analog_min) if rf_analog_min is not None else None,
        "rf_noise_min_mm": _r4(rf_noise_min_mm),
        "isolation_ok": len(isolation_violations) == 0,
        "isolation_violations": isolation_violations,
        "power_flow_score": power_flow_score,
        "power_flow_chain": power_flow_chain,
        "connector_backside_shadow": connector_backside_shadow,
        "fixed_tp_stubs": fixed_tp_stubs,
        "board_balance": board_balance,
    }


def _audit_placement_core(
    board: dict[str, Any],
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    min_courtyard_gap_mm: float = 0.25,
    edge_clearance_mm: float = 0.25,
    hole_head_diameter_mm: float = 4.5,
    decap_max_mm: float = 3.0,
    xtal_max_mm: float = 6.0,
    rf_noise_min_mm: float = 6.0,
    density_target_pct: float = 60.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run full audit and also return internal geometry context for rendering."""
    pl = placements or {}
    comps_raw = _board_comps(board)
    board_norm = board if isinstance(board.get("comps"), dict) else dict(board, comps=comps_raw)
    outline_poly = _poly_from_spec(board_norm.get("outline"))

    all_pads = effective_pad_geoms(board_norm, placements=pl)
    pads_by_ref: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for p in all_pads:
        pads_by_ref[str(p["ref"])].append(p)

    skipped_dnp_refs: list[str] = []
    comps_info: dict[str, dict[str, Any]] = {}
    zones: dict[str, str] = {}

    for ref, comp in comps_raw.items():
        sref = str(ref)
        if sref.startswith("_"):
            continue
        if is_component_dnp(comp):
            skipped_dnp_refs.append(sref)
            continue
        ov = pl.get(sref)
        cpads = pads_by_ref.get(sref, [])
        body_poly, (cx, cy), side = _compute_comp_body_poly(comp, ov, cpads)
        zone = classify_component_zone(sref, comp)
        zones[sref] = zone
        comps_info[sref] = {
            "ref": sref,
            "comp": comp,
            "poly": body_poly,
            "cx": cx,
            "cy": cy,
            "side": side,
            "zone": zone,
        }

    skipped_dnp_refs.sort()
    active_refs = set(comps_info.keys())
    findings: list[dict[str, Any]] = []
    finding_seq = 0

    def _add_finding(
        severity: str,
        category: str,
        title: str,
        detail: str,
        x: float,
        y: float,
        layer: str,
        ref: str = "",
        net: str = "",
    ) -> None:
        nonlocal finding_seq
        finding_seq += 1
        findings.append(
            {
                "id": f"PL-{finding_seq:04d}",
                "severity": severity,
                "category": category,
                "title": title,
                "detail": detail,
                "x": _r4(x),
                "y": _r4(y),
                "layer": layer,
                "ref": ref,
                "net": net,
            }
        )

    # ------------------------------------------------------------------
    # Dimension 1: Hard Mechanical Zero-Collision
    # ------------------------------------------------------------------
    body_overlaps: list[dict[str, Any]] = []
    overlapping_pairs: set[tuple[str, str]] = set()
    for side in ("TOP", "BOT"):
        side_items = [i for i in comps_info.values() if i["side"] == side and i["zone"] != "MOUNTING"]
        if len(side_items) < 2:
            continue
        tree = STRtree([it["poly"] for it in side_items])
        for i, a in enumerate(side_items):
            for j_raw in tree.query(a["poly"]):
                j = int(j_raw)
                if j <= i:
                    continue
                b = side_items[j]
                if not a["poly"].intersects(b["poly"]):
                    continue
                inter = a["poly"].intersection(b["poly"])
                area = float(inter.area) if not inter.is_empty else 0.0
                if area <= 0.01:
                    continue
                if _is_intentional_nested(a["ref"], a["comp"], a["poly"], b["ref"], b["comp"], b["poly"], area):
                    continue
                ic = inter.centroid
                ra, rb = sorted((a["ref"], b["ref"]))
                overlapping_pairs.add((ra, rb))
                body_overlaps.append(
                    {
                        "ref_a": ra,
                        "ref_b": rb,
                        "side": side,
                        "overlap_mm2": _r4(area),
                        "x": _r4(ic.x),
                        "y": _r4(ic.y),
                    }
                )
    body_overlaps.sort(key=lambda r: (-r["overlap_mm2"], r["ref_a"], r["ref_b"]))
    for ovr in body_overlaps:
        _add_finding(
            "error",
            "BODY_OVERLAP",
            f"Body overlap: {ovr['ref_a']} & {ovr['ref_b']}",
            f"Same-side ({ovr['side']}) courtyard overlap area {ovr['overlap_mm2']:.3f} mm^2",
            ovr["x"],
            ovr["y"],
            ovr["side"],
            ref=f"{ovr['ref_a']},{ovr['ref_b']}",
        )

    # 3D body overlaps (optional body_db)
    body_3d_overlaps: list[dict[str, Any]] = []
    if body_db:
        b3d_rep = check_body_collisions(
            board,
            body_db,
            placements=pl,
            clearance_mm=0.0,
            skip_dnp=True,
        )
        for col in b3d_rep.get("collisions", []):
            if float(col.get("overlap_mm2", 0.0)) <= 0.01:
                continue
            ra, rb = str(col["ref_a"]), str(col["ref_b"])
            ca = comps_info.get(ra)
            cb = comps_info.get(rb)
            cx_m = 0.5 * ((ca["cx"] if ca else 0.0) + (cb["cx"] if cb else 0.0))
            cy_m = 0.5 * ((ca["cy"] if ca else 0.0) + (cb["cy"] if cb else 0.0))
            rec = {
                "ref_a": ra,
                "ref_b": rb,
                "side": col["side"],
                "overlap_mm2": _r4(col["overlap_mm2"]),
                "x": _r4(cx_m),
                "y": _r4(cy_m),
            }
            body_3d_overlaps.append(rec)
            _add_finding(
                "error",
                "BODY_3D_OVERLAP",
                f"3D body overlap: {ra} & {rb}",
                f"3D envelope overlap area {rec['overlap_mm2']:.3f} mm^2 on {rec['side']}",
                rec["x"],
                rec["y"],
                rec["side"],
                ref=f"{ra},{rb}",
            )

    # Out-of-board check (> 0.15 mm protrusion; connector overhang <= 4.0 mm is info)
    out_of_board_errors: list[dict[str, Any]] = []
    edge_connector_overhangs: list[dict[str, Any]] = []
    edge_clearance_warnings: list[dict[str, Any]] = []
    if outline_poly is not None:
        tol_poly = outline_poly.buffer(0.15)
        for info in comps_info.values():
            body = info["poly"]
            if not tol_poly.contains(body):
                outside = body.difference(outline_poly)
                if not outside.is_empty and float(outside.area) > 1e-4:
                    out_pts = _iter_geom_coords(outside)
                    if out_pts:
                        protrusion_mm = max(float(outline_poly.distance(Point(px, py))) for px, py in out_pts)
                    else:
                        protrusion_mm = 0.0
                    if protrusion_mm > 0.15:
                        oc = outside.centroid
                        if info["zone"] == "MOUNTING" and outline_poly.contains(Point(info["cx"], info["cy"])):
                            continue
                        rec = {
                            "ref": info["ref"],
                            "zone": info["zone"],
                            "side": info["side"],
                            "protrusion_mm": _r4(protrusion_mm),
                            "outside_area_mm2": _r4(outside.area),
                            "x": _r4(oc.x),
                            "y": _r4(oc.y),
                        }
                        if info["zone"] == "CONNECTOR" and protrusion_mm <= 4.0 and body.intersects(outline_poly):
                            edge_connector_overhangs.append(rec)
                            _add_finding(
                                "info",
                                "EDGE_CONNECTOR_OVERHANG",
                                f"Edge connector overhang: {info['ref']}",
                                f"Connector overhangs board outline by {rec['protrusion_mm']:.2f} mm (allowed <= 4.0 mm)",
                                rec["x"],
                                rec["y"],
                                info["side"],
                                ref=info["ref"],
                            )
                        else:
                            out_of_board_errors.append(rec)
                            _add_finding(
                                "error",
                                "OUT_OF_BOARD",
                                f"Out of board: {info['ref']}",
                                f"Component body extends {rec['protrusion_mm']:.2f} mm beyond board outline",
                                rec["x"],
                                rec["y"],
                                info["side"],
                                ref=info["ref"],
                            )
                        continue
            if edge_clearance_mm > 0 and info["zone"] not in ("CONNECTOR", "MOUNTING"):
                edist = float(body.distance(outline_poly.exterior))
                if edist < float(edge_clearance_mm) - 1e-6:
                    c_pt = body.centroid
                    edge_clearance_warnings.append(
                        {
                            "ref": info["ref"],
                            "side": info["side"],
                            "edge_dist_mm": _r4(edist),
                            "min_required_mm": _r4(edge_clearance_mm),
                            "x": _r4(c_pt.x),
                            "y": _r4(c_pt.y),
                        }
                    )
                    _add_finding(
                        "warning",
                        "EDGE_CLEARANCE",
                        f"Close to board edge: {info['ref']}",
                        f"Body is {edist:.2f} mm from outline (< {edge_clearance_mm:.2f} mm)",
                        c_pt.x,
                        c_pt.y,
                        info["side"],
                        ref=info["ref"],
                    )
    out_of_board_errors.sort(key=lambda r: (-r["protrusion_mm"], r["ref"]))

    # Mounting hole screw-head keepout intrusions (both sides for TH/NPTH, same-side for SMD nuts)
    mounting_holes = _collect_mounting_holes(board_norm, comps_info, pads_by_ref, hole_head_diameter_mm)
    mounting_hole_intrusions: list[dict[str, Any]] = []
    for hole in mounting_holes:
        hpoly = hole["poly"]
        for ref_i in sorted(comps_info.keys()):
            info = comps_info[ref_i]
            if info["zone"] == "MOUNTING" or info["ref"] == hole["ref"]:
                continue
            if not hole.get("is_th_keepout", True) and hole.get("side") in ("TOP", "BOT") and info["side"] != hole["side"]:
                continue
            if not info["poly"].intersects(hpoly):
                continue
            inter = info["poly"].intersection(hpoly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "hole_ref": hole["ref"],
                "ref": info["ref"],
                "side": info["side"],
                "drill_mm": _r4(hole["drill_mm"]),
                "keepout_diameter_mm": _r4(hole["keepout_d"]),
                "overlap_mm2": _r4(area),
                "center_dist_mm": _r4(math.hypot(info["cx"] - hole["x"], info["cy"] - hole["y"])),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            mounting_hole_intrusions.append(rec)
            _add_finding(
                "error",
                "MOUNTING_HOLE_INTRUSION",
                f"Screw-head keepout intrusion: {info['ref']} vs {hole['ref']}",
                f"Body intrudes Ø{rec['keepout_diameter_mm']:.1f} mm keepout around {hole['ref']} ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )
    mounting_hole_intrusions.sort(key=lambda r: (-r["overlap_mm2"], r["hole_ref"], r["ref"]))

    # Fastener envelope audit (head-to-head overlap, board-edge protrusion, connector clearance)
    fastener_envelope = _compute_fastener_envelope(mounting_holes, comps_info, outline_poly)
    for ov in fastener_envelope["head_overlaps"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener head overlap: {ov['ref_a']} & {ov['ref_b']}",
            f"Same-side ({ov['side']}) fastener heads overlap by {ov['overlap_mm']:.2f} mm (center dist {ov['center_dist_mm']:.2f} mm < sum radii {ov['sum_radii_mm']:.2f} mm)",
            ov["x"],
            ov["y"],
            ov["side"],
            ref=f"{ov['ref_a']},{ov['ref_b']}",
        )
    for pr in fastener_envelope["head_protrusions"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener head overhangs board: {pr['ref']}",
            f"Ø{pr['head_dia_mm']:.1f} mm fastener head protrudes {pr['protrusion_mm']:.2f} mm past board outline",
            pr["x"],
            pr["y"],
            pr["side"],
            ref=pr["ref"],
        )
    for cc in fastener_envelope["connector_clearances"]:
        _add_finding(
            "warning",
            "FASTENER_ENVELOPE",
            f"Fastener close to connector: {cc['fastener_ref']} vs {cc['connector_ref']}",
            f"Fastener head clearance to {cc['connector_ref']} is {cc['gap_mm']:.2f} mm (< {cc['min_required_mm']:.2f} mm)",
            cc["x"],
            cc["y"],
            cc["side"],
            ref=f"{cc['fastener_ref']},{cc['connector_ref']}",
        )

    # Component keepout & internal board cutout intrusions
    keepout_polys_render: list[dict[str, Any]] = []
    cutout_polys_render: list[Polygon] = []
    keepout_intrusions: list[dict[str, Any]] = []

    for ko_idx, ko in enumerate(board.get("keepouts") or []):
        if not isinstance(ko, dict):
            continue
        ko_poly = _poly_from_spec(ko.get("poly") or ko.get("pts"))
        if ko_poly is None:
            continue
        ko_id = str(ko.get("id") or f"ko_{ko_idx}")
        ko_layer = str(ko.get("layer") or "MULTI").upper()
        p_types = {str(x).upper() for x in (ko.get("prohibit_types") or []) if str(x).strip()}
        is_comp_keepout = (
            not p_types
            or bool(p_types & {"COMPONENT", "COMPONENTS", "ALL", "PART", "PLACE", "PLACEMENT", "KEEPOUT"})
            or "COMPONENT" in ko_layer
        )
        if not is_comp_keepout:
            continue
        if any(tok in ko_layer for tok in ("COMPONENT", "ALL", "MULTI", "*")):
            target_sides = {"TOP", "BOT"}
        elif "TOP" in ko_layer and "BOT" not in ko_layer:
            target_sides = {"TOP"}
        elif "BOT" in ko_layer and "TOP" not in ko_layer:
            target_sides = {"BOT"}
        else:
            # Ignore inner-copper-only layers unless explicitly prohibited for components
            if not (p_types & {"COMPONENT", "COMPONENTS", "ALL", "PART", "PLACE", "PLACEMENT"}):
                continue
            target_sides = {"TOP", "BOT"}

        keepout_polys_render.append({"id": ko_id, "layer": ko_layer, "poly": ko_poly})
        for info in comps_info.values():
            if info["zone"] == "MOUNTING" or info["side"] not in target_sides:
                continue
            if not info["poly"].intersects(ko_poly):
                continue
            inter = info["poly"].intersection(ko_poly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "kind": "KEEPOUT_INTRUSION",
                "keepout_id": ko_id,
                "keepout_layer": ko_layer,
                "ref": info["ref"],
                "side": info["side"],
                "overlap_mm2": _r4(area),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            keepout_intrusions.append(rec)
            _add_finding(
                "error",
                "KEEPOUT_INTRUSION",
                f"Keepout intrusion: {info['ref']} in {ko_id}",
                f"Component body intrudes {ko_layer} keepout ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )

    for c_idx, raw_cut in enumerate(board.get("cutouts") or []):
        cpoly = _poly_from_spec(raw_cut)
        if cpoly is None:
            continue
        cutout_polys_render.append(cpoly)
        cut_id = f"cutout_{c_idx}"
        for info in comps_info.values():
            if info["zone"] == "MOUNTING":
                continue
            if not info["poly"].intersects(cpoly):
                continue
            inter = info["poly"].intersection(cpoly)
            area = float(inter.area) if not inter.is_empty else 0.0
            if area <= 0.01:
                continue
            ic = inter.centroid
            rec = {
                "kind": "CUTOUT_INTRUSION",
                "keepout_id": cut_id,
                "keepout_layer": "CUTOUT",
                "ref": info["ref"],
                "side": info["side"],
                "overlap_mm2": _r4(area),
                "x": _r4(ic.x),
                "y": _r4(ic.y),
            }
            keepout_intrusions.append(rec)
            _add_finding(
                "error",
                "CUTOUT_INTRUSION",
                f"Cutout intrusion: {info['ref']} over {cut_id}",
                f"Component body overlaps internal board cutout ({rec['overlap_mm2']:.3f} mm^2)",
                rec["x"],
                rec["y"],
                info["side"],
                ref=info["ref"],
            )

    hard_collision_total = (
        len(body_overlaps)
        + len(body_3d_overlaps)
        + len(out_of_board_errors)
        + len(mounting_hole_intrusions)
        + len(keepout_intrusions)
    )
    hard_gate_passed = hard_collision_total == 0

    mechanical = {
        "body_overlaps": body_overlaps,
        "body_3d_overlaps": body_3d_overlaps,
        "out_of_board": out_of_board_errors,
        "edge_connector_overhangs": edge_connector_overhangs,
        "edge_clearance_warnings": edge_clearance_warnings,
        "mounting_hole_intrusions": mounting_hole_intrusions,
        "fastener_envelope": fastener_envelope,
        "keepout_intrusions": keepout_intrusions,
        "skipped_dnp_refs": skipped_dnp_refs,
        "hard_collision_total": hard_collision_total,
        "hard_gate_passed": hard_gate_passed,
    }

    # ------------------------------------------------------------------
    # Dimension 2: Routability Metrics
    # ------------------------------------------------------------------
    routability, mst_edges, tight_gap_pairs, diff_nets = _compute_routability(
        board_norm,
        all_pads,
        active_refs,
        comps_info,
        outline_poly,
        min_courtyard_gap_mm,
        density_target_pct,
        overlapping_pairs,
    )
    for tg in tight_gap_pairs:
        _add_finding(
            "warning",
            "TIGHT_GAP",
            f"Tight gap: {tg['ref_a']} & {tg['ref_b']}",
            f"Rework gap {tg['gap_mm']:.3f} mm < {tg['min_required_mm']:.3f} mm on {tg['side']}",
            tg["x"],
            tg["y"],
            tg["side"],
            ref=f"{tg['ref_a']},{tg['ref_b']}",
        )

    # ------------------------------------------------------------------
    # Dimension 3: Hardware Engineering Partitioning
    # ------------------------------------------------------------------
    engineering = _compute_engineering(
        comps_info,
        pads_by_ref,
        all_pads,
        diff_nets,
        outline_poly,
        body_db,
        pl,
        decap_max_mm,
        xtal_max_mm,
        rf_noise_min_mm,
    )
    for dv in engineering["decap_violations"]:
        info = comps_info.get(dv["ref"])
        _add_finding(
            "warning",
            "DECAP_TOO_FAR",
            f"Decap far from IC: {dv['ref']} ({dv['rail']})",
            f"{dv['dist_mm']:.2f} mm from nearest {dv['nearest_ic']} pad (> {dv['limit_mm']:.2f} mm)",
            dv["x"],
            dv["y"],
            info["side"] if info else "TOP",
            ref=dv["ref"],
            net=dv["rail"],
        )
    for cd in engineering["clock_details"]:
        if not cd["within_limit"] and cd["dist_to_ic_mm"] is not None:
            info = comps_info.get(cd["ref"])
            _add_finding(
                "warning",
                "CLOCK_TOO_FAR",
                f"Clock far from IC: {cd['ref']}",
                f"{cd['dist_to_ic_mm']:.2f} mm from {cd['nearest_ic']} (> {cd['limit_mm']:.2f} mm)",
                info["cx"] if info else 0.0,
                info["cy"] if info else 0.0,
                info["side"] if info else "TOP",
                ref=cd["ref"],
                net=",".join(cd["shared_nets"][:3]),
            )
    for iv in engineering["isolation_violations"]:
        info = comps_info.get(iv["sens_ref"])
        _add_finding(
            "warning",
            "RF_POWER_ISOLATION",
            f"Isolation violation: {iv['sens_ref']} vs {iv['power_ref']}",
            f"{iv['sens_zone']} part is {iv['dist_mm']:.2f} mm from switching power (< {iv['min_required_mm']:.2f} mm)",
            iv["x"],
            iv["y"],
            info["side"] if info else "TOP",
            ref=f"{iv['sens_ref']},{iv['power_ref']}",
        )

    shadow = engineering["connector_backside_shadow"]
    for sv in shadow["active_violations"]:
        th_note = (
            f", min dist to TH slot {sv['min_th_dist_mm']:.2f} mm"
            if sv["min_th_dist_mm"] is not None
            else ""
        )
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Active part under connector shadow: {sv['ref']} under {sv['connector_ref']}",
            f"{sv['side']} active part ({sv['zone']}) overlaps {sv['overlap_ratio'] * 100:.1f}% ({sv['overlap_mm2']:.2f} mm^2) beneath {sv['connector_side']} connector {sv['connector_ref']}{th_note}",
            sv["x"],
            sv["y"],
            sv["side"],
            ref=f"{sv['ref']},{sv['connector_ref']}",
        )
    for tv in shadow["th_clearance_violations"]:
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Backside part too close to connector TH slot: {tv['ref']} under {tv['connector_ref']}",
            f"{tv['side']} part {tv['ref']} is {tv['min_th_dist_mm']:.2f} mm from {tv['connector_ref']} TH mounting slot (< {tv['min_required_mm']:.2f} mm)",
            tv["x"],
            tv["y"],
            tv["side"],
            ref=f"{tv['ref']},{tv['connector_ref']}",
        )
    for ds in shadow["dense_shadow_violations"]:
        _add_finding(
            "warning",
            "CONNECTOR_BACKSIDE_SHADOW",
            f"Dense component cluster under connector: {ds['connector_ref']}",
            f"{ds['shadow_comp_count']} opposite-side parts cover {ds['shadow_area_ratio'] * 100:.1f}% ({ds['shadow_area_mm2']:.2f} mm^2) of {ds['connector_ref']} backside projection",
            ds["x"],
            ds["y"],
            "BOT" if ds["connector_side"] == "TOP" else "TOP",
            ref=ds["connector_ref"],
        )

    tp_stubs = engineering["fixed_tp_stubs"]
    for tpv in tp_stubs["violations"]:
        speed_lbl = "high-speed/diff" if tpv["is_high_speed"] else "signal/power"
        _add_finding(
            "warning",
            "FIXED_TP_STUB",
            f"Long fixed TP stub: {tpv['tp_id']} ({tpv['net']})",
            f"Fixed {speed_lbl} test point {tpv['tp_id']} is {tpv['stub_mm']:.2f} mm from nearest active pad {tpv['nearest_ref']}.{tpv['nearest_pin']} (> {tpv['limit_mm']:.1f} mm)",
            tpv["x"],
            tpv["y"],
            tpv["side"],
            ref=tpv["tp_id"],
            net=tpv["net"],
        )

    balance = engineering["board_balance"]
    if balance["imbalanced"]:
        bc_pt = balance["weighted_centroid_mm"] or balance["board_center_mm"]
        _add_finding(
            "warning",
            "BOARD_BALANCE",
            f"Severe board imbalance with double-sided stacking ({balance['max_empty_band_frac'] * 100:.1f}% empty)",
            f"Largest contiguous empty {balance['empty_band_axis'] or ''} band is {balance['max_empty_band_frac'] * 100:.1f}% while {balance['opposite_side_overlap_count']} opposite-side overlaps ({balance['active_opposite_overlap_count']} active/LED) exist; centroid offset {balance['centroid_offset_mm']:.2f} mm",
            bc_pt[0],
            bc_pt[1],
            "TOP",
        )

    # ------------------------------------------------------------------
    # Composite Score (0 - 100)
    # ------------------------------------------------------------------
    score = 100.0
    score -= min(60.0, 15.0 * hard_collision_total)
    score -= min(10.0, 1.0 * len(tight_gap_pairs))
    if routability["max_side_density_pct"] > density_target_pct:
        score -= min(10.0, (routability["max_side_density_pct"] - density_target_pct) * 0.5)
    if engineering["decap_total"] > 0:
        score -= 10.0 * (1.0 - engineering["decap_within_limit"] / engineering["decap_total"])
    if engineering["clock_total"] > 0:
        score -= 8.0 * (1.0 - engineering["clock_within_limit"] / engineering["clock_total"])
    if not engineering["isolation_ok"]:
        score -= min(8.0, 4.0 * len(engineering["isolation_violations"]))
    if engineering["edge_connectors_total"] > 0:
        score -= 6.0 * (1.0 - engineering["edge_aligned_count"] / engineering["edge_connectors_total"])
        score -= min(4.0, 2.0 * engineering["corridor_blocked_count"])
    pf_score = engineering["power_flow_score"]
    if pf_score is not None and pf_score < 0.5:
        score -= (0.5 - pf_score) * 8.0
    if routability["ratsnest_crossings"] > 0 and routability["multipin_net_count"] > 0:
        score -= min(6.0, (routability["ratsnest_crossings"] / routability["multipin_net_count"]) * 1.5)
    # New V2 blind-spot penalties
    score -= min(18.0, 6.0 * len(shadow["active_violations"]))
    score -= min(6.0, 2.0 * len(shadow["th_clearance_violations"]))
    score -= min(8.0, 4.0 * len(shadow["dense_shadow_violations"]))
    tp_pen = sum(5.0 if v["is_high_speed"] else 2.5 for v in tp_stubs["violations"])
    score -= min(15.0, tp_pen)
    if balance["imbalanced"]:
        score -= min(10.0, 6.0 + 0.5 * max(0, balance["opposite_side_overlap_count"] - 2))
    fe_pen = (
        3.0 * len(fastener_envelope["head_overlaps"])
        + 2.0 * len(fastener_envelope["head_protrusions"])
        + 2.0 * len(fastener_envelope["connector_clearances"])
    )
    score -= min(10.0, fe_pen)
    score_100 = round(max(0.0, min(100.0, score)), 2)

    # ------------------------------------------------------------------
    # Dimension 4: Reference Comparison (optional, DNP-aligned)
    # ------------------------------------------------------------------
    vs_reference: dict[str, Any] | None = None
    if ref_board is not None:
        ref_rep, ref_ctx = _audit_placement_core(
            ref_board,
            placements=None,
            ref_board=None,
            body_db=body_db,
            min_courtyard_gap_mm=min_courtyard_gap_mm,
            edge_clearance_mm=edge_clearance_mm,
            hole_head_diameter_mm=hole_head_diameter_mm,
            decap_max_mm=decap_max_mm,
            xtal_max_mm=xtal_max_mm,
            rf_noise_min_mm=rf_noise_min_mm,
            density_target_pct=density_target_pct,
        )

        def _ratio(cur_v: float, ref_v: float) -> float | None:
            if ref_v > 1e-6:
                return _r4(cur_v / ref_v)
            if cur_v <= 1e-6:
                return 1.0
            return None

        r_rout = ref_rep["routability"]
        r_eng = ref_rep["engineering"]
        r_mech = ref_rep["mechanical"]
        decap_delta = None
        if engineering["decap_avg_mm"] is not None and r_eng["decap_avg_mm"] is not None:
            decap_delta = _r4(engineering["decap_avg_mm"] - r_eng["decap_avg_mm"])

        ref_comps_raw = _board_comps(ref_board)
        ref_active_refs = set(ref_ctx["comps_info"].keys())
        ref_all_non_free = {str(r) for r in ref_comps_raw.keys() if not str(r).startswith("_")}
        cand_all_non_free = {str(r) for r in comps_raw.keys() if not str(r).startswith("_")}

        matched_active_refs = active_refs & ref_active_refs
        all_shared_refs = cand_all_non_free & ref_all_non_free
        dnp_mismatch_count = len(active_refs ^ ref_active_refs)
        combined_diff_nets = diff_nets | set(ref_ctx.get("diff_nets") or ())

        def _aligned_block(target_refs: set[str]) -> dict[str, Any]:
            cb, cw, cm, cc, _ = _compute_net_hpwl_and_crossings(all_pads, target_refs, combined_diff_nets)
            rb, rw, rm, rc, _ = _compute_net_hpwl_and_crossings(ref_ctx["all_pads"], target_refs, combined_diff_nets)
            c_tot = cb["diff_pair"] + cb["clock"] + cb["analog"] + cb["power"] + cb["signal"]
            r_tot = rb["diff_pair"] + rb["clock"] + rb["analog"] + rb["power"] + rb["signal"]
            return {
                "component_count": len(target_refs),
                "cand_multipin_net_count": cm,
                "ref_multipin_net_count": rm,
                "cand_hpwl_mm": _r4(c_tot),
                "ref_hpwl_mm": _r4(r_tot),
                "hpwl_ratio": _ratio(c_tot, r_tot),
                "cand_weighted_hpwl_mm": _r4(cw),
                "ref_weighted_hpwl_mm": _r4(rw),
                "weighted_hpwl_ratio": _ratio(cw, rw),
                "cand_crossings": cc,
                "ref_crossings": rc,
                "crossings_ratio": _ratio(float(cc), float(rc)),
            }

        matched_active_cmp = _aligned_block(matched_active_refs)
        all_components_cmp = _aligned_block(all_shared_refs)

        if matched_active_refs:
            top_hpwl_ratio = matched_active_cmp["hpwl_ratio"]
            top_whpwl_ratio = matched_active_cmp["weighted_hpwl_ratio"]
            top_cross_ratio = matched_active_cmp["crossings_ratio"]
        else:
            top_hpwl_ratio = _ratio(routability["total_hpwl_mm"], r_rout["total_hpwl_mm"])
            top_whpwl_ratio = _ratio(routability["weighted_hpwl_mm"], r_rout["weighted_hpwl_mm"])
            top_cross_ratio = _ratio(float(routability["ratsnest_crossings"]), float(r_rout["ratsnest_crossings"]))

        vs_reference = {
            "dnp_aligned": True,
            "dnp_mismatch_count": dnp_mismatch_count,
            "hpwl_ratio_vs_ref": top_hpwl_ratio,
            "weighted_hpwl_ratio_vs_ref": top_whpwl_ratio,
            "crossings_ratio_vs_ref": top_cross_ratio,
            "matched_active": matched_active_cmp,
            "all_components": all_components_cmp,
            "decap_avg_delta_mm": decap_delta,
            "density_delta_pct": round(routability["max_side_density_pct"] - r_rout["max_side_density_pct"], 2),
            "hard_collision_delta": hard_collision_total - r_mech["hard_collision_total"],
            "score_delta": round(score_100 - ref_rep["score_100"], 2),
            "ref_summary": {
                "score_100": ref_rep["score_100"],
                "hard_gate_passed": ref_rep["hard_gate_passed"],
                "hard_collision_total": r_mech["hard_collision_total"],
                "total_hpwl_mm": r_rout["total_hpwl_mm"],
                "weighted_hpwl_mm": r_rout["weighted_hpwl_mm"],
                "ratsnest_crossings": r_rout["ratsnest_crossings"],
                "max_side_density_pct": r_rout["max_side_density_pct"],
                "decap_within_limit": r_eng["decap_within_limit"],
                "decap_total": r_eng["decap_total"],
                "decap_avg_mm": r_eng["decap_avg_mm"],
            },
        }

    report: dict[str, Any] = {
        "hard_gate_passed": hard_gate_passed,
        "score_100": score_100,
        "component_count": len(comps_info),
        "skipped_dnp_count": len(skipped_dnp_refs),
        "mechanical": mechanical,
        "routability": routability,
        "engineering": engineering,
        "vs_reference": vs_reference,
        "findings": findings,
        "zones": zones,
    }
    ctx = {
        "outline_poly": outline_poly,
        "comps_info": comps_info,
        "mounting_holes": mounting_holes,
        "keepouts": keepout_polys_render,
        "cutouts": cutout_polys_render,
        "mst_edges": mst_edges,
        "tight_gap_pairs": tight_gap_pairs,
        "all_pads": all_pads,
        "diff_nets": diff_nets,
    }
    return report, ctx


def audit_placement(
    board: dict[str, Any],
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    min_courtyard_gap_mm: float = 0.25,
    edge_clearance_mm: float = 0.25,
    hole_head_diameter_mm: float = 4.5,
    decap_max_mm: float = 3.0,
    xtal_max_mm: float = 6.0,
    rf_noise_min_mm: float = 6.0,
    density_target_pct: float = 60.0,
) -> dict[str, Any]:
    """Run multi-dimensional zero-trust placement audit on a ``board.json`` dictionary."""
    report, _ctx = _audit_placement_core(
        board,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        min_courtyard_gap_mm=min_courtyard_gap_mm,
        edge_clearance_mm=edge_clearance_mm,
        hole_head_diameter_mm=hole_head_diameter_mm,
        decap_max_mm=decap_max_mm,
        xtal_max_mm=xtal_max_mm,
        rf_noise_min_mm=rf_noise_min_mm,
        density_target_pct=density_target_pct,
    )
    return report


# ----------------------------------------------------------------------
# Headless Visual Side-by-Side Comparison & Congestion Heatmap Renderer
# ----------------------------------------------------------------------

def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in ("arial.ttf", "DejaVuSans.ttf", "msyh.ttc", "LiberationSans-Regular.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_dashed_segment(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    fill: tuple[int, ...],
    width: int = 1,
    dash_px: float = 6.0,
    gap_px: float = 4.0,
) -> None:
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length < 1e-3:
        return
    ux, uy = dx / length, dy / length
    pos = 0.0
    step = max(1.0, dash_px + gap_px)
    while pos < length:
        end = min(length, pos + dash_px)
        draw.line(
            [(p0[0] + ux * pos, p0[1] + uy * pos), (p0[0] + ux * end, p0[1] + uy * end)],
            fill=fill,
            width=width,
        )
        pos += step


def _draw_dashed_poly(
    draw: ImageDraw.ImageDraw,
    pts: list[tuple[float, float]],
    fill: tuple[int, ...],
    width: int = 1,
    dash_px: float = 6.0,
    gap_px: float = 4.0,
) -> None:
    n = len(pts)
    if n < 2:
        return
    for i in range(n):
        _draw_dashed_segment(draw, pts[i], pts[(i + 1) % n], fill=fill, width=width, dash_px=dash_px, gap_px=gap_px)


def _draw_hatched_poly(
    img_overlay: Image.Image,
    pts: list[tuple[float, float]],
    fill_rgba: tuple[int, int, int, int],
    hatch_rgba: tuple[int, int, int, int],
    outline_rgba: tuple[int, int, int, int],
    step_px: int = 8,
) -> None:
    if len(pts) < 3:
        return
    d = ImageDraw.Draw(img_overlay)
    d.polygon(pts, fill=fill_rgba, outline=outline_rgba)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    minx, maxx = int(math.floor(min(xs))), int(math.ceil(max(xs)))
    miny, maxy = int(math.floor(min(ys))), int(math.ceil(max(ys)))
    if maxx - minx < 2 or maxy - miny < 2:
        return
    mask = Image.new("L", img_overlay.size, 0)
    md = ImageDraw.Draw(mask)
    md.polygon(pts, fill=255)
    hatch = Image.new("RGBA", img_overlay.size, (0, 0, 0, 0))
    hd = ImageDraw.Draw(hatch)
    h = maxy - miny
    for x in range(minx - h, maxx + h, max(4, step_px)):
        hd.line([(x, miny), (x + h, maxy)], fill=hatch_rgba, width=1)
    masked = Image.new("RGBA", img_overlay.size, (0, 0, 0, 0))
    masked.paste(hatch, (0, 0), mask)
    img_overlay.alpha_composite(masked)


def _scene_bounds(ctx: dict[str, Any]) -> tuple[float, float, float, float]:
    geoms: list[Any] = []
    if ctx["outline_poly"] is not None:
        geoms.append(ctx["outline_poly"])
    for info in ctx["comps_info"].values():
        geoms.append(info["poly"])
    for mh in ctx["mounting_holes"]:
        geoms.append(mh["poly"])
    for cut in ctx["cutouts"]:
        geoms.append(cut)
    if not geoms:
        return (-10.0, -10.0, 10.0, 10.0)
    minx = min(g.bounds[0] for g in geoms)
    miny = min(g.bounds[1] for g in geoms)
    maxx = max(g.bounds[2] for g in geoms)
    maxy = max(g.bounds[3] for g in geoms)
    pad = max(2.0, 0.05 * max(maxx - minx, maxy - miny, 1.0))
    return (minx - pad, miny - pad, maxx + pad, maxy + pad)


def _render_single_panel(
    title: str,
    report: dict[str, Any],
    ctx: dict[str, Any],
    *,
    panel_w: int,
    panel_h: int,
    scale: float,
    bounds: tuple[float, float, float, float],
    show_ratsnest: bool,
    delta_text: str = "",
) -> Image.Image:
    header_h = 46
    kpi_h = 48
    canvas_h = max(120, panel_h - header_h - kpi_h)
    margin = 16

    minx, miny, maxx, maxy = bounds
    bw = max(maxx - minx, 1e-3)
    bh = max(maxy - miny, 1e-3)
    ox = margin + (panel_w - 2 * margin - bw * scale) * 0.5
    oy = header_h + margin + (canvas_h - 2 * margin - bh * scale) * 0.5

    def to_px(x: float, y: float) -> tuple[float, float]:
        return (ox + (x - minx) * scale, oy + (maxy - y) * scale)

    base = Image.new("RGBA", (panel_w, panel_h), (15, 23, 42, 255))  # #0F172A
    overlay = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    db = ImageDraw.Draw(base)
    do = ImageDraw.Draw(overlay)

    # Header bar
    db.rectangle([0, 0, panel_w, header_h], fill=(30, 41, 59, 255))
    db.line([(0, header_h), (panel_w, header_h)], fill=(51, 65, 85, 255), width=1)
    f_title = _load_font(16)
    f_sub = _load_font(12)
    f_tiny = _load_font(10)
    db.text((14, 12), title, fill=(241, 245, 249, 255), font=f_title)
    gate_ok = bool(report["hard_gate_passed"])
    badge_txt = "GATE PASS" if gate_ok else f"FAIL ({report['mechanical']['hard_collision_total']})"
    badge_bg = (22, 101, 52, 255) if gate_ok else (153, 27, 27, 255)
    badge_fg = (187, 247, 208, 255) if gate_ok else (254, 202, 202, 255)
    bw_px = max(78, len(badge_txt) * 7 + 16)
    bx0 = panel_w - bw_px - 12
    db.rounded_rectangle([bx0, 10, bx0 + bw_px, 34], radius=6, fill=badge_bg)
    db.text((bx0 + 9, 15), badge_txt, fill=badge_fg, font=f_sub)

    # Subtle engineering grid inside board viewport
    grid_step = 5.0 if max(bw, bh) <= 80.0 else 10.0
    gx = math.floor(minx / grid_step) * grid_step
    while gx <= maxx:
        px, _ = to_px(gx, 0.0)
        if 4 < px < panel_w - 4:
            db.line([(px, header_h + 2), (px, header_h + canvas_h - 2)], fill=(23, 35, 56, 255), width=1)
        gx += grid_step
    gy = math.floor(miny / grid_step) * grid_step
    while gy <= maxy:
        _, py = to_px(0.0, gy)
        if header_h + 2 < py < header_h + canvas_h - 2:
            db.line([(4, py), (panel_w - 4, py)], fill=(23, 35, 56, 255), width=1)
        gy += grid_step

    # Board outline
    if ctx["outline_poly"] is not None:
        opolys = (
            list(ctx["outline_poly"].geoms)
            if hasattr(ctx["outline_poly"], "geoms")
            else [ctx["outline_poly"]]
        )
        for op in opolys:
            ext_pts = [to_px(x, y) for x, y in op.exterior.coords]
            if len(ext_pts) >= 3:
                do.polygon(ext_pts, fill=(20, 42, 38, 220), outline=(148, 163, 184, 240))
                do.line(ext_pts + [ext_pts[0]], fill=(203, 213, 225, 255), width=2)

    # Cutouts (hatched dark openings)
    for cpoly in ctx["cutouts"]:
        parts = list(cpoly.geoms) if hasattr(cpoly, "geoms") else [cpoly]
        for cp in parts:
            pts = [to_px(x, y) for x, y in cp.exterior.coords]
            _draw_hatched_poly(
                overlay,
                pts,
                fill_rgba=(2, 6, 23, 235),
                hatch_rgba=(71, 85, 105, 180),
                outline_rgba=(148, 163, 184, 220),
                step_px=7,
            )

    # Component keepouts
    for ko in ctx["keepouts"]:
        kp = ko["poly"]
        parts = list(kp.geoms) if hasattr(kp, "geoms") else [kp]
        for part in parts:
            pts = [to_px(x, y) for x, y in part.exterior.coords]
            _draw_hatched_poly(
                overlay,
                pts,
                fill_rgba=(190, 18, 60, 42),
                hatch_rgba=(244, 63, 94, 95),
                outline_rgba=(244, 63, 94, 180),
                step_px=8,
            )

    # Mounting holes / screw-head keepout rings
    for mh in ctx["mounting_holes"]:
        hp = mh["poly"]
        parts = list(hp.geoms) if hasattr(hp, "geoms") else [hp]
        for part in parts:
            ring_pts = [to_px(x, y) for x, y in list(part.exterior.coords)[:-1]]
            do.polygon(ring_pts, fill=(148, 163, 184, 42))
            _draw_dashed_poly(do, ring_pts, fill=(203, 213, 225, 200), width=1, dash_px=5.0, gap_px=3.0)
        cx_p, cy_p = to_px(mh["x"], mh["y"])
        dr_px = max(2.0, (mh["drill_mm"] * 0.5) * scale)
        do.ellipse(
            [cx_p - dr_px, cy_p - dr_px, cx_p + dr_px, cy_p + dr_px],
            fill=(2, 6, 23, 255),
            outline=(148, 163, 184, 255),
            width=1,
        )

    base.alpha_composite(overlay)
    comp_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    dc = ImageDraw.Draw(comp_layer)

    # Component footprints: draw BOT first, then TOP on top for clear layering
    for draw_side in ("BOT", "TOP"):
        for info in ctx["comps_info"].values():
            if info["side"] != draw_side or info["zone"] == "MOUNTING":
                continue
            hex_c = ZONE_PALETTE.get(info["zone"], "#CBD5E1")
            fill_alpha = 72 if draw_side == "BOT" else 118
            border_alpha = 185 if draw_side == "BOT" else 245
            poly = info["poly"]
            parts = list(poly.geoms) if hasattr(poly, "geoms") else [poly]
            for part in parts:
                pts = [to_px(x, y) for x, y in list(part.exterior.coords)[:-1]]
                if len(pts) < 3:
                    continue
                dc.polygon(pts, fill=_hex_to_rgba(hex_c, fill_alpha))
                if draw_side == "BOT":
                    _draw_dashed_poly(dc, pts, fill=_hex_to_rgba(hex_c, border_alpha), width=1, dash_px=4.0, gap_px=3.0)
                else:
                    dc.line(pts + [pts[0]], fill=_hex_to_rgba(hex_c, border_alpha), width=2)

    base.alpha_composite(comp_layer)

    # Subtle ratsnest MST overlay
    if show_ratsnest and ctx["mst_edges"]:
        rn_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
        dr = ImageDraw.Draw(rn_layer)
        rn_colors = {
            "diff_pair": (250, 204, 21, 130),
            "clock": (250, 204, 21, 120),
            "power": (249, 115, 22, 85),
            "analog": (45, 212, 191, 95),
            "signal": (56, 189, 248, 52),
        }
        for edge in ctx["mst_edges"]:
            p0 = to_px(edge["a"][0], edge["a"][1])
            p1 = to_px(edge["b"][0], edge["b"][1])
            w = 2 if edge["bucket"] in ("diff_pair", "clock") else 1
            dr.line([p0, p1], fill=rn_colors.get(edge["bucket"], (56, 189, 248, 52)), width=w)
        base.alpha_composite(rn_layer)

    # Refdes labels on larger parts
    label_layer = Image.new("RGBA", (panel_w, panel_h), (0, 0, 0, 0))
    dl = ImageDraw.Draw(label_layer)
    for info in ctx["comps_info"].values():
        if info["zone"] == "MOUNTING":
            continue
        bx0, by0, bx1, by1 = info["poly"].bounds
        pw = (bx1 - bx0) * scale
        ph = (by1 - by0) * scale
        if max(pw, ph) < 26.0 or min(pw, ph) < 12.0:
            continue
        lx, ly = to_px(0.5 * (bx0 + bx1), 0.5 * (by0 + by1))
        txt = info["ref"]
        dl.text((lx, ly), txt, fill=(248, 250, 252, 235), font=f_tiny, anchor="mm")

    # Highlight hard collisions (red rings/crosshairs) and tight gaps (orange-red rings)
    mech = report["mechanical"]
    hard_pts: list[tuple[float, float]] = []
    for key in ("body_overlaps", "body_3d_overlaps", "out_of_board", "mounting_hole_intrusions", "keepout_intrusions"):
        for rec in mech.get(key, []):
            hard_pts.append((float(rec["x"]), float(rec["y"])))

    for wx, wy in hard_pts:
        px, py = to_px(wx, wy)
        r = 12
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(255, 51, 85, 255), width=3)
        dl.ellipse([px - r - 4, py - r - 4, px + r + 4, py + r + 4], outline=(255, 51, 85, 110), width=2)
        dl.line([(px - r - 6, py), (px + r + 6, py)], fill=(255, 51, 85, 230), width=2)
        dl.line([(px, py - r - 6), (px, py + r + 6)], fill=(255, 51, 85, 230), width=2)

    for tg in ctx["tight_gap_pairs"]:
        px, py = to_px(float(tg["x"]), float(tg["y"]))
        r = 7
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(251, 146, 60, 230), width=2)

    # Highlight connector backside shadow active violations (amber dashed box/ring)
    eng_r = report["engineering"]
    for sv in (eng_r.get("connector_backside_shadow") or {}).get("active_violations", []):
        px, py = to_px(float(sv["x"]), float(sv["y"]))
        r = 9
        dl.ellipse([px - r, py - r, px + r, py + r], outline=(245, 158, 11, 240), width=2)

    # Highlight long fixed TP stubs (magenta dashed vector from TP to nearest active pad)
    for tpv in (eng_r.get("fixed_tp_stubs") or {}).get("violations", []):
        p0 = to_px(float(tpv["x"]), float(tpv["y"]))
        p1 = to_px(float(tpv["target_x"]), float(tpv["target_y"]))
        col = (244, 63, 94, 220) if tpv.get("is_high_speed") else (232, 121, 249, 190)
        _draw_dashed_segment(dl, p0, p1, fill=col, width=2, dash_px=6.0, gap_px=4.0)
        dl.ellipse([p0[0] - 5, p0[1] - 5, p0[0] + 5, p0[1] + 5], outline=col, width=2)

    base.alpha_composite(label_layer)

    # Bottom KPI strip
    y0 = panel_h - kpi_h
    db.rectangle([0, y0, panel_w, panel_h], fill=(30, 41, 59, 255))
    db.line([(0, y0), (panel_w, y0)], fill=(51, 65, 85, 255), width=1)
    rout = report["routability"]
    eng = report["engineering"]
    decap_str = f"{eng['decap_within_limit']}/{eng['decap_total']}"
    line1 = (
        f"HPWL {rout['total_hpwl_mm']:.1f} mm  |  Cross {rout['ratsnest_crossings']}  |  "
        f"Coll {mech['hard_collision_total']}  |  Decap<={eng['decap_limit_mm']:.1f} {decap_str}  |  "
        f"Dens {rout['max_side_density_pct']:.1f}%"
    )
    db.text((12, y0 + 8), line1, fill=(226, 232, 240, 255), font=f_sub)
    line2 = f"Score {report['score_100']:.1f}/100  |  TightGaps {rout['tight_gap_count']}  |  Comps {report['component_count']}"
    if delta_text:
        line2 += f"  |  {delta_text}"
    db.text((12, y0 + 27), line2, fill=(148, 163, 184, 255), font=f_tiny)
    return base


def _render_legend_bar(width: int) -> Image.Image:
    font = _load_font(11)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    entries = [(zone, ZONE_PALETTE[zone]) for zone in ZONE_ORDER]
    row_h = 22
    pad_x = 14
    gap_x = 14
    rows: list[list[tuple[str, str, float]]] = [[]]
    x = float(pad_x)
    for label, hx in [*entries, ("COLLISION", "#FF3355")]:
        txt_w = float(probe.textlength(label, font=font))
        item_w = 17.0 + txt_w + gap_x
        if x + item_w > width - pad_x and rows[-1]:
            rows.append([])
            x = float(pad_x)
        rows[-1].append((label, hx, x))
        x += item_w
    h = 8 + len(rows) * row_h
    bar = Image.new("RGBA", (width, h), (15, 23, 42, 255))
    d = ImageDraw.Draw(bar)
    d.line([(0, 0), (width, 0)], fill=(51, 65, 85, 255), width=1)
    for r_idx, row in enumerate(rows):
        y = 7 + r_idx * row_h
        for label, hx, ix in row:
            if label == "COLLISION":
                d.ellipse([ix, y, ix + 12, y + 12], outline=(255, 51, 85, 255), width=2)
                d.text((ix + 17, y), label, fill=(252, 165, 165, 255), font=font)
            else:
                d.rectangle([ix, y, ix + 12, y + 12], fill=_hex_to_rgba(hx, 235))
                d.text((ix + 17, y), label, fill=(203, 213, 225, 255), font=font)
    return bar


def _heat_color(t: float) -> tuple[int, int, int]:
    """Map normalized congestion ``t in [0, 1]`` to dark-slate -> cyan -> yellow -> red."""
    t = max(0.0, min(1.0, t))
    stops = (
        (0.00, (11, 17, 32)),
        (0.25, (29, 78, 216)),
        (0.50, (6, 182, 212)),
        (0.75, (250, 204, 21)),
        (1.00, (239, 68, 68)),
    )
    for i in range(len(stops) - 1):
        t0, c0 = stops[i]
        t1, c1 = stops[i + 1]
        if t <= t1:
            u = (t - t0) / max(t1 - t0, 1e-6)
            return (
                int(c0[0] + (c1[0] - c0[0]) * u),
                int(c0[1] + (c1[1] - c0[1]) * u),
                int(c0[2] + (c1[2] - c0[2]) * u),
            )
    return stops[-1][1]


def _render_heatmap_png(
    ctx: dict[str, Any],
    report: dict[str, Any],
    out_path: Path,
    *,
    px_per_mm: float = 24.0,
) -> dict[str, Any]:
    bounds = _scene_bounds(ctx)
    minx, miny, maxx, maxy = bounds
    bw = max(maxx - minx, 1e-3)
    bh = max(maxy - miny, 1e-3)
    scale = float(px_per_mm)
    max_dim = max(bw * scale, bh * scale)
    if max_dim > 1600.0:
        scale *= 1600.0 / max_dim
    elif max_dim < 480.0:
        scale *= 480.0 / max_dim

    header_h = 38
    margin = 16
    cw = max(480, int(round(bw * scale)) + 2 * margin)
    ch = max(360, int(round(bh * scale)) + 2 * margin)
    gw = max(64, min(220, cw // 4))
    gh = max(48, min(180, ch // 4))
    grid = [[0.0] * gw for _ in range(gh)]

    def to_grid(x: float, y: float) -> tuple[float, float]:
        gx = ((x - minx) / bw) * (gw - 1)
        gy = ((maxy - y) / bh) * (gh - 1)
        return gx, gy

    # Accumulate weighted MST ratsnest density across the coarse grid
    for edge in ctx["mst_edges"]:
        w = HPWL_WEIGHTS.get(edge["bucket"], 1.0)
        x0, y0 = to_grid(edge["a"][0], edge["a"][1])
        x1, y1 = to_grid(edge["b"][0], edge["b"][1])
        steps = max(2, int(math.ceil(math.hypot(x1 - x0, y1 - y0) * 1.5)))
        for k in range(steps + 1):
            u = k / steps
            ix = int(round(x0 + (x1 - x0) * u))
            iy = int(round(y0 + (y1 - y0) * u))
            if 0 <= ix < gw and 0 <= iy < gh:
                grid[iy][ix] += w

    # Simple separable Gaussian-like 3-tap smoothing pass (2 iterations)
    for _ in range(2):
        tmp = [[0.0] * gw for _ in range(gh)]
        for y in range(gh):
            row = grid[y]
            for x in range(gw):
                acc = row[x] * 0.5
                if x > 0:
                    acc += row[x - 1] * 0.25
                if x + 1 < gw:
                    acc += row[x + 1] * 0.25
                tmp[y][x] = acc
        nxt = [[0.0] * gw for _ in range(gh)]
        for y in range(gh):
            for x in range(gw):
                acc = tmp[y][x] * 0.5
                if y > 0:
                    acc += tmp[y - 1][x] * 0.25
                if y + 1 < gh:
                    acc += tmp[y + 1][x] * 0.25
                nxt[y][x] = acc
        grid = nxt

    peak = max((max(row) for row in grid), default=0.0)
    hm_small = Image.new("RGB", (gw, gh))
    px = hm_small.load()
    for y in range(gh):
        for x in range(gw):
            val = (grid[y][x] / peak) if peak > 1e-9 else 0.0
            px[x, y] = _heat_color(val ** 0.75)

    hm_big = hm_small.resize((cw, ch), Image.Resampling.BICUBIC)
    canvas = Image.new("RGBA", (cw, ch + header_h), (15, 23, 42, 255))
    canvas.paste(hm_big.convert("RGBA"), (0, header_h))
    d = ImageDraw.Draw(canvas)
    d.rectangle([0, 0, cw, header_h], fill=(30, 41, 59, 255))
    d.text(
        (14, 10),
        f"Ratsnest Congestion Heatmap  |  Crossings {report['routability']['ratsnest_crossings']}  |  HPWL {report['routability']['total_hpwl_mm']:.1f} mm",
        fill=(241, 245, 249, 255),
        font=_load_font(14),
    )

    if ctx["outline_poly"] is not None:
        opolys = (
            list(ctx["outline_poly"].geoms)
            if hasattr(ctx["outline_poly"], "geoms")
            else [ctx["outline_poly"]]
        )
        for op in opolys:
            pts = [
                (((x - minx) / bw) * (cw - 1), header_h + ((maxy - y) / bh) * (ch - 1))
                for x, y in op.exterior.coords
            ]
            if len(pts) >= 3:
                d.line(pts + [pts[0]], fill=(248, 250, 252, 220), width=2)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert("RGB").save(out_path, format="PNG")
    return {"path": str(out_path), "width": canvas.width, "height": canvas.height}


def render_placement_comparison(
    board: dict[str, Any],
    output_path: str | Path,
    *,
    placements: dict[str, Any] | None = None,
    ref_board: dict[str, Any] | None = None,
    body_db: dict[str, list[Any]] | None = None,
    heatmap_path: str | Path | None = None,
    px_per_mm: float = 24.0,
    show_ratsnest: bool = True,
    audit_kwargs: dict[str, Any] | None = None,
    title_left: str = "Human Reference Placement",
    title_right: str = "AI Free Placement",
    title_single: str = "Placement Audit",
) -> dict[str, Any]:
    """Render single or side-by-side placement audit PNG (and optional congestion heatmap PNG)."""
    kw = dict(audit_kwargs or {})
    report, ctx = _audit_placement_core(
        board,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        **kw,
    )

    bounds_r = _scene_bounds(ctx)
    rw = max(bounds_r[2] - bounds_r[0], 1e-3)
    rh = max(bounds_r[3] - bounds_r[1], 1e-3)

    if ref_board is not None:
        ref_report, ref_ctx = _audit_placement_core(ref_board, placements=None, ref_board=None, body_db=None, **kw)
        bounds_l = _scene_bounds(ref_ctx)
        lw = max(bounds_l[2] - bounds_l[0], 1e-3)
        lh = max(bounds_l[3] - bounds_l[1], 1e-3)
        max_w_mm = max(lw, rw)
        max_h_mm = max(lh, rh)
    else:
        ref_report = None
        ref_ctx = None
        bounds_l = bounds_r
        max_w_mm = rw
        max_h_mm = rh

    scale = max(2.0, float(px_per_mm))
    max_canvas_dim = max(max_w_mm * scale, max_h_mm * scale)
    if max_canvas_dim > 1600.0:
        scale *= 1600.0 / max_canvas_dim

    header_h = 46
    kpi_h = 48
    margin = 16
    panel_w = max(560, int(math.ceil(max_w_mm * scale)) + 2 * margin)
    panel_h = max(420, int(math.ceil(max_h_mm * scale)) + 2 * margin + header_h + kpi_h)

    if ref_board is not None and ref_report is not None and ref_ctx is not None:
        scale_l = min((panel_w - 2 * margin) / max(bounds_l[2] - bounds_l[0], 1e-3), (panel_h - header_h - kpi_h - 2 * margin) / max(bounds_l[3] - bounds_l[1], 1e-3))
        scale_r = min((panel_w - 2 * margin) / rw, (panel_h - header_h - kpi_h - 2 * margin) / rh)
        unified_scale = min(scale_l, scale_r)
        left_img = _render_single_panel(
            title_left,
            ref_report,
            ref_ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=unified_scale,
            bounds=bounds_l,
            show_ratsnest=show_ratsnest,
        )
        vs = report.get("vs_reference") or {}
        d_parts: list[str] = []
        if vs.get("hpwl_ratio_vs_ref") is not None:
            d_parts.append(f"HPWL {vs['hpwl_ratio_vs_ref']:.2f}x")
        if vs.get("score_delta") is not None:
            d_parts.append(f"Score {vs['score_delta']:+.1f}")
        right_img = _render_single_panel(
            title_right,
            report,
            ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=unified_scale,
            bounds=bounds_r,
            show_ratsnest=show_ratsnest,
            delta_text=" ".join(d_parts),
        )
        sep = 4
        total_w = panel_w * 2 + sep
        legend = _render_legend_bar(total_w)
        out_img = Image.new("RGBA", (total_w, panel_h + legend.height), (51, 65, 85, 255))
        out_img.paste(left_img, (0, 0))
        out_img.paste(right_img, (panel_w + sep, 0))
        out_img.paste(legend, (0, panel_h))
    else:
        single_scale = min((panel_w - 2 * margin) / rw, (panel_h - header_h - kpi_h - 2 * margin) / rh)
        panel_img = _render_single_panel(
            title_single,
            report,
            ctx,
            panel_w=panel_w,
            panel_h=panel_h,
            scale=single_scale,
            bounds=bounds_r,
            show_ratsnest=show_ratsnest,
        )
        legend = _render_legend_bar(panel_w)
        out_img = Image.new("RGBA", (panel_w, panel_h + legend.height), (15, 23, 42, 255))
        out_img.paste(panel_img, (0, 0))
        out_img.paste(legend, (0, panel_h))

    out_p = Path(output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_img.convert("RGB").save(out_p, format="PNG")

    result: dict[str, Any] = {
        "output_path": str(out_p),
        "width": out_img.width,
        "height": out_img.height,
        "side_by_side": ref_board is not None,
        "hard_gate_passed": report["hard_gate_passed"],
        "score_100": report["score_100"],
        "report": report,
    }
    if heatmap_path is not None:
        hm_info = _render_heatmap_png(ctx, report, Path(heatmap_path), px_per_mm=px_per_mm)
        result["heatmap"] = hm_info
    return result
