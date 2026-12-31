"""Cross-board differential pair auditor (``pcbtwin diff-check``).

Supports manual ``P:N`` specifications and automatic naming-based detection
(``D+/D-``, ``*_DP/*_DM``, ``*_D+/*_D-``, ``*_DP/*_DN`` with optional channel
indices, ``*_P/*_N``, ``CANH/CANL``, ``TX+/TX-``, ``RX+/RX-``, ``HDMI_*``,
and clock-stemmed ``CLKOA/CLKOB``, ``CLKA/CLKB``, ``CKA/CKB``, ``CLK_OUT_A/B``).

For each pair it computes:
1. Exact physical end-to-end copper path length along the routed graph (including
   straight tracks, true circular arc lengths, and T-junction interior splits).
2. USB Type-C dual-face electrical matching (``A6 vs A7`` and ``B6 vs B7``) when a
   connector exposes both faces, reporting:
   - ``DIFF_SKEW`` (``HIGH`` for ``|skew| > 0.50 mm``, ``MEDIUM`` for ``0.15 < |skew| <= 0.50 mm``)
   - ``CROSS_FACE_USB_LAUNCH`` (``HIGH`` when one side launches from ``A`` and the
     partner launches from ``B``, creating an illusory near-zero cross-face skew)
   - A/B bridge stub lengths
3. Co-layer edge-to-edge coupling gap distribution (``min`` / ``median`` / ``max`` / ``p95``),
   flagging ``DIFF_DECOUPLED`` when a localized excursion or bulge breaks coupling.
4. Layer-transition via symmetry (``DIFF_VIA_ASYMMETRY`` when ``via_count_p != via_count_n``).
5. Multilayer differential-pair layer-transition return-via proximity
   (``DIFF_RETURN_VIA_MISSING`` when a transition via on a ``>= 4``-layer board with
   ground-domain vias sits farther than ``return_via_max_mm`` from the nearest
   ground-domain via).
"""
from __future__ import annotations

import collections
import heapq
import math
import re
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    _transform_pad_poly,
    arc_polyline,
    board_layers,
    effective_pad_geoms,
    iter_merged_primitives,
    region_polygon,
)

# Ordered pattern list mapping positive-side net name -> regex(es) for partner negative-side net.
_PLUS_MINUS_RE = re.compile(r"^(.*(?:D|TX|RX|CLK|DAT|DATA|MDI\d*|LAN\d*|LVDS\d*|HDMI\d*|ETH\d*|PCIE\d*|USB\d*)[A-Z0-9_]*)\+$", re.IGNORECASE)
_GEN_PLUS_RE = re.compile(r"^(.*[A-Z0-9_])\+$", re.IGNORECASE)
_INFIX_PLUS_MINUS_RE = re.compile(
    r"^((?:[^+]*[_-])?(?:D|I|TX|RX|CLK|CK|DAT|DATA|SDAT|IN|OUT|AIN|DIFF|CAN|LIN|LVDS|HDMI|ETH|MDI|LAN|PCIE|USB|SENSE|SNS|ISNS|VSNS|CH|SIG)\d*)\+([A-Z0-9_][A-Z0-9_]*)$",
    re.IGNORECASE,
)
_INFIX_PIN_SUFFIX_RE = re.compile(
    r"^((?:[^+-]*[_-])?(?:D|I|TX|RX|CLK|CK|DAT|DATA|SDAT|IN|OUT|AIN|DIFF|CAN|LIN|LVDS|HDMI|ETH|MDI|LAN|PCIE|USB|SENSE|SNS|ISNS|VSNS|CH|SIG)\d*)([+-])_([A-Z0-9][A-Z0-9_]*)$",
    re.IGNORECASE,
)
_INFIX_PWR_SFX_RE = re.compile(
    r"^(?:\d+(?:[._V]\d+)?V\d*(?:_|$)|(?:GND|AGND|DGND|PGND|VSS|VDD|VCC|VEE|AVDD|DVDD|PVDD|AVEE|DVEE|VBUS|VBAT|VREF|VIN|VOUT|VSYS|VCORE|VPP|VNN|PWR|RAIL|HV|NC)(?:_|$))",
    re.IGNORECASE,
)
_DP_RE = re.compile(r"^((?:.*_)?)DP(\d*)$", re.IGNORECASE)
_SHORT_DP_RE = re.compile(r"^([A-Z])DP(\d*)$", re.IGNORECASE)
_D_P_RE = re.compile(r"^(.*_)D_P(\d*)$", re.IGNORECASE)
_D_P_BARE_RE = re.compile(r"^D_P(\d*)$", re.IGNORECASE)
_DQS_P_RE = re.compile(r"^(.*DQS\d*)P(\d*)$", re.IGNORECASE)
_FPGA_L_P_RE = re.compile(r"^((?:[A-Z0-9]+[_-])+L\d+)P(\d*)$", re.IGNORECASE)
_IO_L_P_RE = re.compile(r"^(IO_L\d+)P(_[A-Z0-9_]+)?$", re.IGNORECASE)
_SERDES_ROLE_P_RE = re.compile(r"^(.*(?:^|[_-])(?:TX|RX)\d*)P(\d*)$", re.IGNORECASE)
_SERDES_PORT_LETTER_P_RE = re.compile(r"^(.*(?:^|[_-])(?:TX|RX)\d*)P([A-D])$", re.IGNORECASE)
_ROLE_P_RE = re.compile(r"^(.*(?:RX|TX|CK|CLK|IN|OUT|AUX|LANE|SDAT|DATA|DAT|D|CH)\d*)P(\d*)$", re.IGNORECASE)
_TR_P_RE = re.compile(r"^(.*[_-])([TR])P(\d*)$", re.IGNORECASE)
_TR_NON_TRANSCEIVER_STEM_RE = re.compile(
    r"(?:^|[_-])(?:SPK|SPEAKER|HP|HEADPHONE|EAR|BUZ|BEEP|AMP|LOUDSPK)\d*(?:$|[_-])",
    re.IGNORECASE,
)
_NET_ROLE_P_RE = re.compile(
    r"^(.*(?:MDI|ETH|LAN|PHY|SGMII|RGMII|RMII|MII)\d*[_-]?[TR]?)P(\d*)$",
    re.IGNORECASE,
)
_LANE_LETTER_P_RE = re.compile(r"^(.+[_-])([A-D])P(\d*)$", re.IGNORECASE)
_UNDERSCORE_P_RE = re.compile(r"^(.+)_P(\d*)$", re.IGNORECASE)
_UNDERSCORE_POS_RE = re.compile(r"^(.+)_POS(\d*)$", re.IGNORECASE)
_CAN_H_RE = re.compile(r"^(.*(?:CAN|RS485|485)[0-9_]*)H(\d*)$", re.IGNORECASE)
_RS485_AB_RE = re.compile(
    r"^(.*(?:^|[^A-Z0-9])(?:RS[-_]?485|485)[0-9_-]*)A(\d*)$",
    re.IGNORECASE,
)
_CLK_AB_RE = re.compile(
    r"^(.*(?:^|[^A-Z0-9])(?:CLK|CK)(?:(?:_|-)?(?:O|OUT))?\d*(?:_|-)?\d*)A(\d*)$",
    re.IGNORECASE,
)
_TYPEC_PKG_RE = re.compile(r"TYPE.?C|USB.?C", re.IGNORECASE)
_USB_PKG_RE = re.compile(r"USB", re.IGNORECASE)
_TYPEC_SKIP_NET_RE = re.compile(r"^(?:\$|SHIELD\d*$|SHD\d*$|FG\d*$|PE$)", re.IGNORECASE)
_TYPEC_SHIELD_NET_RE = re.compile(r"^(?:SHIELD\d*$|SHD\d*$|FG\d*$|PE$)", re.IGNORECASE)


def _is_typec_receptacle(pkg: str, pads: list[dict[str, Any]] | None = None) -> bool:
    """Return True for USB Type-C receptacles by package name or generic 2+2 pin topology.

    Numeric-pin USB-C footprints lacking a literal ``TYPE-C``/``USB-C`` tag are detected
    structurally when ``pkg`` contains ``USB``, the component has ``>= 10`` pads, and at
    least two distinct non-power/non-GND/non-shield signal nets each appear on exactly two
    pins (dual-face ``D+``/``D-`` symmetry). Non-USB IC/BGA packages are excluded.
    """
    if _TYPEC_PKG_RE.search(pkg or ""):
        return True
    if not pkg or not _USB_PKG_RE.search(pkg) or not pads or len(pads) < 10:
        return False
    net_pins: dict[str, set[str]] = collections.defaultdict(set)
    for pd in pads:
        net = str(pd.get("net") or "").strip()
        if not net or _TYPEC_SKIP_NET_RE.match(net) or _NON_SIGNAL_NET_RE.search(net):
            continue
        pin = str(pd.get("pin") or "").strip().upper()
        if pin:
            net_pins[net].add(pin)
    dup_sig_count = sum(1 for pins in net_pins.values() if len(pins) == 2)
    return dup_sig_count >= 2


def _pair_candidates(net_name: str) -> list[str]:
    """Return ordered negative-partner candidate names for a positive-leg net."""
    cands: list[str] = []

    def _add(cand: str) -> None:
        if cand and cand not in cands:
            cands.append(cand)

    m = _PLUS_MINUS_RE.match(net_name) or _GEN_PLUS_RE.match(net_name)
    if m and not _NON_SIGNAL_NET_RE.search(net_name):
        _add(m.group(1) + "-")
    elif "+" in net_name and not _NON_SIGNAL_NET_RE.search(net_name):
        mi = _INFIX_PLUS_MINUS_RE.match(net_name)
        if mi:
            pre, sfx = mi.group(1), mi.group(2)
            sfx_core = sfx.lstrip("_")
            cand = f"{pre}-{sfx}"
            if (
                sfx_core
                and not _INFIX_PWR_SFX_RE.match(sfx_core)
                and not _NON_SIGNAL_NET_RE.search(pre)
                and (sfx_core.isdigit() or not _NON_SIGNAL_NET_RE.search(sfx_core))
                and not _NON_SIGNAL_NET_RE.search(cand)
            ):
                _add(cand)
    m = _D_P_BARE_RE.match(net_name)
    if m:
        sfx = m.group(1)
        _add(f"D_N{sfx}")
        _add(f"D_M{sfx}")
    m = _D_P_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}D_N{sfx}")
        _add(f"{pre}D_M{sfx}")
    m = _DP_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}DM{sfx}")
        _add(f"{pre}DN{sfx}")
    m = _SHORT_DP_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}DM{sfx}")
        _add(f"{pre}DN{sfx}")
    m = _DQS_P_RE.match(net_name)
    if m:
        _add(f"{m.group(1)}N{m.group(2)}")
    m = _FPGA_L_P_RE.match(net_name)
    if m:
        _add(f"{m.group(1)}N{m.group(2)}")
    m = _IO_L_P_RE.match(net_name)
    if m:
        sfx = m.group(2) or ""
        _add(f"{m.group(1)}N{sfx}")
    m = _SERDES_ROLE_P_RE.match(net_name)
    if m:
        _add(f"{m.group(1)}N{m.group(2)}")
    m = _SERDES_PORT_LETTER_P_RE.match(net_name)
    if m:
        _add(f"{m.group(1)}N{m.group(2)}")
    m = _ROLE_P_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}N{sfx}")
    m = _TR_P_RE.match(net_name)
    if m:
        pre, role, sfx = m.group(1), m.group(2), m.group(3)
        if not _TR_NON_TRANSCEIVER_STEM_RE.search(pre):
            _add(f"{pre}{role}N{sfx}")
    m = _NET_ROLE_P_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}N{sfx}")
    m = _LANE_LETTER_P_RE.match(net_name)
    if m and not _NON_SIGNAL_NET_RE.search(net_name):
        pre, lane, sfx = m.group(1), m.group(2), m.group(3)
        _add(f"{pre}{lane}N{sfx}")
    m = _UNDERSCORE_P_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}_N{sfx}")
    m = _UNDERSCORE_POS_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}_NEG{sfx}")
    m = _CAN_H_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}L{sfx}")
    m = _RS485_AB_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}B{sfx}")
    m = _CLK_AB_RE.match(net_name)
    if m:
        pre, sfx = m.group(1), m.group(2)
        _add(f"{pre}B{sfx}")
    return cands


_XTAL_EXCLUDE_RE = re.compile(r"(?:^|_)(?:XTAL|XOSC|OSC\d*)(?:_|$)", re.IGNORECASE)
_PASSIVE_REF_RE = re.compile(r"^([CR])\d+[A-Z]?$", re.IGNORECASE)
_NON_SIGNAL_NET_RE = re.compile(
    r"^(?:A|D|P|S)?GND\d*$|^CHASSIS$|^EARTH$|^NC$|^DNP$|^OPEN$|"
    r"^(?:(?:[A-Z0-9_-]*[_-])?[A-Z]*V(?:DD|CC|SS|BUS|BAT|IN|OUT|SYS|REF|CORE|CAP|LED)[A-Z0-9_]*[+-]?(?:_[A-Z0-9]+)?)$|"
    r"^\+?\d+(?:[._V]\d+)?V?\d*$|^PWR(?:[+-]|_|$)|"
    r"(?:^|_)(?:GND|AGND|DGND|PGND|VSS|VDD|VCC|AVDD|DVDD|PVDD|VBUS|VBAT|VREF|NC|3V3|5V|1V8|1V2|1V0|0V9|12V|24V)(?:_|$)",
    re.IGNORECASE,
)
_RETURN_GND_NET_RE = re.compile(
    r"^(?!.*[_-](?:EN|DIS|DET|MON|SEL|RST|CTRL|CTL|SENSE|SNS|FAULT|FLAG|"
    r"PG|OK|STAT|SW|FB|GATE|DRV|SHDN|ON|OFF|INT|NINT|IRQ|RDY|ALERT)(?:$|[_-]))"
    r"(?:[A-Z0-9]+[_-])*(?:GND[AD]?|PGND|AGND|DGND|EGND|FGND|HGND|HVGND|MGND|SGND|CGND|"
    r"VSS[AD]?|AVSS|DVSS|PVSS)(?:[_-][A-Z0-9]+|\d+)*$",
    re.IGNORECASE,
)


def _normalize_passive_value(cls: str, comp: dict[str, Any]) -> str:
    """Normalize a 2-pin capacitor/resistor value for cross-notation matching."""
    params = comp.get("params") if isinstance(comp.get("params"), dict) else {}
    raw = str(
        comp.get("comment")
        or comp.get("value")
        or comp.get("val")
        or params.get("Value")
        or ""
    ).strip()
    if not raw:
        return ""
    s = (
        raw.lower()
        .replace(" ", "")
        .replace("µ", "u")
        .replace("μ", "u")
        .replace("ω", "ohm")
        .replace("Ω", "ohm")
    )
    if cls == "C":
        m = re.match(r"^(\d+(?:\.\d+)?)(p|n|u|m)f?$", s)
        if m:
            mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3}[m.group(2)]
            return f"C:{float(m.group(1)) * mult:.6g}"
        m_f = re.match(r"^(\d+(?:\.\d+)?)f$", s)
        if m_f:
            return f"C:{float(m_f.group(1)):.6g}"
        m_eu = re.match(r"^(\d+)(p|n|u|m)(\d+)$", s)
        if m_eu:
            mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3}[m_eu.group(2)]
            return f"C:{float(m_eu.group(1) + '.' + m_eu.group(3)) * mult:.6g}"
    elif cls == "R":
        m = re.match(r"^(\d+(?:\.\d+)?)(m|k|r|ohm)?(?:ohm)?$", s)
        if m:
            mult = {"m": 1e-3, "k": 1e3, "r": 1.0, "ohm": 1.0, None: 1.0}[m.group(2)]
            return f"R:{float(m.group(1)) * mult:.6g}"
        m_eu = re.match(r"^(\d+)(r|k|m)(\d+)$", s)
        if m_eu:
            mult = {"r": 1.0, "k": 1e3, "m": 1e-3}[m_eu.group(2)]
            return f"R:{float(m_eu.group(1) + '.' + m_eu.group(3)) * mult:.6g}"
    return f"{cls}:{s}"


def _extract_board_nets(board: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Extract (all_nets, routed_nets) from a board dict."""
    all_nets: set[str] = {str(n) for n in (board.get("nets") or {}) if n}
    routed_nets: set[str] = set()
    for c in (board.get("comps") or {}).values():
        if not isinstance(c, dict):
            continue
        for pd in c.get("pads") or []:
            n = str(pd.get("net") or "")
            if n:
                all_nets.add(n)
    for t in board.get("tracks") or []:
        n = str(t.get("net") or "") if isinstance(t, dict) else (str(t[1] or "") if len(t) > 1 else "")
        if n:
            all_nets.add(n)
            routed_nets.add(n)
    for a in board.get("arcs") or []:
        n = str(a.get("net") or "") if isinstance(a, dict) else (str(a[1] or "") if len(a) > 1 else "")
        if n:
            all_nets.add(n)
            routed_nets.add(n)
    for v in board.get("vias") or []:
        n = str(v.get("net") or "") if isinstance(v, dict) else (str(v[4] or "") if len(v) > 4 else "")
        if n:
            all_nets.add(n)
            routed_nets.add(n)
    for reg in board.get("regions") or []:
        n = str(reg.get("net") or "") if isinstance(reg, dict) else (str(reg[1] or "") if len(reg) > 1 else "")
        if n:
            all_nets.add(n)
    return all_nets, routed_nets


def _extend_via_series_passives(
    pairs: list[tuple[str, str]],
    used: set[str],
    comps: dict[str, Any],
    *,
    active_nets: set[str] | None = None,
    max_comp_fanout: int = 4,
) -> None:
    """Extend detected differential pairs across matched 2-pin series C/R passives."""
    if not pairs or not comps:
        return

    net_refs: dict[str, set[str]] = collections.defaultdict(set)
    # net -> [(ref, cls, norm_val, norm_pkg, dnp_flag, opposite_net)]
    passives_by_net: dict[str, list[tuple[str, str, str, str, bool, str]]] = collections.defaultdict(list)
    for ref in sorted(comps):
        comp = comps[ref]
        if not isinstance(comp, dict):
            continue
        for pd in comp.get("pads") or []:
            n = str(pd.get("net") or "")
            if n:
                net_refs[n].add(str(ref))
        rm = _PASSIVE_REF_RE.match(str(ref))
        if not rm:
            continue
        cls = rm.group(1).upper()
        pin_nets: dict[str, set[str]] = collections.defaultdict(set)
        for pd in comp.get("pads") or []:
            pin = str(pd.get("pin") or "")
            net = str(pd.get("net") or "")
            pin_nets[pin].add(net)
        if len(pin_nets) != 2:
            continue
        resolved = [next(iter(s)) for s in pin_nets.values() if len(s) == 1]
        if len(resolved) != 2:
            continue
        n0, n1 = resolved
        if not n0 or not n1 or n0 == n1:
            continue
        if _NON_SIGNAL_NET_RE.search(n0) or _NON_SIGNAL_NET_RE.search(n1):
            continue
        norm_val = _normalize_passive_value(cls, comp)
        norm_pkg = str(comp.get("pkg") or comp.get("footprint") or "").strip().lower()
        if not norm_val and not norm_pkg:
            continue
        dnp_flag = bool(comp.get("dnp"))
        passives_by_net[n0].append((str(ref), cls, norm_val, norm_pkg, dnp_flag, n1))
        passives_by_net[n1].append((str(ref), cls, norm_val, norm_pkg, dnp_flag, n0))

    if not passives_by_net:
        return

    queue_idx = 0
    while queue_idx < len(pairs):
        net_p, net_n = pairs[queue_idx]
        queue_idx += 1
        if _NON_SIGNAL_NET_RE.search(net_p) or _NON_SIGNAL_NET_RE.search(net_n):
            continue
        cp_list = passives_by_net.get(net_p)
        cn_list = passives_by_net.get(net_n)
        if not cp_list or not cn_list:
            continue
        by_sig_p: dict[tuple[str, str, str, bool], list[tuple[str, str]]] = collections.defaultdict(list)
        by_sig_n: dict[tuple[str, str, str, bool], list[tuple[str, str]]] = collections.defaultdict(list)
        for ref, cls, norm_val, norm_pkg, dnp_flag, out_net in cp_list:
            if out_net in used or len(net_refs.get(out_net, ())) > max_comp_fanout:
                continue
            if active_nets is not None and out_net not in active_nets:
                continue
            by_sig_p[(cls, norm_val, norm_pkg, dnp_flag)].append((ref, out_net))
        for ref, cls, norm_val, norm_pkg, dnp_flag, out_net in cn_list:
            if out_net in used or len(net_refs.get(out_net, ())) > max_comp_fanout:
                continue
            if active_nets is not None and out_net not in active_nets:
                continue
            by_sig_n[(cls, norm_val, norm_pkg, dnp_flag)].append((ref, out_net))
        for sig in sorted(set(by_sig_p) & set(by_sig_n)):
            p_matches = by_sig_p[sig]
            n_matches = by_sig_n[sig]
            # Only follow unambiguous matched pairs (skips parallel/multi-branch parts).
            if len(p_matches) != 1 or len(n_matches) != 1:
                continue
            ref_p, out_p = p_matches[0]
            ref_n, out_n = n_matches[0]
            if ref_p == ref_n or out_p == out_n or out_p in used or out_n in used:
                continue
            pairs.append((out_p, out_n))
            used.add(out_p)
            used.add(out_n)


def auto_detect_diff_pairs(
    net_names: set[str] | list[str] | dict[str, Any],
    *,
    active_nets: set[str] | None = None,
    comps: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Auto-detect ``(net_p, net_n)`` differential pairs from net names and optional 2-pin series passives.

    Accepts either a collection of net names (legacy signature) or a full ``board`` dict.
    When component metadata is provided (via ``board`` or ``comps=...``), detected pairs are
    also extended across unambiguous matched 2-pin series capacitors/resistors (e.g. AC-coupling
    caps or series damping resistors), rejecting power/GND/NC and high-fanout nets.
    """
    if isinstance(net_names, dict):
        board_all, board_routed = _extract_board_nets(net_names)
        if comps is None:
            raw_comps = net_names.get("comps")
            comps = raw_comps if isinstance(raw_comps, dict) else None
        if active_nets is None and board_routed:
            active_nets = board_routed
        all_nets = sorted(board_all)
    else:
        all_nets = sorted({str(n) for n in net_names if n})
    by_lower: dict[str, str] = {}
    for n in all_nets:
        by_lower.setdefault(n.lower(), n)
    present = set(all_nets)
    pairs: list[tuple[str, str]] = []
    used: set[str] = set()

    for n in all_nets:
        if n in used or _XTAL_EXCLUDE_RE.search(n) or _NON_SIGNAL_NET_RE.search(n):
            continue
        if active_nets is not None and n not in active_nets:
            continue
        for cand in _pair_candidates(n):
            match = cand if cand in present else by_lower.get(cand.lower())
            if (
                not match
                or match == n
                or match in used
                or _XTAL_EXCLUDE_RE.search(match)
                or _NON_SIGNAL_NET_RE.search(match)
            ):
                continue
            if active_nets is not None and match not in active_nets:
                continue
            pairs.append((n, match))
            used.add(n)
            used.add(match)
            break

    # Pass 2: pin-suffixed infix +/- pairs (e.g. <STEM>+_<PIN_A> / <STEM>-_<PIN_B>)
    # Matched only when a unique 1:1 (+, -) stem pair remains unused and passes signal guards.
    stem_groups: dict[str, dict[str, list[str]]] = collections.defaultdict(lambda: {"+": [], "-": []})
    for n in all_nets:
        if n in used or _XTAL_EXCLUDE_RE.search(n) or _NON_SIGNAL_NET_RE.search(n):
            continue
        if active_nets is not None and n not in active_nets:
            continue
        mi = _INFIX_PIN_SUFFIX_RE.match(n)
        if not mi:
            continue
        stem, sign, sfx = mi.group(1), mi.group(2), mi.group(3)
        if (
            _NON_SIGNAL_NET_RE.search(stem)
            or _INFIX_PWR_SFX_RE.match(sfx)
            or (not sfx.isdigit() and _NON_SIGNAL_NET_RE.search(sfx))
        ):
            continue
        stem_groups[stem.lower()][sign].append(n)
    for stem_key in sorted(stem_groups):
        pos_list = [x for x in stem_groups[stem_key]["+"] if x not in used]
        neg_list = [x for x in stem_groups[stem_key]["-"] if x not in used]
        if len(pos_list) == 1 and len(neg_list) == 1:
            p_net, n_net = pos_list[0], neg_list[0]
            if p_net != n_net:
                pairs.append((p_net, n_net))
                used.add(p_net)
                used.add(n_net)

    # Pass 3: structural Type-C receptacle A6==B6 & A7==B7 and numeric-pin 2+2 pairs
    # (guarded against IC/BGA packages, already-paired connectors, and wide-span VBUS pins).
    if comps:
        for ref in sorted(comps):
            comp = comps[ref]
            if not isinstance(comp, dict):
                continue
            pkg = str(comp.get("pkg") or "")
            comp_pads = comp.get("pads") or []
            if not _is_typec_receptacle(pkg, comp_pads):
                continue
            pin_map = {
                str(pd.get("pin") or "").strip().upper(): str(pd.get("net") or "").strip()
                for pd in comp_pads
            }
            if {"A6", "B6", "A7", "B7"} <= pin_map.keys():
                np_cand, nn_cand = pin_map["A6"], pin_map["A7"]
                if (
                    not np_cand
                    or not nn_cand
                    or np_cand == nn_cand
                    or pin_map["B6"] != np_cand
                    or pin_map["B7"] != nn_cand
                ):
                    continue
                if np_cand in used or nn_cand in used:
                    continue
                if _XTAL_EXCLUDE_RE.search(np_cand) or _XTAL_EXCLUDE_RE.search(nn_cand):
                    continue
                if _NON_SIGNAL_NET_RE.search(np_cand) or _NON_SIGNAL_NET_RE.search(nn_cand):
                    continue
                if active_nets is not None and (np_cand not in active_nets or nn_cand not in active_nets):
                    continue
                pairs.append((np_cand, nn_cand))
                used.add(np_cand)
                used.add(nn_cand)
                continue

            # Pass 3b: numeric-pin Type-C receptacle (e.g. 16P dual-face connectors with 2+2 D+/D- pins).
            # Allows anonymous auto-generated nets ($...) while excluding power/GND/shield/xtal nets
            # and rejecting outer wide-span duplicate pins (e.g. VBUS) by geometric span & pairing cost.
            if len(comp_pads) < 10:
                continue
            net_to_pins: dict[str, dict[str, tuple[float, float]]] = collections.defaultdict(dict)
            for pd in comp_pads:
                pnet = str(pd.get("net") or "").strip()
                ppin = str(pd.get("pin") or "").strip().upper()
                if not pnet or not ppin:
                    continue
                if (
                    _TYPEC_SHIELD_NET_RE.match(pnet)
                    or _XTAL_EXCLUDE_RE.search(pnet)
                    or _NON_SIGNAL_NET_RE.search(pnet)
                ):
                    continue
                px = float(pd.get("ax", pd.get("x", 0.0)))
                py = float(pd.get("ay", pd.get("y", 0.0)))
                net_to_pins[pnet][ppin] = (px, py)
            dup2 = {n: pmap for n, pmap in net_to_pins.items() if len(pmap) == 2}
            if len(dup2) < 2:
                continue
            # If any pair on this connector was already matched (Pass 1/2), do not touch leftover nets.
            if any(pa in dup2 and pb in dup2 for pa, pb in pairs):
                continue
            cand_nets = []
            for n in sorted(dup2):
                if n in used:
                    continue
                if active_nets is not None and n not in active_nets:
                    continue
                pts = list(dup2[n].values())
                span_mm = math.hypot(pts[0][0] - pts[1][0], pts[0][1] - pts[1][1])
                if span_mm <= 4.0:
                    cand_nets.append(n)
            if len(cand_nets) < 2:
                continue
            scored: list[tuple[float, str, str]] = []
            for i in range(len(cand_nets)):
                n1 = cand_nets[i]
                p1 = list(dup2[n1].values())
                for j in range(i + 1, len(cand_nets)):
                    n2 = cand_nets[j]
                    p2 = list(dup2[n2].values())
                    d_dir = math.hypot(p1[0][0] - p2[0][0], p1[0][1] - p2[0][1]) + math.hypot(
                        p1[1][0] - p2[1][0], p1[1][1] - p2[1][1]
                    )
                    d_crs = math.hypot(p1[0][0] - p2[1][0], p1[0][1] - p2[1][1]) + math.hypot(
                        p1[1][0] - p2[0][0], p1[1][1] - p2[0][1]
                    )
                    cost = min(d_dir, d_crs)
                    if cost <= 3.0:
                        scored.append((cost, n1, n2))
            if not scored:
                continue
            scored.sort()
            if len(scored) > 1 and abs(scored[1][0] - scored[0][0]) < 1e-4:
                continue
            _, np_cand, nn_cand = scored[0]
            pairs.append((np_cand, nn_cand))
            used.add(np_cand)
            used.add(nn_cand)

    if comps:
        _extend_via_series_passives(pairs, used, comps, active_nets=active_nets)
    return pairs


def _arc_length_mm(r: float, sa_deg: float, ea_deg: float) -> float:
    span = (float(ea_deg) - float(sa_deg)) % 360.0
    if span <= 1e-6:
        span = 360.0
    return abs(float(r)) * math.radians(span)


def _track_segments(track: dict[str, Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    segs_spec = track.get("segs")
    if segs_spec:
        out: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for sg in segs_spec:
            if not sg:
                continue
            if sg[0] == "L" and len(sg) >= 5:
                out.append(((float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4]))))
            elif sg[0] == "A" and len(sg) >= 6:
                cx, cy, r, sa, ea = (float(sg[k]) for k in range(1, 6))
                pts = arc_polyline(cx, cy, r, sa, ea, steps_per_90=10)
                for i in range(len(pts) - 1):
                    out.append((pts[i], pts[i + 1]))
        if out:
            return out
    pts = track.get("pts", [])
    return [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]


def _via_layer_span(via: dict[str, Any], ordered_layers: list[str]) -> list[str]:
    l1 = str(via.get("l1", "TOP"))
    l2 = str(via.get("l2", "BOT"))
    if l1 in ordered_layers and l2 in ordered_layers:
        i1, i2 = ordered_layers.index(l1), ordered_layers.index(l2)
        return ordered_layers[min(i1, i2) : max(i1, i2) + 1]
    return list(ordered_layers)


class _NetCopperGraph:
    """Exact copper topology graph for one net with interior T-junction splitting."""

    def __init__(
        self,
        net: str,
        pads: list[dict[str, Any]],
        tracks: list[dict[str, Any]],
        arcs: list[dict[str, Any]],
        vias: list[dict[str, Any]],
        regions: list[dict[str, Any]],
        ordered_layers: list[str],
        *,
        snap_tol: float = 0.025,
        node_snap_tol: float = 0.002,
    ) -> None:
        self.net = net
        self.snap_tol = snap_tol
        self.node_snap_tol = node_snap_tol
        self.nodes: list[tuple[str, float, float]] = []
        self.adj: dict[int, list[tuple[int, float]]] = collections.defaultdict(list)
        self.pad_nodes: dict[str, list[int]] = {}
        self.ordered_layers = ordered_layers
        self._node_buckets: dict[tuple[str, int, int], list[int]] = collections.defaultdict(list)

        # 1. Collect straight edges and arc edges (with true arc length)
        raw_edges: list[tuple[str, tuple[float, float], tuple[float, float], float]] = []
        for t in tracks:
            lay = t["layer"]
            segs = t.get("segs")
            if segs:
                for sg in segs:
                    if not sg:
                        continue
                    if sg[0] == "L" and len(sg) >= 5:
                        p1 = (float(sg[1]), float(sg[2]))
                        p2 = (float(sg[3]), float(sg[4]))
                        ln = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                        if ln > 1e-6:
                            raw_edges.append((lay, p1, p2, 1.0))
                    elif sg[0] == "A" and len(sg) >= 6:
                        cx, cy, r, sa, ea = (float(sg[k]) for k in range(1, 6))
                        pts = arc_polyline(cx, cy, r, sa, ea, steps_per_90=10)
                        true_len = _arc_length_mm(r, sa, ea)
                        chord_sum = sum(
                            math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                            for k in range(len(pts) - 1)
                        )
                        scale = (true_len / chord_sum) if chord_sum > 1e-9 else 1.0
                        for k in range(len(pts) - 1):
                            ch = math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
                            if ch > 1e-6:
                                raw_edges.append((lay, pts[k], pts[k + 1], scale))
            else:
                pts = t.get("pts", [])
                for k in range(len(pts) - 1):
                    p1, p2 = pts[k], pts[k + 1]
                    ln = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                    if ln > 1e-6:
                        raw_edges.append((lay, p1, p2, 1.0))

        arc_edges: list[tuple[str, tuple[float, float], tuple[float, float], float]] = []
        for a in arcs:
            lay = a["layer"]
            pts = arc_polyline(a["cx"], a["cy"], a["r"], a["sa"], a["ea"], steps_per_90=12)
            true_len = _arc_length_mm(a["r"], a["sa"], a["ea"])
            if len(pts) >= 2 and true_len > 1e-6:
                arc_edges.append((lay, pts[0], pts[-1], true_len))

        # 2. Seed candidate junction points per layer (endpoints, vias, pad centers)
        split_pts_by_layer: dict[str, list[tuple[float, float]]] = collections.defaultdict(list)
        for lay, p1, p2, _ln in raw_edges:
            split_pts_by_layer[lay].append(p1)
            split_pts_by_layer[lay].append(p2)
        for lay, p1, p2, _ln in arc_edges:
            split_pts_by_layer[lay].append(p1)
            split_pts_by_layer[lay].append(p2)

        for v in vias:
            vx, vy = float(v["x"]), float(v["y"])
            for lay in _via_layer_span(v, ordered_layers):
                split_pts_by_layer[lay].append((vx, vy))

        # 3. Split straight segments at any interior T-junction node within snap_tol
        for lay, p1, p2, len_scale in raw_edges:
            ax, ay = p1
            bx, by = p2
            dx, dy = bx - ax, by - ay
            l2 = dx * dx + dy * dy
            if l2 <= 1e-12:
                continue
            ts: list[tuple[float, tuple[float, float]]] = [(0.0, p1), (1.0, p2)]
            minx, maxx = min(ax, bx) - snap_tol, max(ax, bx) + snap_tol
            miny, maxy = min(ay, by) - snap_tol, max(ay, by) + snap_tol
            for qx, qy in split_pts_by_layer.get(lay, ()):
                if qx < minx or qx > maxx or qy < miny or qy > maxy:
                    continue
                t = ((qx - ax) * dx + (qy - ay) * dy) / l2
                if 1e-4 < t < 1.0 - 1e-4:
                    px, py = ax + t * dx, ay + t * dy
                    if math.hypot(qx - px, qy - py) <= snap_tol:
                        ts.append((t, (qx, qy)))
            ts.sort(key=lambda item: item[0])
            dedup: list[tuple[float, tuple[float, float]]] = [ts[0]]
            for item in ts[1:]:
                if math.hypot(item[1][0] - dedup[-1][1][0], item[1][1] - dedup[-1][1][1]) > 1e-4:
                    dedup.append(item)
            for k in range(len(dedup) - 1):
                pa, pb = dedup[k][1], dedup[k + 1][1]
                n1 = self._get_or_add_node(lay, pa[0], pa[1])
                n2 = self._get_or_add_node(lay, pb[0], pb[1])
                if n1 != n2:
                    w = math.hypot(pb[0] - pa[0], pb[1] - pa[1]) * len_scale
                    self._add_edge(n1, n2, w)

        # 4. Add native arc edges with exact arc length
        for lay, p1, p2, true_len in arc_edges:
            n1 = self._get_or_add_node(lay, p1[0], p1[1])
            n2 = self._get_or_add_node(lay, p2[0], p2[1])
            if n1 != n2:
                self._add_edge(n1, n2, true_len)

        # 5. Connect vias across all spanned copper layers (zero horizontal length)
        for v in vias:
            vx, vy = float(v["x"]), float(v["y"])
            span = _via_layer_span(v, ordered_layers)
            v_nodes = [self._get_or_add_node(lay, vx, vy) for lay in span]
            for k in range(len(v_nodes) - 1):
                if v_nodes[k] != v_nodes[k + 1]:
                    self._add_edge(v_nodes[k], v_nodes[k + 1], 0.0)

        # 6. Anchor pads to their copper geometry without bypassing entry stubs.
        # Ensure copper nodes inside ``snap_tol`` of the pad center that did not
        # merge under ``node_snap_tol`` are explicitly bridged to ``center_node``
        # rather than leaving an orphaned pad-center node.
        existing_node_count = len(self.nodes)
        for p in pads:
            p_nodes: list[int] = []
            pad_buf = p["g"].buffer(snap_tol)
            px, py = p["c"]
            for lay in p["layers"]:
                if lay not in ordered_layers:
                    continue
                center_node = self._get_or_add_node(lay, px, py)
                p_nodes.append(center_node)
                center_merged = center_node < existing_node_count
                center_hits: list[tuple[float, int]] = []
                for idx in range(existing_node_count):
                    if idx == center_node:
                        continue
                    nlay, nx, ny = self.nodes[idx]
                    if nlay == lay:
                        d_c = math.hypot(nx - px, ny - py)
                        if d_c <= snap_tol:
                            center_hits.append((d_c, idx))
                if center_hits:
                    for d_c, idx in center_hits:
                        # When center_node already merged with a copper node at the
                        # pad center, preserve true stub distance d_c so explicit
                        # short entry stubs are never bypassed with a 0.0 shortcut.
                        self._add_edge(center_node, idx, d_c if center_merged else 0.0)
                elif not center_merged:
                    for idx in range(existing_node_count):
                        nlay, nx, ny = self.nodes[idx]
                        if nlay != lay or idx == center_node:
                            continue
                        if pad_buf.contains(Point(nx, ny)):
                            self._add_edge(center_node, idx, 0.0)
            # Link multi-layer TH pad centers across layers
            for k in range(len(p_nodes) - 1):
                self._add_edge(p_nodes[k], p_nodes[k + 1], 0.0)
            self.pad_nodes[p["id"]] = p_nodes

        # 7. Link nodes lying inside the same copper region (if any) via a virtual hub
        for reg in regions:
            poly = region_polygon(reg)
            if poly.is_empty:
                continue
            pbuf = poly.buffer(snap_tol)
            lay = reg["layer"]
            inside = [
                idx
                for idx, (nlay, nx, ny) in enumerate(self.nodes)
                if nlay == lay and pbuf.contains(Point(nx, ny))
            ]
            if len(inside) >= 2:
                hub = len(self.nodes)
                c = poly.centroid
                self.nodes.append((lay, float(c.x), float(c.y)))
                for idx in inside:
                    self._add_edge(hub, idx, 0.0)

    def _get_or_add_node(self, layer: str, x: float, y: float) -> int:
        cell = max(self.node_snap_tol, 1e-4)
        bx, by = int(math.floor(x / cell)), int(math.floor(y / cell))
        best_id: int | None = None
        best_d = self.node_snap_tol
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in self._node_buckets.get((layer, bx + dx, by + dy), ()):
                    _, nx, ny = self.nodes[idx]
                    d = math.hypot(x - nx, y - ny)
                    if d <= best_d:
                        best_d = d
                        best_id = idx
        if best_id is not None:
            return best_id
        idx = len(self.nodes)
        self.nodes.append((layer, x, y))
        self._node_buckets[(layer, bx, by)].append(idx)
        return idx

    def _add_edge(self, u: int, v: int, w: float) -> None:
        self.adj[u].append((v, w))
        self.adj[v].append((u, w))

    def shortest_pad_distance(self, src_pad_id: str, dst_pad_ids: list[str]) -> tuple[float | None, str | None]:
        src_nodes = self.pad_nodes.get(src_pad_id) or []
        dst_map: dict[int, str] = {}
        for dpid in dst_pad_ids:
            for ni in self.pad_nodes.get(dpid, ()):
                dst_map.setdefault(ni, dpid)
        if not src_nodes or not dst_map:
            return None, None
        dist: dict[int, float] = {}
        pq: list[tuple[float, int]] = []
        for si in src_nodes:
            dist[si] = 0.0
            heapq.heappush(pq, (0.0, si))
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist.get(u, math.inf) + 1e-12:
                continue
            if u in dst_map:
                return d, dst_map[u]
            for v, w in self.adj.get(u, ()):
                nd = d + w
                if nd < dist.get(v, math.inf) - 1e-12:
                    dist[v] = nd
                    heapq.heappush(pq, (nd, v))
        return None, None


def total_net_copper_length_mm(tracks: list[dict[str, Any]], arcs: list[dict[str, Any]]) -> float:
    total = 0.0
    for t in tracks:
        segs = t.get("segs")
        if segs:
            for sg in segs:
                if sg and sg[0] == "L" and len(sg) >= 5:
                    total += math.hypot(float(sg[3]) - float(sg[1]), float(sg[4]) - float(sg[2]))
                elif sg and sg[0] == "A" and len(sg) >= 6:
                    total += _arc_length_mm(float(sg[3]), float(sg[4]), float(sg[5]))
        else:
            pts = t.get("pts", [])
            for k in range(len(pts) - 1):
                total += math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1])
    for a in arcs:
        total += _arc_length_mm(a["r"], a["sa"], a["ea"])
    return total


def _segment_records_for_net(
    tracks: list[dict[str, Any]], arcs: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    by_layer: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for t in tracks:
        lay = t["layer"]
        w = float(t["w"])
        for p1, p2 in _track_segments(t):
            ln = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            if ln > 1e-6:
                by_layer[lay].append({"ls": LineString([p1, p2]), "w": w, "len": ln, "p1": p1, "p2": p2})
    for a in arcs:
        lay = a["layer"]
        w = float(a["w"])
        pts = arc_polyline(a["cx"], a["cy"], a["r"], a["sa"], a["ea"], steps_per_90=12)
        for k in range(len(pts) - 1):
            p1, p2 = pts[k], pts[k + 1]
            ln = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
            if ln > 1e-6:
                by_layer[lay].append({"ls": LineString([p1, p2]), "w": w, "len": ln, "p1": p1, "p2": p2})
    return by_layer


def _detect_same_layer_diff_shorts(
    segs_p: dict[str, list[dict[str, Any]]],
    segs_n: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Detect same-layer geometric intersection or copper overlap (edge gap <= 0) between pair legs."""
    from shapely.ops import nearest_points

    shared_layers = sorted(set(segs_p.keys()) & set(segs_n.keys()))
    hits_by_layer: list[dict[str, Any]] = []
    for lay in shared_layers:
        lp = segs_p[lay]
        ln = segs_n[lay]
        if not lp or not ln:
            continue
        geoms_n = [s["ls"] for s in ln]
        max_half_wn = max(max(0.0, 0.5 * float(s["w"])) for s in ln)
        tree = STRtree(geoms_n)
        hit_count = 0
        worst: tuple[float, float, float, float] | None = None
        for rp in lp:
            half_wp = max(0.0, 0.5 * float(rp["w"]))
            ls_p = rp["ls"]
            for ni in tree.query(ls_p.buffer(half_wp + max_half_wn + 1e-6)):
                rn = ln[int(ni)]
                ls_n = rn["ls"]
                half_wn = max(0.0, 0.5 * float(rn["w"]))
                d_ctr = float(ls_p.distance(ls_n))
                edge_gap = d_ctr - (half_wp + half_wn)
                if edge_gap > 0.0:
                    continue
                hit_count += 1
                ix: float
                iy: float
                if d_ctr <= 1e-6:
                    inter = ls_p.intersection(ls_n)
                    if not inter.is_empty:
                        c = inter.centroid
                        ix, iy = float(c.x), float(c.y)
                    else:
                        pt_p, pt_n = nearest_points(ls_p, ls_n)
                        ix = 0.5 * (float(pt_p.x) + float(pt_n.x))
                        iy = 0.5 * (float(pt_p.y) + float(pt_n.y))
                else:
                    pt_p, pt_n = nearest_points(ls_p, ls_n)
                    ix = 0.5 * (float(pt_p.x) + float(pt_n.x))
                    iy = 0.5 * (float(pt_p.y) + float(pt_n.y))
                cand = (edge_gap, d_ctr, ix, iy)
                if worst is None or cand < worst:
                    worst = cand
        if worst is not None and hit_count > 0:
            worst_gap, worst_ctr, wx, wy = worst
            hits_by_layer.append(
                {
                    "layer": lay,
                    "min_gap_mm": round(worst_gap, 4),
                    "min_center_mm": round(worst_ctr, 4),
                    "hit_count": hit_count,
                    "x": round(wx, 4),
                    "y": round(wy, 4),
                }
            )
    return hits_by_layer


def _sample_coupling_gaps(
    segs_p: dict[str, list[dict[str, Any]]],
    segs_n: dict[str, list[dict[str, Any]]],
    *,
    pads_p: list[dict[str, Any]] | None = None,
    pads_n: list[dict[str, Any]] | None = None,
    all_pads: list[dict[str, Any]] | None = None,
    max_gap_mm: float = 0.80,
    sample_step_mm: float = 0.20,
    coupling_window_mm: float = 2.5,
) -> dict[str, Any]:
    shared_layers = sorted(set(segs_p.keys()) & set(segs_n.keys()))
    center_dists: list[float] = []
    edge_gaps: list[float] = []
    max_gap_info: dict[str, Any] | None = None
    min_gap_info: dict[str, Any] | None = None

    # Build mandatory breakout exclusion zones around discrete/wide-pitched endpoint pads
    # whose immutable pad-to-pad separation already exceeds ``max_gap_mm`` (e.g. wide-pitch
    # TH connectors, multi-row headers, or adjacent discrete AC-coupling caps). Using an
    # oriented fan-in corridor bounded to ``along in [-r_along, d + r_along]`` prevents
    # masking off-axis mid-trunk or trombone decoupling excursions outside the pin span.
    pads_by_ref: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    if all_pads:
        for ap in all_pads:
            ap_ref = ap.get("ref")
            if ap_ref:
                pads_by_ref[str(ap_ref)].append(ap)

    # Entries are ``(x0, y0, x1, y1, r_perp_pos, r_perp_neg, r_along, mode)``
    breakout_masks: dict[str, list[tuple[float, float, float, float, float, float, float, str]]] = (
        collections.defaultdict(list)
    )
    if pads_p and pads_n:
        for src_pads, opp_pads in ((pads_p, pads_n), (pads_n, pads_p)):
            for sp in src_pads:
                sx, sy = sp["c"]
                s_ref = sp.get("ref")
                s_layers = set(sp.get("layers") or ())
                for lay in s_layers:
                    if lay not in shared_layers:
                        continue
                    opp_on_lay = [op for op in opp_pads if lay in (op.get("layers") or ())]
                    if not opp_on_lay:
                        continue
                    nearest_opp = min(
                        opp_on_lay,
                        key=lambda op: math.hypot(sx - op["c"][0], sy - op["c"][1]),
                    )
                    d_min = math.hypot(sx - nearest_opp["c"][0], sy - nearest_opp["c"][1])
                    if d_min <= max_gap_mm + 0.15:
                        continue
                    same_ref_opp = (
                        [op for op in opp_on_lay if op.get("ref") == s_ref] if s_ref else []
                    )
                    if same_ref_opp:
                        nearest_same = min(
                            same_ref_opp,
                            key=lambda op: math.hypot(sx - op["c"][0], sy - op["c"][1]),
                        )
                        d_same = math.hypot(sx - nearest_same["c"][0], sy - nearest_same["c"][1])
                        if d_same <= d_min + 1e-6 and d_same > 1e-6:
                            ox, oy = nearest_same["c"]
                            ux = (ox - sx) / d_same
                            uy = (oy - sy) / d_same
                            pad_half = 0.5 * max(
                                float(sp.get("w", 0.0)),
                                float(sp.get("h", 0.0)),
                                float(nearest_same.get("w", 0.0)),
                                float(nearest_same.get("h", 0.0)),
                            )
                            # Straight entry + 45-degree fan-in allowance between connector pins.
                            base_perp = min(4.2, max(0.85 * d_same, 0.5 * d_same + pad_half + 0.80))
                            row_depth_pos = 0.0
                            row_depth_neg = 0.0
                            if s_ref:
                                for sib in pads_by_ref.get(str(s_ref), ()):
                                    if sib is sp or sib is nearest_same:
                                        continue
                                    if lay not in (sib.get("layers") or ()):
                                        continue
                                    dx_s = sib["c"][0] - sx
                                    dy_s = sib["c"][1] - sy
                                    along_s = dx_s * ux + dy_s * uy
                                    if 0.0 <= along_s <= d_same:
                                        perp_s = dx_s * (-uy) + dy_s * ux
                                        if 0.35 <= abs(perp_s) <= 2.5:
                                            sib_half = 0.5 * max(
                                                float(sib.get("w", 0.0)),
                                                float(sib.get("h", 0.0)),
                                            )
                                            depth = abs(perp_s) + sib_half
                                            if perp_s > 0.0:
                                                row_depth_pos = max(row_depth_pos, depth)
                                            else:
                                                row_depth_neg = max(row_depth_neg, depth)
                            r_perp_pos = min(
                                4.2,
                                max(base_perp, row_depth_pos + 0.5 * d_same)
                                if row_depth_pos > 0.0
                                else base_perp,
                            )
                            r_perp_neg = min(
                                4.2,
                                max(base_perp, row_depth_neg + 0.5 * d_same)
                                if row_depth_neg > 0.0
                                else base_perp,
                            )
                            breakout_masks[lay].append(
                                (sx, sy, ox, oy, r_perp_pos, r_perp_neg, 0.10, "corridor")
                            )
                            r_end = pad_half + 0.15
                            breakout_masks[lay].append(
                                (sx, sy, sx, sy, r_end, r_end, 0.0, "circle")
                            )
                            continue
                    if d_min <= 4.0 and d_min > 1e-6:
                        ox, oy = nearest_opp["c"]
                        r_perp = min(3.0, max(0.8, 0.95 * d_min))
                        breakout_masks[lay].append(
                            (sx, sy, ox, oy, r_perp, r_perp, 0.10, "corridor")
                        )
                        r_end = min(1.5, max(0.8, 0.95 * d_min))
                        breakout_masks[lay].append(
                            (sx, sy, sx, sy, r_end, r_end, 0.0, "circle")
                        )
                    else:
                        r_mask = min(2.0, max(0.8, 0.95 * d_min))
                        breakout_masks[lay].append(
                            (sx, sy, sx, sy, r_mask, r_mask, 0.0, "circle")
                        )

    def _in_masks(
        masks: dict[str, list[tuple[float, float, float, float, float, float, float, str]]],
        lay: str,
        x: float,
        y: float,
    ) -> bool:
        for x0, y0, x1, y1, r_pos, r_neg, r_along, mode in masks.get(lay, ()):
            if mode == "corridor":
                dx, dy = x1 - x0, y1 - y0
                seg_len = math.hypot(dx, dy)
                if seg_len <= 1e-9:
                    if math.hypot(x - x0, y - y0) <= max(r_pos, r_neg):
                        return True
                    continue
                ux, uy = dx / seg_len, dy / seg_len
                along = (x - x0) * ux + (y - y0) * uy
                if along < -r_along or along > seg_len + r_along:
                    continue
                perp_signed = (x - x0) * (-uy) + (y - y0) * ux
                lim = r_pos if perp_signed >= 0.0 else r_neg
                if abs(perp_signed) <= lim:
                    return True
            else:
                if math.hypot(x - x0, y - y0) <= max(r_pos, r_neg):
                    return True
        return False

    def _scan_direction(
        src_list: list[dict[str, Any]],
        dst_list: list[dict[str, Any]],
        lay: str,
        masks: dict[str, list[tuple[float, float, float, float, float, float, float, str]]],
    ) -> None:
        nonlocal max_gap_info, min_gap_info
        if not src_list or not dst_list:
            return
        geoms = [s["ls"] for s in dst_list]
        tree = STRtree(geoms)
        for rec in src_list:
            ls: LineString = rec["ls"]
            n_steps = max(2, int(math.ceil(rec["len"] / max(sample_step_mm, 0.05))) + 1)
            for k in range(n_steps):
                pt = ls.interpolate(k / (n_steps - 1), normalized=True)
                if _in_masks(masks, lay, float(pt.x), float(pt.y)):
                    continue
                idxs = tree.query(pt.buffer(coupling_window_mm))
                best_dc = math.inf
                best_gap = math.inf
                for di in idxs:
                    dc = float(pt.distance(geoms[int(di)]))
                    if dc > coupling_window_mm:
                        continue
                    gap = dc - (rec["w"] + dst_list[int(di)]["w"]) / 2.0
                    if dc < best_dc:
                        best_dc = dc
                        best_gap = gap
                if best_dc < math.inf:
                    center_dists.append(best_dc)
                    edge_gaps.append(best_gap)
                    if max_gap_info is None or best_gap > max_gap_info["gap_mm"]:
                        max_gap_info = {
                            "gap_mm": round(best_gap, 4),
                            "center_mm": round(best_dc, 4),
                            "layer": lay,
                            "x": round(float(pt.x), 4),
                            "y": round(float(pt.y), 4),
                        }
                    if min_gap_info is None or best_gap < min_gap_info["gap_mm"]:
                        min_gap_info = {
                            "gap_mm": round(best_gap, 4),
                            "center_mm": round(best_dc, 4),
                            "layer": lay,
                            "x": round(float(pt.x), 4),
                            "y": round(float(pt.y), 4),
                        }

    mask_mode = "full"
    for lay in shared_layers:
        _scan_direction(segs_p[lay], segs_n[lay], lay, breakout_masks)
        _scan_direction(segs_n[lay], segs_p[lay], lay, breakout_masks)

    raw_masked_sample_count = len(edge_gaps)
    # Short passive-coupled pairs can be 100% swallowed by wide-pitch endpoint corridor masks.
    # Fall back to clamped pad-body-only masks, then unmasked sampling if still empty, so real
    # co-layer overlap always reports non-zero coupling metrics instead of silent None/ok=True.
    if not edge_gaps and shared_layers:
        shrunk_masks: dict[str, list[tuple[float, float, float, float, float, float, float, str]]] = (
            collections.defaultdict(list)
        )
        for sp in (pads_p or []) + (pads_n or []):
            sx, sy = sp["c"]
            pad_half = 0.5 * max(float(sp.get("w", 0.0)), float(sp.get("h", 0.0)))
            r_shrunk = min(pad_half + 0.05, 0.45)
            for lay in sp.get("layers") or ():
                if lay in shared_layers:
                    shrunk_masks[lay].append((sx, sy, sx, sy, r_shrunk, r_shrunk, 0.0, "circle"))
        if shrunk_masks:
            max_gap_info = None
            min_gap_info = None
            for lay in shared_layers:
                _scan_direction(segs_p[lay], segs_n[lay], lay, shrunk_masks)
                _scan_direction(segs_n[lay], segs_p[lay], lay, shrunk_masks)
            if edge_gaps:
                mask_mode = "shrunk_endpoint"
        if not edge_gaps:
            max_gap_info = None
            min_gap_info = None
            empty_masks: dict[str, list[tuple[float, float, float, float, float, float, float, str]]] = {}
            for lay in shared_layers:
                _scan_direction(segs_p[lay], segs_n[lay], lay, empty_masks)
                _scan_direction(segs_n[lay], segs_p[lay], lay, empty_masks)
            if edge_gaps:
                mask_mode = "unmasked_fallback"

    if not edge_gaps:
        return {
            "shared_layers": shared_layers,
            "sample_count": 0,
            "raw_masked_sample_count": 0,
            "breakout_mask_mode": mask_mode,
            "min_gap_mm": None,
            "median_gap_mm": None,
            "p95_gap_mm": None,
            "max_gap_mm": None,
            "min_center_mm": None,
            "median_center_mm": None,
            "max_center_mm": None,
            "max_gap_location": None,
            "min_gap_location": None,
        }

    s_gaps = sorted(edge_gaps)
    s_ctrs = sorted(center_dists)
    n = len(s_gaps)
    med_gap = s_gaps[n // 2] if n % 2 else 0.5 * (s_gaps[n // 2 - 1] + s_gaps[n // 2])
    med_ctr = s_ctrs[n // 2] if n % 2 else 0.5 * (s_ctrs[n // 2 - 1] + s_ctrs[n // 2])
    p95_gap = s_gaps[min(n - 1, int(math.floor(0.95 * (n - 1))))]
    result = {
        "shared_layers": shared_layers,
        "sample_count": n,
        "breakout_mask_mode": mask_mode,
        "min_gap_mm": round(s_gaps[0], 4),
        "median_gap_mm": round(med_gap, 4),
        "p95_gap_mm": round(p95_gap, 4),
        "max_gap_mm": round(s_gaps[-1], 4),
        "min_center_mm": round(s_ctrs[0], 4),
        "median_center_mm": round(med_ctr, 4),
        "max_center_mm": round(s_ctrs[-1], 4),
        "max_gap_location": max_gap_info,
        "min_gap_location": min_gap_info,
    }
    if mask_mode != "full":
        result["raw_masked_sample_count"] = raw_masked_sample_count
    return result


def _detect_split_layer_runs(
    segs_p: dict[str, list[dict[str, Any]]],
    segs_n: dict[str, list[dict[str, Any]]],
    net_p: str,
    net_n: str,
    *,
    split_layer_min_mm: float = 0.50,
    coupling_window_mm: float = 1.50,
    max_swap_crossover_mm: float = 2.0,
    sample_step_mm: float = 0.10,
    min_parallel_cos: float = 0.50,
) -> list[dict[str, Any]]:
    """Detect decoupled single-layer runs where one leg travels on a layer lacking its partner.

    A same-layer companion match requires both proximity (``<= coupling_window_mm``) and
    roughly co-directional local tangents (``|cos(theta)| >= min_parallel_cos``) so that a
    perpendicular terminated trunk on the same layer cannot mask an uncoupled split bridge.
    Short symmetric transverse X-swap bridges (``<= max_swap_crossover_mm`` intersecting the
    companion leg on another layer in XY with point-like crossing ``length <= 0.30 mm``) are
    exempted only when no nearby non-crossing split-layer run exists on the partner leg.
    """
    from shapely.ops import unary_union

    def _tangent_at_dist(ls: LineString, dist: float) -> tuple[float, float]:
        ln = float(ls.length)
        if ln <= 1e-9:
            return (0.0, 0.0)
        delta = min(0.05, ln * 0.25)
        p0 = ls.interpolate(max(0.0, dist - delta))
        p1 = ls.interpolate(min(ln, dist + delta))
        dx, dy = float(p1.x - p0.x), float(p1.y - p0.y)
        mag = math.hypot(dx, dy)
        return (dx / mag, dy / mag) if mag > 1e-9 else (0.0, 0.0)

    out: list[dict[str, Any]] = []
    raw_candidates: list[dict[str, Any]] = []
    for src_segs, dst_segs, src_net, dst_net in (
        (segs_p, segs_n, net_p, net_n),
        (segs_n, segs_p, net_n, net_p),
    ):
        dst_trees = {
            lay: (rs, STRtree([r["ls"] for r in rs]))
            for lay, rs in dst_segs.items()
            if rs
        }
        dst_unions = {
            lay: unary_union([r["ls"] for r in rs])
            for lay, rs in dst_segs.items()
            if rs
        }
        for lay, src_list in sorted(src_segs.items()):
            if not src_list:
                continue
            # Group connected segments of src_net on this layer (<= 0.05 mm touch tolerance)
            n_src = len(src_list)
            seen = [False] * n_src
            s_tree = STRtree([r["ls"] for r in src_list])
            same_pair = dst_trees.get(lay)
            other_lays = [ol for ol in sorted(dst_trees) if ol != lay]
            layer_absent = lay not in dst_trees

            for i in range(n_src):
                if seen[i]:
                    continue
                comp_idx = [i]
                seen[i] = True
                stack = [i]
                while stack:
                    cur = stack.pop()
                    cg = src_list[cur]["ls"]
                    for nb_i in s_tree.query(cg.buffer(0.05)):
                        ni = int(nb_i)
                        if not seen[ni] and cg.distance(src_list[ni]["ls"]) <= 0.05:
                            seen[ni] = True
                            comp_idx.append(ni)
                            stack.append(ni)
                comp_recs = [src_list[k] for k in comp_idx]
                comp_len = sum(r["len"] for r in comp_recs)
                if comp_len < split_layer_min_mm:
                    continue

                split_len = 0.0
                split_pts: list[tuple[float, float]] = []
                min_other_dist = math.inf
                matched_other_layers: set[str] = set()
                for rec in comp_recs:
                    ls = rec["ls"]
                    ls_len = float(ls.length)
                    n_steps = max(2, int(math.ceil(rec["len"] / max(sample_step_mm, 0.05))) + 1)
                    split_hits = 0
                    for k in range(n_steps):
                        frac = k / (n_steps - 1)
                        pt = ls.interpolate(frac, normalized=True)
                        ut = _tangent_at_dist(ls, frac * ls_len)
                        same_ok = False
                        if same_pair is not None:
                            d_list, d_tree = same_pair
                            for di in d_tree.query(pt.buffer(coupling_window_mm)):
                                dls = d_list[int(di)]["ls"]
                                if pt.distance(dls) <= coupling_window_mm:
                                    if min_parallel_cos > 0.0 and ut != (0.0, 0.0):
                                        dt = _tangent_at_dist(dls, float(dls.project(pt)))
                                        if dt != (0.0, 0.0) and abs(ut[0] * dt[0] + ut[1] * dt[1]) < min_parallel_cos:
                                            continue
                                    same_ok = True
                                    break
                        if same_ok:
                            continue
                        near_other = False
                        for ol in other_lays:
                            d_list, d_tree = dst_trees[ol]
                            for di in d_tree.query(pt.buffer(coupling_window_mm)):
                                od = float(pt.distance(d_list[int(di)]["ls"]))
                                if od < min_other_dist:
                                    min_other_dist = od
                                if od <= coupling_window_mm:
                                    near_other = True
                                    matched_other_layers.add(ol)
                        if layer_absent or near_other:
                            split_hits += 1
                            split_pts.append((float(pt.x), float(pt.y)))
                    split_len += rec["len"] * (split_hits / n_steps)

                if split_len < split_layer_min_mm:
                    continue

                u_comp = unary_union([r["ls"] for r in comp_recs])
                u_split = unary_union([Point(p) for p in split_pts]) if split_pts else u_comp
                crosses_other = False
                if comp_len <= max_swap_crossover_mm:
                    for ol in other_lays:
                        inter = u_comp.intersection(dst_unions[ol])
                        if not inter.is_empty and float(inter.length) <= 0.30:
                            crosses_other = True
                            break

                rep = u_comp.representative_point()
                px, py = split_pts[0] if split_pts else (float(rep.x), float(rep.y))
                if not math.isfinite(min_other_dist):
                    for ol in other_lays:
                        od = float(u_comp.distance(dst_unions[ol]))
                        if od < min_other_dist:
                            min_other_dist = od
                raw_candidates.append(
                    {
                        "net": src_net,
                        "partner_net": dst_net,
                        "layer": lay,
                        "other_layers": sorted(matched_other_layers) or other_lays,
                        "split_len_mm": round(split_len, 4),
                        "comp_len_mm": round(comp_len, 4),
                        "min_other_dist_mm": round(min_other_dist, 4) if math.isfinite(min_other_dist) else None,
                        "layer_absent": layer_absent,
                        "x": round(px, 4),
                        "y": round(py, 4),
                        "_u_comp": u_comp,
                        "_u_split": u_split,
                        "_crosses_other": crosses_other,
                    }
                )

    # Exempt compact transverse X-swap crossover bridges ONLY when the companion leg
    # does not simultaneously carry a nearby decoupled non-crossing split-layer run.
    for cand in raw_candidates:
        if cand["_crosses_other"]:
            has_partner_split = any(
                other["net"] == cand["partner_net"]
                and other["layer"] != cand["layer"]
                and not other["_crosses_other"]
                and cand["_u_split"].distance(other["_u_split"]) <= coupling_window_mm
                for other in raw_candidates
            )
            if not has_partner_split:
                continue
        out.append({k: v for k, v in cand.items() if not k.startswith("_")})
    return out


def _find_typec_ab_connector(
    pads_p: list[dict[str, Any]],
    pads_n: list[dict[str, Any]],
    *,
    comp_pkgs: dict[str, str] | None = None,
    typec_refs: set[str] | None = None,
) -> dict[str, Any] | None:
    """Detect a shared dual-face USB Type-C connector (``A6/B6/A7/B7`` or numeric 2+2 pins)."""
    by_ref_p: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    by_ref_n: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    for p in pads_p:
        by_ref_p[p["ref"]][str(p["pin"]).upper()] = p
    for p in pads_n:
        by_ref_n[p["ref"]][str(p["pin"]).upper()] = p
    shared_refs = sorted(set(by_ref_p.keys()) & set(by_ref_n.keys()))
    for ref in shared_refs:
        mp, mn = by_ref_p[ref], by_ref_n[ref]
        if {"A6", "B6"} <= set(mp.keys()) and {"A7", "B7"} <= set(mn.keys()):
            return {
                "ref": ref,
                "pin_mode": "ab",
                "A6": mp["A6"],
                "B6": mp["B6"],
                "A7": mn["A7"],
                "B7": mn["B7"],
                "face1": (mp["A6"], mn["A7"]),
                "face2": (mp["B6"], mn["B7"]),
                "swapped": False,
            }
        # Support swapped P/N pin assignment on connector
        if {"A7", "B7"} <= set(mp.keys()) and {"A6", "B6"} <= set(mn.keys()):
            return {
                "ref": ref,
                "pin_mode": "ab",
                "A6": mn["A6"],
                "B6": mn["B6"],
                "A7": mp["A7"],
                "B7": mp["B7"],
                "face1": (mn["A6"], mp["A7"]),
                "face2": (mn["B6"], mp["B7"]),
                "swapped": True,
            }
    if comp_pkgs or typec_refs is not None:
        for ref in shared_refs:
            pkg = str((comp_pkgs or {}).get(ref) or "")
            is_typec = (ref in typec_refs) if typec_refs is not None else bool(_TYPEC_PKG_RE.search(pkg))
            if not is_typec:
                continue
            mp, mn = by_ref_p[ref], by_ref_n[ref]
            if len(mp) != 2 or len(mn) != 2:
                continue
            p_list = [mp[k] for k in sorted(mp.keys())]
            n_list = [mn[k] for k in sorted(mn.keys())]
            d_direct = math.hypot(
                p_list[0]["c"][0] - n_list[0]["c"][0],
                p_list[0]["c"][1] - n_list[0]["c"][1],
            ) + math.hypot(
                p_list[1]["c"][0] - n_list[1]["c"][0],
                p_list[1]["c"][1] - n_list[1]["c"][1],
            )
            d_cross = math.hypot(
                p_list[0]["c"][0] - n_list[1]["c"][0],
                p_list[0]["c"][1] - n_list[1]["c"][1],
            ) + math.hypot(
                p_list[1]["c"][0] - n_list[0]["c"][0],
                p_list[1]["c"][1] - n_list[0]["c"][1],
            )
            if d_direct <= d_cross:
                face1 = (p_list[0], n_list[0])
                face2 = (p_list[1], n_list[1])
            else:
                face1 = (p_list[0], n_list[1])
                face2 = (p_list[1], n_list[0])
            return {
                "ref": ref,
                "pin_mode": "numeric",
                "face1": face1,
                "face2": face2,
                "swapped": False,
            }
    return None


def _pick_endpoint_refs(
    pads_p: list[dict[str, Any]],
    pads_n: list[dict[str, Any]],
    *,
    exclude_ref: str | None = None,
) -> tuple[str | None, str | None]:
    """Choose `(src_ref, dst_ref)` shared components for a differential pair."""
    refs_p = {p["ref"] for p in pads_p if p["ref"] != exclude_ref}
    refs_n = {p["ref"] for p in pads_n if p["ref"] != exclude_ref}
    shared = sorted(refs_p & refs_n)
    if not shared:
        return None, None
    if exclude_ref is not None:
        # Prefer IC (U*) as receiver when multiple shared refs exist (e.g. ESD + MCU)
        ics = [r for r in shared if r.upper().startswith("U")]
        if ics:
            return exclude_ref, ics[0]
        return exclude_ref, shared[0]
    if len(shared) == 1:
        return None, shared[0]
    # Pick the two shared refs with largest centroid distance
    def _centroid(ref: str) -> tuple[float, float]:
        pts = [p["c"] for p in pads_p + pads_n if p["ref"] == ref]
        return (sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts))

    best_pair = (shared[0], shared[1])
    best_d = -1.0
    for i in range(len(shared)):
        ci = _centroid(shared[i])
        for j in range(i + 1, len(shared)):
            cj = _centroid(shared[j])
            d = math.hypot(ci[0] - cj[0], ci[1] - cj[1])
            if d > best_d:
                best_d = d
                best_pair = (shared[i], shared[j])
    return best_pair


def typec_ab_bridge_stats(
    net: str,
    pads: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    regions: list[dict[str, Any]],
    ordered_layers: list[str],
    *,
    comp_pkgs: dict[str, str] | None = None,
    typec_refs: set[str] | None = None,
) -> dict[str, Any] | None:
    """Return compact dual-face bridge metrics for a single USB Type-C ``D+``/``D-`` net."""
    by_ref: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    for p in pads:
        by_ref[p["ref"]][str(p["pin"]).upper()] = p
    conn_ref = None
    pair_pins: tuple[str, str] | None = None
    for ref, pmap in sorted(by_ref.items()):
        if {"A6", "B6"} <= set(pmap.keys()):
            conn_ref, pair_pins = ref, ("A6", "B6")
            break
        if {"A7", "B7"} <= set(pmap.keys()):
            conn_ref, pair_pins = ref, ("A7", "B7")
            break
    if conn_ref is None and (comp_pkgs or typec_refs is not None):
        for ref, pmap in sorted(by_ref.items()):
            pkg = str((comp_pkgs or {}).get(ref) or "")
            is_typec = (ref in typec_refs) if typec_refs is not None else bool(_TYPEC_PKG_RE.search(pkg))
            if is_typec and len(pmap) == 2:
                k0, k1 = sorted(pmap.keys())
                conn_ref, pair_pins = ref, (k0, k1)
                break
    if conn_ref is None or pair_pins is None:
        return None
    _, rx_ref = _pick_endpoint_refs(pads, pads, exclude_ref=conn_ref)
    if rx_ref is not None:
        others = [p for p in pads if p["ref"] == rx_ref]
    else:
        others = [p for p in pads if p["ref"] != conn_ref]
    if not others:
        return None
    pa = by_ref[conn_ref][pair_pins[0]]
    pb = by_ref[conn_ref][pair_pins[1]]
    graph = _NetCopperGraph(net, pads, tracks, arcs, vias, regions, ordered_layers)
    dst_ids = [p["id"] for p in others]
    la, _ = graph.shortest_pad_distance(pa["id"], dst_ids)
    lb, _ = graph.shortest_pad_distance(pb["id"], dst_ids)
    if la is None or lb is None:
        return None
    total_len = total_net_copper_length_mm(tracks, arcs)
    min_run = min(la, lb)
    stub_mm = max(0.0, total_len - min_run)
    d_ab = math.hypot(pa["c"][0] - pb["c"][0], pa["c"][1] - pb["c"][1])
    return {
        "connector": conn_ref,
        "pins": list(pair_pins),
        "d_ab_mm": round(d_ab, 4),
        "len_a_mm": round(la, 4),
        "len_b_mm": round(lb, 4),
        "min_run_mm": round(min_run, 4),
        "total_len_mm": round(total_len, 4),
        "stub_mm": round(stub_mm, 4),
    }


def _is_layer_transition_via(
    via: dict[str, Any],
    segs_by_layer: dict[str, list[dict[str, Any]]],
    net_pads: list[dict[str, Any]],
    net_region_polys: list[tuple[str, Any]],
    ordered_layers: list[str],
    *,
    snap_tol: float = 0.05,
) -> bool:
    """Return True if ``via`` connects copper on at least two distinct layers in its span."""
    span = set(_via_layer_span(via, ordered_layers))
    if len(span) < 2:
        return False
    vx, vy = float(via["x"]), float(via["y"])
    vr = float(via.get("d") or 0.0) / 2.0
    pt = Point(vx, vy)
    tol = vr + snap_tol
    touched: set[str] = set()
    for lay, recs in segs_by_layer.items():
        if lay not in span or lay in touched:
            continue
        for rec in recs:
            if pt.distance(rec["ls"]) <= tol + rec["w"] / 2.0:
                touched.add(lay)
                if len(touched) >= 2:
                    return True
                break
    for pad in net_pads:
        if pad.get("th"):
            continue
        pad_layers = span.intersection(pad.get("layers") or ())
        if not pad_layers or pad_layers <= touched:
            continue
        if pt.distance(pad["g"]) <= tol:
            touched.update(pad_layers)
            if len(touched) >= 2:
                return True
    for lay, poly in net_region_polys:
        if lay not in span or lay in touched:
            continue
        if pt.distance(poly) <= tol:
            touched.add(lay)
            if len(touched) >= 2:
                return True
    return len(touched) >= 2


def check_diff_pairs(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    *,
    pairs: list[tuple[str, str]] | None = None,
    auto: bool | None = None,
    placements: dict[str, Any] | None = None,
    skew_med_mm: float = 0.15,
    skew_high_mm: float = 0.50,
    max_gap_mm: float = 0.80,
    max_median_gap_mm: float = 0.80,
    gap_ratio: float = 2.5,
    coupling_window_mm: float = 2.5,
    sample_step_mm: float = 0.20,
    return_via_max_mm: float = 1.50,
) -> dict[str, Any]:
    """Audit differential pairs for shorts/overlaps, end-to-end/same-face skew, decoupling, and via symmetry."""
    ordered_layers = board_layers(board)
    has_multilayer_stack = len(board.get("layers") or []) >= 4
    comp_pkgs = {
        str(ref): str(comp.get("pkg") or "")
        for ref, comp in board.get("comps", {}).items()
    }
    typec_refs = {
        str(ref)
        for ref, comp in board.get("comps", {}).items()
        if isinstance(comp, dict) and _is_typec_receptacle(comp_pkgs.get(str(ref), ""), comp.get("pads") or [])
    }
    pads = effective_pad_geoms(board, placements)
    tracks, vias, arcs, regions = iter_merged_primitives(board, route)

    net_pads: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_tracks: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_arcs: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_vias: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    net_regions: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)

    for p in pads:
        if p["net"]:
            net_pads[p["net"]].append(p)
    for t in tracks:
        if t["net"]:
            net_tracks[t["net"]].append(t)
    for a in arcs:
        if a["net"]:
            net_arcs[a["net"]].append(a)
    for v in vias:
        if v["net"]:
            net_vias[v["net"]].append(v)
    for reg in regions:
        if reg["net"]:
            net_regions[reg["net"]].append(reg)

    gnd_via_pts: list[tuple[float, float, str]] = [
        (float(v["x"]), float(v["y"]), str(v["net"]))
        for v in vias
        if v.get("net") and _RETURN_GND_NET_RE.match(str(v["net"]).strip())
    ]
    check_return_vias = (
        float(return_via_max_mm) > 0.0
        and has_multilayer_stack
        and len(gnd_via_pts) > 0
    )

    active_nets = set(net_tracks.keys()) | set(net_arcs.keys()) | set(net_vias.keys())
    all_net_names = set(net_pads.keys()) | active_nets

    selected_pairs: list[tuple[str, str]] = []
    seen_pairs: set[frozenset[str]] = set()
    for p_net, n_net in pairs or []:
        key = frozenset((p_net, n_net))
        if key not in seen_pairs:
            selected_pairs.append((p_net, n_net))
            seen_pairs.add(key)
    use_auto = (not pairs) if auto is None else bool(auto)
    if use_auto:
        for p_net, n_net in auto_detect_diff_pairs(
            all_net_names,
            active_nets=active_nets,
            comps=board.get("comps"),
        ):
            key = frozenset((p_net, n_net))
            if key not in seen_pairs:
                selected_pairs.append((p_net, n_net))
                seen_pairs.add(key)

    pair_reports: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []

    def _add_finding(
        pair_label: str,
        net_p: str,
        net_n: str,
        kind: str,
        severity: str,
        detail: str,
        *,
        layer: str = "",
        x: float | None = None,
        y: float | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "pair": pair_label,
            "net_p": net_p,
            "net_n": net_n,
            "kind": kind,
            "severity": severity,
            "detail": detail,
            "layer": layer,
        }
        if x is not None and y is not None:
            item["x"] = round(float(x), 4)
            item["y"] = round(float(y), 4)
        if metrics:
            item["metrics"] = metrics
        findings.append(item)

    # Audit every connector once, including power-only parts and unrelated nets.
    # aoutline is already in board coordinates unless a placement overrides it.
    for ref, comp in board.get("comps", {}).items():
        outline = comp.get("aoutline") or []
        if len(outline) < 3:
            continue
        pins = {str(p.get("pin", "")).upper(): p.get("net") for p in comp.get("pads", [])}
        ab = ({"A6", "B6", "A7", "B7"} <= pins.keys()
              and pins["A6"] and pins["A7"] and pins["A6"] != pins["A7"]
              and pins["A6"] == pins["B6"] and pins["A7"] == pins["B7"])
        if not (ab or str(ref) in typec_refs):
            continue
        override = (placements or {}).get(ref)
        if override:
            outline = _transform_pad_poly(outline, comp, override)
        shell = Polygon(outline)
        if not shell.is_valid:
            shell = shell.buffer(0)
        if shell.is_empty:
            continue
        for via in vias:
            net = via["net"]
            if net.strip().upper() == "GND":
                continue
            center = Point(via["x"], via["y"])
            if shell.distance(center) >= via["d"] / 2:
                continue
            ring = center.buffer(via["d"] / 2, quad_segs=48).difference(
                center.buffer(via["h"] / 2, quad_segs=48)
            )
            if ring.intersection(shell).area <= 1e-10:
                continue
            _add_finding(str(ref), net, "", "TYPEC_VIA_IN_SHELL", "MEDIUM",
                         f"{via['id']} ({net}) under {ref} shell projection",
                         layer="MULTI", x=via["x"], y=via["y"])
            findings[-1].update(net=net, via_id=via["id"], connector=ref, x=via["x"], y=via["y"])

    for net_p, net_n in selected_pairs:
        pair_label = f"{net_p}/{net_n}"
        pp = net_pads.get(net_p, [])
        pn = net_pads.get(net_n, [])
        tp = net_tracks.get(net_p, [])
        tn = net_tracks.get(net_n, [])
        ap = net_arcs.get(net_p, [])
        an = net_arcs.get(net_n, [])
        vp = net_vias.get(net_p, [])
        vn = net_vias.get(net_n, [])
        rp = net_regions.get(net_p, [])
        rn = net_regions.get(net_n, [])

        total_p = total_net_copper_length_mm(tp, ap)
        total_n = total_net_copper_length_mm(tn, an)
        gp = _NetCopperGraph(net_p, pp, tp, ap, vp, rp, ordered_layers)
        gn = _NetCopperGraph(net_n, pn, tn, an, vn, rn, ordered_layers)

        segs_p = _segment_records_for_net(tp, ap)
        segs_n = _segment_records_for_net(tn, an)
        coupling = _sample_coupling_gaps(
            segs_p,
            segs_n,
            pads_p=pp,
            pads_n=pn,
            all_pads=pads,
            max_gap_mm=max_gap_mm,
            sample_step_mm=sample_step_mm,
            coupling_window_mm=coupling_window_mm,
        )

        report: dict[str, Any] = {
            "pair": pair_label,
            "net_p": net_p,
            "net_n": net_n,
            "total_length_p_mm": round(total_p, 4),
            "total_length_n_mm": round(total_n, 4),
            "via_count_p": len(vp),
            "via_count_n": len(vn),
            "coupling": coupling,
            "is_typec_dual_face": False,
        }

        typec = _find_typec_ab_connector(pp, pn, comp_pkgs=comp_pkgs, typec_refs=typec_refs)
        if typec is not None:
            conn_ref = typec["ref"]
            pin_mode = str(typec.get("pin_mode", "ab"))
            swapped = bool(typec.get("swapped"))
            g_f_p = gn if (pin_mode == "ab" and swapped) else gp
            g_f_n = gp if (pin_mode == "ab" and swapped) else gn
            pads_f_p = pn if (pin_mode == "ab" and swapped) else pp
            pads_f_n = pp if (pin_mode == "ab" and swapped) else pn
            tot_f_p = total_n if (pin_mode == "ab" and swapped) else total_p
            tot_f_n = total_p if (pin_mode == "ab" and swapped) else total_n
            _, rx_ref = _pick_endpoint_refs(pads_f_p, pads_f_n, exclude_ref=conn_ref)
            rx_ids_p = (
                [p["id"] for p in pads_f_p if p["ref"] == rx_ref]
                if rx_ref
                else [p["id"] for p in pads_f_p if p["ref"] != conn_ref]
            )
            rx_ids_n = (
                [p["id"] for p in pads_f_n if p["ref"] == rx_ref]
                if rx_ref
                else [p["id"] for p in pads_f_n if p["ref"] != conn_ref]
            )

            f1_p, f1_n = typec["face1"]
            f2_p, f2_n = typec["face2"]
            p1_pin, n1_pin = str(f1_p["pin"]).upper(), str(f1_n["pin"]).upper()
            p2_pin, n2_pin = str(f2_p["pin"]).upper(), str(f2_n["pin"]).upper()

            len_p1, rx_p1 = g_f_p.shortest_pad_distance(f1_p["id"], rx_ids_p)
            len_p2, _ = g_f_p.shortest_pad_distance(f2_p["id"], rx_ids_p)
            len_n1, rx_n1 = g_f_n.shortest_pad_distance(f1_n["id"], rx_ids_n)
            len_n2, _ = g_f_n.shortest_pad_distance(f2_n["id"], rx_ids_n)

            report["is_typec_dual_face"] = True
            report["typec_connector"] = conn_ref
            report["receiver"] = rx_ref
            report["receiver_pads"] = {"D+": rx_p1, "D-": rx_n1}
            if None not in (len_p1, len_p2, len_n1, len_n2):
                assert (
                    len_p1 is not None
                    and len_p2 is not None
                    and len_n1 is not None
                    and len_n2 is not None
                )
                skew_f1 = len_p1 - len_n1
                skew_f2 = len_p2 - len_n2
                cross_p1_n2 = len_p1 - len_n2
                cross_p2_n1 = len_p2 - len_n1
                stub_p = max(0.0, tot_f_p - min(len_p1, len_p2))
                stub_n = max(0.0, tot_f_n - min(len_n1, len_n2))
                launch_p_pad, launch_p = (f1_p, p1_pin) if len_p1 <= len_p2 else (f2_p, p2_pin)
                launch_n = n1_pin if len_n1 <= len_n2 else n2_pin
                diff_p = abs(len_p1 - len_p2)
                diff_n = abs(len_n1 - len_n2)
                cross_face = (
                    diff_p >= 0.25
                    and diff_n >= 0.25
                    and (
                        (launch_p == p1_pin and launch_n == n2_pin)
                        or (launch_p == p2_pin and launch_n == n1_pin)
                    )
                ) or (
                    min(abs(skew_f1), abs(skew_f2)) > skew_high_mm
                    and max(abs(cross_p1_n2), abs(cross_p2_n1)) <= skew_med_mm
                )
                f1_key = (min(len_p1, len_n1), max(len_p1, len_n1))
                f2_key = (min(len_p2, len_n2), max(len_p2, len_n2))
                if (f2_key[0] < f1_key[0] - 1e-6) or (
                    abs(f2_key[0] - f1_key[0]) <= 1e-6 and f2_key[1] < f1_key[1] - 1e-6
                ):
                    primary_pins, secondary_pins = [p2_pin, n2_pin], [p1_pin, n1_pin]
                    primary_skew, secondary_skew = skew_f2, skew_f1
                else:
                    primary_pins, secondary_pins = [p1_pin, n1_pin], [p2_pin, n2_pin]
                    primary_skew, secondary_skew = skew_f1, skew_f2

                typec_metrics: dict[str, Any] = {
                    "pin_mode": pin_mode,
                    "face1_pins": [p1_pin, n1_pin],
                    "face2_pins": [p2_pin, n2_pin],
                    "primary_face_pins": primary_pins,
                    "secondary_face_pins": secondary_pins,
                    "primary_face_skew_mm": round(primary_skew, 4),
                    "secondary_face_skew_mm": round(secondary_skew, 4),
                    "pin_lengths_p_mm": {p1_pin: round(len_p1, 4), p2_pin: round(len_p2, 4)},
                    "pin_lengths_n_mm": {n1_pin: round(len_n1, 4), n2_pin: round(len_n2, 4)},
                    "launch_p": launch_p,
                    "launch_n": launch_n,
                    "stub_p_mm": round(stub_p, 4),
                    "stub_n_mm": round(stub_n, 4),
                    "cross_face_launch": cross_face,
                }
                if pin_mode == "ab":
                    typec_metrics.update(
                        {
                            "len_a6_mm": round(len_p1, 4),
                            "len_b6_mm": round(len_p2, 4),
                            "len_a7_mm": round(len_n1, 4),
                            "len_b7_mm": round(len_n2, 4),
                            "skew_a6_a7_mm": round(skew_f1, 4),
                            "skew_b6_b7_mm": round(skew_f2, 4),
                            "cross_a6_b7_mm": round(cross_p1_n2, 4),
                            "cross_b6_a7_mm": round(cross_p2_n1, 4),
                        }
                    )
                report["typec"] = typec_metrics
                cx, cy = launch_p_pad["c"]
                launch_layer = next(iter(launch_p_pad["layers"]), "")
                if cross_face:
                    _add_finding(
                        pair_label,
                        net_p,
                        net_n,
                        "CROSS_FACE_USB_LAUNCH",
                        "HIGH",
                        (
                            f"Type-C {conn_ref} cross-face launch detected ({launch_p}/{launch_n}): "
                            f"cross skew {p1_pin}-{n2_pin}={cross_p1_n2:+.4f}mm / "
                            f"{p2_pin}-{n1_pin}={cross_p2_n1:+.4f}mm masks "
                            f"true same-face skew {p1_pin}-{n1_pin}={skew_f1:+.4f}mm, "
                            f"{p2_pin}-{n2_pin}={skew_f2:+.4f}mm"
                        ),
                        layer=launch_layer,
                        x=cx,
                        y=cy,
                        metrics=report["typec"],
                    )
                worst_skew = max(abs(primary_skew), abs(secondary_skew))
                p_lbl = f"{primary_pins[0]}-{primary_pins[1]}"
                s_lbl = f"{secondary_pins[0]}-{secondary_pins[1]}"
                if worst_skew > skew_high_mm:
                    _add_finding(
                        pair_label,
                        net_p,
                        net_n,
                        "DIFF_SKEW",
                        "HIGH",
                        (
                            f"Type-C {conn_ref} same-face skew exceeds {skew_high_mm:.2f}mm: "
                            f"{p_lbl}={primary_skew:+.4f}mm (primary), "
                            f"{s_lbl}={secondary_skew:+.4f}mm (secondary)"
                        ),
                        layer=launch_layer,
                        x=cx,
                        y=cy,
                        metrics=report["typec"],
                    )
                elif worst_skew > skew_med_mm:
                    _add_finding(
                        pair_label,
                        net_p,
                        net_n,
                        "DIFF_SKEW",
                        "MEDIUM",
                        (
                            f"Type-C {conn_ref} same-face skew exceeds {skew_med_mm:.2f}mm: "
                            f"{p_lbl}={primary_skew:+.4f}mm (primary), "
                            f"{s_lbl}={secondary_skew:+.4f}mm (secondary)"
                        ),
                        layer=launch_layer,
                        x=cx,
                        y=cy,
                        metrics=report["typec"],
                    )
        else:
            src_ref, dst_ref = _pick_endpoint_refs(pp, pn)
            len_p: float | None = None
            len_n: float | None = None
            if src_ref and dst_ref:
                src_p = [p["id"] for p in pp if p["ref"] == src_ref]
                dst_p = [p["id"] for p in pp if p["ref"] == dst_ref]
                src_n = [p["id"] for p in pn if p["ref"] == src_ref]
                dst_n = [p["id"] for p in pn if p["ref"] == dst_ref]
                if src_p and dst_p:
                    len_p, _ = gp.shortest_pad_distance(src_p[0], dst_p)
                if src_n and dst_n:
                    len_n, _ = gn.shortest_pad_distance(src_n[0], dst_n)
            if len_p is None or len_n is None:
                len_p, len_n = total_p, total_n
                method = "total_copper"
            else:
                method = "end_to_end"
            skew = len_p - len_n
            report["endpoints"] = {"src": src_ref, "dst": dst_ref, "method": method}
            report["path_length_p_mm"] = round(len_p, 4)
            report["path_length_n_mm"] = round(len_n, 4)
            report["skew_mm"] = round(skew, 4)
            total_delta = total_p - total_n
            report["total_length_delta_mm"] = round(total_delta, 4)
            refs_p = {p["ref"] for p in pp}
            refs_n = {p["ref"] for p in pn}
            unshared_p = sorted(refs_p - refs_n)
            unshared_n = sorted(refs_n - refs_p)
            if (
                method == "end_to_end"
                and (unshared_p or unshared_n)
                and not _NON_SIGNAL_NET_RE.search(net_p)
                and not _NON_SIGNAL_NET_RE.search(net_n)
                and abs(skew) <= skew_med_mm
                and abs(total_delta) > skew_high_mm
            ):
                ub_sev = "HIGH" if abs(total_delta) > max(skew_high_mm * 2.0, 1.0) else "MEDIUM"
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_UNMATCHED_BRANCH_SKEW",
                    ub_sev,
                    (
                        f"unmatched branch total-copper skew {total_delta:+.4f}mm exceeds "
                        f"{skew_high_mm:.2f}mm while {method} ({src_ref}->{dst_ref}) appears matched "
                        f"({skew:+.4f}mm; total {total_p:.4f} vs {total_n:.4f}mm; "
                        f"unshared refs +{unshared_p}/-{unshared_n})"
                    ),
                    metrics={
                        "total_length_delta_mm": round(total_delta, 4),
                        "total_length_p_mm": round(total_p, 4),
                        "total_length_n_mm": round(total_n, 4),
                        "e2e_skew_mm": round(skew, 4),
                        "e2e_src": src_ref,
                        "e2e_dst": dst_ref,
                        "unshared_refs_p": unshared_p,
                        "unshared_refs_n": unshared_n,
                    },
                )
            if abs(skew) > skew_high_mm:
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_SKEW",
                    "HIGH",
                    f"differential skew {skew:+.4f}mm exceeds {skew_high_mm:.2f}mm ({method}: {len_p:.4f} vs {len_n:.4f}mm)",
                    metrics={"skew_mm": round(skew, 4), "len_p_mm": round(len_p, 4), "len_n_mm": round(len_n, 4), "method": method},
                )
            elif abs(skew) > skew_med_mm:
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_SKEW",
                    "MEDIUM",
                    f"differential skew {skew:+.4f}mm exceeds {skew_med_mm:.2f}mm ({method}: {len_p:.4f} vs {len_n:.4f}mm)",
                    metrics={"skew_mm": round(skew, 4), "len_p_mm": round(len_p, 4), "len_n_mm": round(len_n, 4), "method": method},
                )

        # Same-layer differential copper short / overlap check (must never pass with 0 HIGH)
        short_hits = _detect_same_layer_diff_shorts(segs_p, segs_n)
        min_g = coupling.get("min_gap_mm")
        if not short_hits and min_g is not None and float(min_g) <= 0.0:
            loc = coupling.get("min_gap_location") or {}
            short_hits = [
                {
                    "layer": str(loc.get("layer", "")),
                    "min_gap_mm": round(float(min_g), 4),
                    "min_center_mm": round(
                        float(loc.get("center_mm", coupling.get("min_center_mm") or 0.0)),
                        4,
                    ),
                    "hit_count": 1,
                    "x": round(float(loc["x"]), 4) if loc.get("x") is not None else 0.0,
                    "y": round(float(loc["y"]), 4) if loc.get("y") is not None else 0.0,
                }
            ]
        if short_hits:
            report["short_detected"] = True
            report["short_count"] = sum(int(sh["hit_count"]) for sh in short_hits)
            coupling["short_detected"] = True
            coupling["coupling_valid"] = False
            for sh in short_hits:
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_SHORT",
                    "HIGH",
                    (
                        f"same-layer copper short/overlap between {net_p} and {net_n} on {sh['layer']}: "
                        f"min edge gap {sh['min_gap_mm']:.4f}mm (center {sh['min_center_mm']:.4f}mm, "
                        f"contacts={sh['hit_count']})"
                    ),
                    layer=str(sh["layer"]),
                    x=sh["x"],
                    y=sh["y"],
                    metrics=sh,
                )

        # Coupling gap check (localized excursion or sustained loose coupling)
        mg = coupling.get("max_gap_mm")
        med = coupling.get("median_gap_mm")
        sc = int(coupling.get("sample_count") or 0)
        raw_sc = int(
            coupling["raw_masked_sample_count"]
            if "raw_masked_sample_count" in coupling
            else sc
        )
        if mg is not None and med is not None:
            if mg > max_gap_mm and mg > gap_ratio * max(med, 0.05):
                loc = coupling.get("max_gap_location") or {}
                sev = "HIGH" if mg > 1.20 else "MEDIUM"
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_DECOUPLED",
                    sev,
                    (
                        f"localized decoupling on {loc.get('layer', '')}: "
                        f"max edge gap {mg:.3f}mm > {max_gap_mm:.2f}mm and "
                        f"{mg / max(med, 0.05):.2f}x median {med:.3f}mm"
                    ),
                    layer=str(loc.get("layer", "")),
                    x=loc.get("x"),
                    y=loc.get("y"),
                    metrics={**coupling, "mode": "localized_excursion"},
                )
            elif (
                max_median_gap_mm > 0.0
                and sc >= 4
                and med > max_median_gap_mm
                and raw_sc > 0
            ):
                # When raw_masked_sample_count == 0, 100% of the co-layer run sits
                # inside immutable wide-pitch endpoint breakout corridors; keep the
                # shrunk/unmasked metrics for visibility without emitting a false
                # sustained_median DIFF_DECOUPLED finding.
                loc = coupling.get("max_gap_location") or {}
                sev = "HIGH" if med > 1.20 else "MEDIUM"
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_DECOUPLED",
                    sev,
                    (
                        f"sustained loose coupling on {loc.get('layer', '')}: "
                        f"median edge gap {med:.3f}mm > {max_median_gap_mm:.2f}mm "
                        f"(max {mg:.3f}mm, samples={sc})"
                    ),
                    layer=str(loc.get("layer", "")),
                    x=loc.get("x"),
                    y=loc.get("y"),
                    metrics={
                        **coupling,
                        "mode": "sustained_median",
                        "max_median_gap_mm": float(max_median_gap_mm),
                    },
                )

        # Via transition symmetry check
        if len(vp) != len(vn):
            _add_finding(
                pair_label,
                net_p,
                net_n,
                "DIFF_VIA_ASYMMETRY",
                "MEDIUM",
                f"asymmetric layer-transition via count: {net_p}={len(vp)} vs {net_n}={len(vn)}",
                metrics={"via_count_p": len(vp), "via_count_n": len(vn)},
            )

        # Multilayer layer-transition ground return-via proximity check
        if check_return_vias:
            max_ret_dist: float | None = None
            ret_missing_cnt = 0
            for net_name, net_vs, net_segs, net_pd, net_regs in (
                (net_p, vp, segs_p, pp, rp),
                (net_n, vn, segs_n, pn, rn),
            ):
                if not net_vs:
                    continue
                reg_polys: list[tuple[str, Any]] = []
                for reg in net_regs:
                    poly = region_polygon(reg)
                    if not poly.is_empty:
                        reg_polys.append((str(reg["layer"]), poly))
                for v in net_vs:
                    if not _is_layer_transition_via(
                        v, net_segs, net_pd, reg_polys, ordered_layers
                    ):
                        continue
                    vx, vy = float(v["x"]), float(v["y"])
                    best_d = math.inf
                    best_gnd_net = ""
                    for gx, gy, gnet in gnd_via_pts:
                        d = math.hypot(vx - gx, vy - gy)
                        if d < best_d:
                            best_d = d
                            best_gnd_net = gnet
                    if max_ret_dist is None or best_d > max_ret_dist:
                        max_ret_dist = best_d
                    if best_d > return_via_max_mm:
                        ret_missing_cnt += 1
                        sev = "HIGH" if best_d > 3.00 else "MEDIUM"
                        _add_finding(
                            pair_label,
                            net_p,
                            net_n,
                            "DIFF_RETURN_VIA_MISSING",
                            sev,
                            (
                                f"layer-transition via on {net_name} at ({vx:.4f}, {vy:.4f}) "
                                f"lacks nearby ground return via: nearest_gnd_via_mm={best_d:.4f} "
                                f"({best_gnd_net}) > threshold_mm={float(return_via_max_mm):.2f}"
                            ),
                            layer="MULTI",
                            x=round(vx, 4),
                            y=round(vy, 4),
                            metrics={
                                "net": net_name,
                                "nearest_gnd_via_mm": round(best_d, 4),
                                "nearest_gnd_net": best_gnd_net,
                                "threshold_mm": float(return_via_max_mm),
                            },
                        )
            report["return_via_max_dist_mm"] = (
                round(max_ret_dist, 4) if max_ret_dist is not None else None
            )
            report["return_via_missing_count"] = ret_missing_cnt

        # Split-layer decoupled routing check (tighter coupled-pair window than outlier sampling)
        split_runs = _detect_split_layer_runs(
            segs_p,
            segs_n,
            net_p,
            net_n,
            split_layer_min_mm=0.50,
            coupling_window_mm=min(float(coupling_window_mm), 1.50),
        )
        if split_runs:
            report["split_layer_runs"] = split_runs
            for sr in split_runs:
                ol_s = ",".join(sr["other_layers"]) or "none"
                d_txt = (
                    f", lateral={sr['min_other_dist_mm']:.3f}mm"
                    if sr.get("min_other_dist_mm") is not None
                    else ""
                )
                _add_finding(
                    pair_label,
                    net_p,
                    net_n,
                    "DIFF_SPLIT_LAYER",
                    "HIGH",
                    (
                        f"split-layer differential routing: {sr['net']} runs "
                        f"{sr['split_len_mm']:.3f}mm on {sr['layer']} without matched "
                        f"{sr['partner_net']} companion (partner on {ol_s}{d_txt})"
                    ),
                    layer=str(sr["layer"]),
                    x=sr["x"],
                    y=sr["y"],
                    metrics=sr,
                )

        pair_reports.append(report)

    summary = dict(sorted(collections.Counter(f["kind"] for f in findings).items()))
    high_count = sum(1 for f in findings if f["severity"] == "HIGH")
    med_count = sum(1 for f in findings if f["severity"] == "MEDIUM")
    return {
        "ok": len(findings) == 0,
        "pair_count": len(pair_reports),
        "finding_count": len(findings),
        "high_count": high_count,
        "medium_count": med_count,
        "summary": summary,
        "thresholds": {
            "skew_med_mm": float(skew_med_mm),
            "skew_high_mm": float(skew_high_mm),
            "max_gap_mm": float(max_gap_mm),
            "max_median_gap_mm": float(max_median_gap_mm),
            "gap_ratio": float(gap_ratio),
            "coupling_window_mm": float(coupling_window_mm),
            "return_via_max_mm": float(return_via_max_mm),
        },
        "pairs": pair_reports,
        "findings": findings,
    }
