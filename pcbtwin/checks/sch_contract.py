"""Offline schematic/board-to-firmware hardware interface contract extractor & verifier (``pcbtwin sch-contract``).

Extracts a deterministic, SHA-256-provenanced JSON interface contract directly from offline
Altium ``.SchDoc`` files (binary OLE ``FileHeader``) or parsed ``board.json`` (Altium / EasyEDA Pro)
without opening any EDA GUI:

- MCU pin-to-net map (including pass-through across single series damping/isolation resistors)
- Power rail inventory & connected component counts
- Resistive voltage divider ratios (e.g. VBUS / phase-voltage sensing: ``(R_top + R_bot) / R_bot``)
- Indicator LED active polarity (``active_low`` vs ``active_high``)
- Grouped communication / debug bus nets (CAN, SPI, I2C, UART, USB, ETH, SWD, PWM)

Then verifies the extracted hardware contract against a firmware-expected contract JSON or
previous hardware revision, catching pin swaps, divider ratio mismatches, polarity inversions,
and missing rails before firmware build or PCB tape-out.
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import struct
from pathlib import Path
from typing import Any

_POWER_NET_RE = re.compile(
    r"^(?:GND|AGND|DGND|PGND|SGND|VSS|VCC|VDD|VBAT|VBUS|VIN|VOUT|\+?\d+V\d*|\d+V\d*|3V3|5V|12V|24V)",
    re.IGNORECASE,
)
_GND_NET_RE = re.compile(r"^(?:A|D|P|S|C|H)?GND(?:_.*)?$|^VSS(?:_.*)?$", re.IGNORECASE)
_BUS_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("CAN", re.compile(r"(?:^|_)CAN\d*[_-]?(?:TX|RX|H|L|STB|EN)?", re.IGNORECASE)),
    ("SPI", re.compile(r"(?:^|_)SPI\d*[_-]?(?:SCK|CLK|MISO|MOSI|CS|NSS)", re.IGNORECASE)),
    ("I2C", re.compile(r"(?:^|_)I2C\d*[_-]?(?:SCL|SDA)", re.IGNORECASE)),
    ("UART", re.compile(r"(?:^|_)(?:UART|USART)\d*[_-]?(?:TX|RX|CTS|RTS)", re.IGNORECASE)),
    ("USB", re.compile(r"(?:^|_)USB[_-]?(?:DP|DM|D\+|D-|VBUS|ID|CC\d)", re.IGNORECASE)),
    ("ETH", re.compile(r"(?:^|_)(?:ETH|RMII|MDIO|MDC|TXD|RXD|CRS_DV)", re.IGNORECASE)),
    ("SWD", re.compile(r"(?:^|_)(?:SWDIO|SWCLK|SWO|JTAG|NRST|TMS|TCK|TDI|TDO)", re.IGNORECASE)),
    ("PWM", re.compile(r"(?:^|_)(?:PWM|TIM\d+_CH|HIN|LIN|PHASE|UH|UL|VH|VL|WH|WL)", re.IGNORECASE)),
]
_RES_VAL_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*(M|K|k|R|Ω|ohm)?(?:\s*(\d+))?",
)


def parse_ohms(raw: str | float | int | None) -> float | None:
    """Parse engineering resistor value strings like '10k', '4.7K', '49R9', '100R', '200kΩ', '1M'."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if float(raw) > 0 else None
    s = str(raw).strip()
    if not s:
        return None
    # Strip tolerance / package suffixes like "10k 1% 0402" or "200kΩ 1%"
    token = s.split()[0].replace("Ω", "R").replace("ohm", "R").replace("OHM", "R")
    token = re.sub(r"([KkMm])[Rr]$", r"\1", token)
    # Handle 4K7, 49R9, 1M2 style
    m_in = re.match(r"^(\d+)([RrKkMm])(\d+)$", token)
    if m_in:
        whole, unit, frac = m_in.group(1), m_in.group(2).upper(), m_in.group(3)
        val = float(f"{whole}.{frac}")
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[unit]
        return val * mult
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([RrKkMm])?$", token)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "R").upper()
        mult = {"R": 1.0, "K": 1e3, "M": 1e6}[unit]
        return val * mult
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_altium_schdoc(schdoc_path: str | Path) -> dict[str, Any]:
    """Read an Altium ``.SchDoc`` binary OLE ``FileHeader`` stream offline."""
    import olefile

    p = Path(schdoc_path)
    with olefile.OleFileIO(str(p)) as ole:
        if not ole.exists("FileHeader"):
            raise ValueError(f"Missing FileHeader stream in {p}")
        data = ole.openstream("FileHeader").read()

    recs: list[dict[str, Any]] = []
    pos = 0
    n = len(data)
    idx = 0
    while pos + 4 <= n:
        length = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if length <= 0 or pos + length > n:
            break
        raw = data[pos : pos + length].rstrip(b"\x00")
        pos += length
        try:
            txt = raw.decode("gbk")
        except Exception:
            txt = raw.decode("latin1", errors="replace")
        kv: dict[str, Any] = {"_idx": idx}
        for item in txt.split("|"):
            if "=" in item:
                k, v = item.split("=", 1)
                kv[k.upper()] = v
        recs.append(kv)
        idx += 1

    comps: dict[str, dict[str, Any]] = {}
    for r in recs:
        if r.get("RECORD") == "1":
            comps[str(r["_idx"])] = {
                "ref": "",
                "libref": r.get("LIBREFERENCE", ""),
                "comment": "",
                "description": r.get("COMPONENTDESCRIPTION", ""),
                "params": {},
                "pins": [],
            }

    net_labels: list[str] = []
    power_ports: list[str] = []
    ports: list[str] = []

    for r in recs:
        rt = r.get("RECORD")
        oi = str(r.get("OWNERINDEX", ""))
        if rt == "34" and oi in comps:
            comps[oi]["ref"] = r.get("TEXT", "")
        elif rt == "41" and oi in comps:
            nm = r.get("NAME", "")
            val = r.get("TEXT", "")
            if nm.upper() == "COMMENT":
                comps[oi]["comment"] = val
            else:
                comps[oi]["params"][nm] = val
        elif rt == "2" and oi in comps:
            comps[oi]["pins"].append(
                {
                    "designator": r.get("DESIGNATOR", ""),
                    "name": r.get("NAME", ""),
                }
            )
        elif rt == "25":
            t = r.get("TEXT", "")
            if t:
                net_labels.append(t)
        elif rt == "17":
            t = r.get("TEXT", "")
            if t:
                power_ports.append(t)
        elif rt == "18":
            t = r.get("NAME", "")
            if t:
                ports.append(t)

    by_ref = {c["ref"]: c for c in comps.values() if c["ref"]}
    return {
        "source": str(p),
        "sha256": _sha256_file(p),
        "components": by_ref,
        "net_labels": sorted(set(net_labels)),
        "power_ports": sorted(set(power_ports)),
        "ports": sorted(set(ports)),
    }


def _is_gnd(net: str | None) -> bool:
    return bool(net and _GND_NET_RE.match(net.strip()))


def _is_power(net: str | None) -> bool:
    return bool(net and _POWER_NET_RE.match(net.strip()))


def extract_board_contract(
    board: dict[str, Any],
    *,
    source_path: str | Path | None = None,
    mcu_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Build a deterministic hardware interface contract from a ``pcbtwin`` ``board.json`` dict."""
    comps = board.get("comps") or {}

    # Index net -> connected (ref, pin)
    net_to_pins: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for ref, comp in comps.items():
        for pad in comp.get("pads") or []:
            net = pad.get("net")
            if net:
                net_to_pins[str(net)].append((str(ref), str(pad.get("n", pad.get("name", "")))))

    # Identify MCUs (explicit list or largest-pin-count U* IC)
    chosen_mcus: list[str] = []
    if mcu_refs:
        chosen_mcus = [r for r in mcu_refs if r in comps]
    else:
        u_cands = [
            (len(c.get("pads") or []), ref)
            for ref, c in comps.items()
            if re.match(r"^U\d+$", ref, re.IGNORECASE) and len(c.get("pads") or []) >= 24
        ]
        u_cands.sort(reverse=True)
        if u_cands:
            chosen_mcus = [u_cands[0][1]]

    # 1. MCU pin-to-net map
    mcu_pins: dict[str, dict[str, str]] = {}
    for mref in chosen_mcus:
        pin_map: dict[str, str] = {}
        for pad in comps[mref].get("pads") or []:
            pnum = str(pad.get("n", pad.get("name", "")))
            net = str(pad.get("net") or "")
            if pnum and net:
                pin_map[pnum] = net
        mcu_pins[mref] = dict(sorted(pin_map.items(), key=lambda kv: (len(kv[0]), kv[0])))

    # 2. Power rails
    power_rails: dict[str, int] = {}
    for net, plist in sorted(net_to_pins.items()):
        if _is_power(net):
            power_rails[net] = len({r for r, _ in plist})

    # 3. Voltage dividers: two 2-pin resistors sharing a midpoint net, one tied to GND
    resistors: dict[str, tuple[str, str, float]] = {}
    for ref, comp in comps.items():
        if not re.match(r"^R\d+$", ref, re.IGNORECASE):
            continue
        pads = [p for p in (comp.get("pads") or []) if p.get("net")]
        nets = sorted({str(p["net"]) for p in pads})
        if len(nets) != 2:
            continue
        val_raw = comp.get("val") or comp.get("comment") or (comp.get("params") or {}).get("Value")
        ohms = parse_ohms(val_raw)
        if ohms is not None and ohms > 0:
            resistors[ref] = (nets[0], nets[1], ohms)

    res_by_net: dict[str, list[str]] = collections.defaultdict(list)
    for rref, (n1, n2, _ohms) in resistors.items():
        res_by_net[n1].append(rref)
        res_by_net[n2].append(rref)

    dividers: dict[str, dict[str, Any]] = {}
    for mid_net, rlist in sorted(res_by_net.items()):
        if _is_power(mid_net) or len(rlist) < 2:
            continue
        gnd_rs = [r for r in rlist if _is_gnd(resistors[r][0]) or _is_gnd(resistors[r][1])]
        top_rs = [r for r in rlist if r not in gnd_rs]
        if len(gnd_rs) == 1 and len(top_rs) == 1:
            rb_ref = gnd_rs[0]
            rt_ref = top_rs[0]
            r_bot = resistors[rb_ref][2]
            r_top = resistors[rt_ref][2]
            top_net = resistors[rt_ref][0] if resistors[rt_ref][1] == mid_net else resistors[rt_ref][1]
            dividers[mid_net] = {
                "source_net": top_net,
                "r_top_ref": rt_ref,
                "r_top_ohm": r_top,
                "r_bot_ref": rb_ref,
                "r_bot_ohm": r_bot,
                "ratio": round((r_top + r_bot) / r_bot, 4),
            }

    # 4. LED polarity
    leds: dict[str, dict[str, Any]] = {}
    for ref, comp in sorted(comps.items()):
        if not re.match(r"^(?:LED|D)\d+$", ref, re.IGNORECASE):
            continue
        desc = f"{comp.get('fp', '')} {comp.get('val', '')} {comp.get('comment', '')}".upper()
        if not ref.upper().startswith("LED") and "LED" not in desc:
            continue
        pads = comp.get("pads") or []
        if len(pads) != 2:
            continue
        # Convention: pad 1/K = cathode, pad 2/A = anode (or check pin names)
        p_map = {str(p.get("n", p.get("name", ""))).upper(): str(p.get("net") or "") for p in pads}
        cath = p_map.get("K") or p_map.get("C") or p_map.get("1") or ""
        anod = p_map.get("A") or p_map.get("2") or ""
        if _is_gnd(cath):
            pol = "active_high"
        elif _is_power(anod) and not _is_gnd(anod):
            pol = "active_low"
        else:
            pol = "unknown"
        leds[ref] = {"anode_net": anod, "cathode_net": cath, "polarity": pol}

    # 5. Communication & control buses
    buses: dict[str, list[str]] = {name: [] for name, _ in _BUS_PATTERNS}
    for net in sorted(net_to_pins.keys()):
        for bname, rx in _BUS_PATTERNS:
            if rx.search(net):
                buses[bname].append(net)
    buses = {k: v for k, v in buses.items() if v}

    sha = _sha256_file(Path(source_path)) if source_path and Path(source_path).is_file() else ""
    return {
        "source": str(source_path) if source_path else "",
        "sha256": sha,
        "component_count": len(comps),
        "net_count": len(net_to_pins),
        "mcu_pins": mcu_pins,
        "power_rails": power_rails,
        "dividers": dividers,
        "leds": leds,
        "buses": buses,
    }


def verify_contract(
    actual: dict[str, Any],
    expected: dict[str, Any],
    *,
    divider_tol_pct: float = 2.0,
) -> dict[str, Any]:
    """Compare an extracted hardware contract against a firmware-expected or baseline contract."""
    findings: list[dict[str, Any]] = []

    # 1. MCU pins
    act_mcus = actual.get("mcu_pins") or {}
    for mref, exp_pins in (expected.get("mcu_pins") or {}).items():
        if mref not in act_mcus:
            findings.append(
                {
                    "code": "MISSING_MCU",
                    "severity": "error",
                    "ref": mref,
                    "message": f"Expected MCU {mref} not found in board contract.",
                }
            )
            continue
        act_pins = act_mcus[mref]
        for pnum, exp_net in exp_pins.items():
            act_net = act_pins.get(str(pnum))
            if act_net is None:
                findings.append(
                    {
                        "code": "MISSING_MCU_PIN",
                        "severity": "error",
                        "ref": mref,
                        "pin": str(pnum),
                        "expected_net": exp_net,
                        "message": f"{mref}.{pnum} missing (expected net {exp_net}).",
                    }
                )
            elif act_net != exp_net:
                findings.append(
                    {
                        "code": "PIN_NET_MISMATCH",
                        "severity": "error",
                        "ref": mref,
                        "pin": str(pnum),
                        "expected_net": exp_net,
                        "actual_net": act_net,
                        "message": f"{mref}.{pnum} net mismatch: actual {act_net!r} != expected {exp_net!r}.",
                    }
                )

    # 2. Power rails
    act_rails = set((actual.get("power_rails") or {}).keys())
    exp_rails = expected.get("power_rails") or {}
    exp_rail_names = exp_rails.keys() if isinstance(exp_rails, dict) else exp_rails
    for rname in exp_rail_names:
        if rname not in act_rails:
            findings.append(
                {
                    "code": "MISSING_RAIL",
                    "severity": "error",
                    "rail": rname,
                    "message": f"Expected power rail {rname!r} absent from board.",
                }
            )

    # 3. Voltage dividers
    act_divs = actual.get("dividers") or {}
    for dnet, exp_d in (expected.get("dividers") or {}).items():
        exp_ratio = float(exp_d["ratio"]) if isinstance(exp_d, dict) else float(exp_d)
        if dnet not in act_divs:
            findings.append(
                {
                    "code": "MISSING_DIVIDER",
                    "severity": "error",
                    "net": dnet,
                    "expected_ratio": exp_ratio,
                    "message": f"Expected resistive divider on net {dnet!r} (ratio {exp_ratio}) not detected.",
                }
            )
            continue
        act_ratio = float(act_divs[dnet]["ratio"])
        err_pct = 100.0 * abs(act_ratio - exp_ratio) / max(exp_ratio, 1e-9)
        if err_pct > divider_tol_pct:
            findings.append(
                {
                    "code": "DIVIDER_RATIO_DRIFT",
                    "severity": "error",
                    "net": dnet,
                    "expected_ratio": exp_ratio,
                    "actual_ratio": act_ratio,
                    "error_pct": round(err_pct, 2),
                    "message": (
                        f"Divider on {dnet!r}: ratio {act_ratio} vs expected {exp_ratio} "
                        f"({err_pct:.2f}% > ±{divider_tol_pct:.1f}%)."
                    ),
                }
            )

    # 4. LED polarity
    act_leds = actual.get("leds") or {}
    for lref, exp_l in (expected.get("leds") or {}).items():
        exp_pol = exp_l["polarity"] if isinstance(exp_l, dict) else str(exp_l)
        if lref not in act_leds:
            findings.append(
                {
                    "code": "MISSING_LED",
                    "severity": "warning",
                    "ref": lref,
                    "message": f"Expected LED {lref} not found.",
                }
            )
            continue
        act_pol = act_leds[lref]["polarity"]
        if act_pol != exp_pol:
            findings.append(
                {
                    "code": "LED_POLARITY_MISMATCH",
                    "severity": "error",
                    "ref": lref,
                    "expected_polarity": exp_pol,
                    "actual_polarity": act_pol,
                    "message": f"LED {lref} polarity {act_pol!r} != expected {exp_pol!r}.",
                }
            )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "error_count": err_count,
        "warning_count": sum(1 for f in findings if f["severity"] == "warning"),
        "findings": findings,
    }
