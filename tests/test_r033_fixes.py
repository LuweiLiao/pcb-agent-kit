"""Synthetic unit and CLI tests for A-R033-1 (POWER_OR_GND_NET_RE prefixed decimal rails)."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks._geom import is_power_or_gnd_net
from pcbtwin.cli import main as cli_main


def _pad(pin: str, net: str, ax: float, ay: float, layer: str = "TOP") -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "hole": 0.0,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "rect",
        "w": 0.8,
        "h": 0.8,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _board(comps: dict, tracks: list, vias: list | None = None) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": comps,
        "tracks": tracks,
        "arcs": [],
        "vias": list(vias or []),
        "regions": [],
    }


def _detour_net(
    idx: int,
    net: str,
    y0: float,
    comps: dict,
    tracks: list,
    *,
    detour: bool = True,
) -> None:
    comps[f"J{idx}A"] = {"pkg": "HDR-2", "pads": [_pad("1", net, -10.0, y0)]}
    comps[f"J{idx}B"] = {"pkg": "HDR-2", "pads": [_pad("1", net, 10.0, y0)]}
    if detour:
        pts = [[-10.0, y0], [-10.0, y0 + 10.0], [10.0, y0 + 10.0], [10.0, y0]]
    else:
        pts = [[-10.0, y0], [10.0, y0]]
    tracks.append({"id": f"t_{idx}", "layer": "TOP", "net": net, "w": 0.2, "pts": pts})


def test_is_power_or_gnd_net_prefixed_decimal_rails_and_negative_controls() -> None:
    positive_rails = (
        "A1.9V",
        "A3.3V",
        "C_A3.3V",
        "C_D3.3V",
        "D1.9V",
        "D3.3V",
        "P3.3V",
        "M1.8V",
        "a1.9v",
        "c_d3.3v",
        "D1.2V_CORE",
        "A2.5V_PLL",
        "C_A1.8V",
        "P12.0V",
        "M5.0V",
        "+3.3V",
        "-5.0V",
        "+12V",
        "-12.0V",
        "3V3",
        "1V8",
        "1.8V",
        "V1P8",
        "V3P3_CORE",
        "A3V3",
        "D1V8",
        "VCC",
        "GND",
        "AGND",
    )
    for net in positive_rails:
        assert is_power_or_gnd_net(net) is True, f"Expected True for {net}"

    negative_controls = (
        "D3.3V_EN",
        "A1.9V_PG",
        "D1.9V_SW",
        "V3P3_ADC",
        "ADCINA0",
        "GPIO1",
        "ADCLO",
        "TMS",
        "$1N6404",
        "3.3V_EN",
        "AUX_12V_ADC",
        "AUX_5V_ADC",
        "CAM_EN_3V3",
        "FAN_5V_SW",
        "VCC_10V_EN",
        "1V0_PG",
        "1V5_PG",
        "1V8_PG",
        "C_D3.3V_RST",
        "C_A3.3V_SENSE",
        "A3.3V_FAULT",
        "P3.3V_FB",
        "M1.8V_DRV",
        "D3.3V_MON",
        "A3.3V_ADC",
        "PE2",
        "",
    )
    for net in negative_controls:
        assert is_power_or_gnd_net(net) is False, f"Expected False for {net}"


def test_detour_audit_skip_power_skips_prefixed_decimal_rails(tmp_path: Path) -> None:
    comps: dict = {}
    tracks: list = []
    # Prefixed decimal rails (must be skipped under --skip-power)
    for i, net in enumerate(("A1.9V", "C_A3.3V", "D3.3V", "A3.3V")):
        _detour_net(i, net, -24.0 + i * 2.0, comps, tracks, detour=True)
    # Non-power nets & excluded control net (must stay flagged even under --skip-power)
    for j, net in enumerate(("TMS", "$1N6404", "A3.3V_EN")):
        _detour_net(10 + j, net, 2.0 + j * 2.0, comps, tracks, detour=True)
    # Ground anchor so auto-skip GND path works cleanly
    comps["G1"] = {"pkg": "TP", "pads": [_pad("1", "GND", 0.0, -28.0)]}

    bp = tmp_path / "mixed_rails.json"
    out_all = tmp_path / "detour_all.json"
    out_sp = tmp_path / "detour_skip_power.json"
    bp.write_text(json.dumps(_board(comps, tracks)), encoding="utf-8")

    # Without --skip-power, all 7 detoured nets are flagged.
    rc_all = cli_main(["detour-audit", str(bp), "-o", str(out_all)])
    rep_all = json.loads(out_all.read_text(encoding="utf-8"))
    assert rc_all == 2
    assert {r["net"] for r in rep_all["flagged"]} == {
        "A1.9V",
        "C_A3.3V",
        "D3.3V",
        "A3.3V",
        "TMS",
        "$1N6404",
        "A3.3V_EN",
    }

    # With --skip-power, prefixed decimal rails are skipped while non-power detours stay flagged.
    rc_sp = cli_main(["detour-audit", str(bp), "--skip-power", "-o", str(out_sp)])
    rep_sp = json.loads(out_sp.read_text(encoding="utf-8"))
    assert rc_sp == 2
    assert {r["net"] for r in rep_sp["flagged"]} == {"TMS", "$1N6404", "A3.3V_EN"}

    # Board with only detoured prefixed decimal power rails passes --skip-power cleanly.
    comps_pwr: dict = {}
    tracks_pwr: list = []
    for i, net in enumerate(("A1.9V", "C_A3.3V", "D1.9V", "C_D3.3V")):
        _detour_net(i, net, -15.0 + i * 3.0, comps_pwr, tracks_pwr, detour=True)
    bp_pwr = tmp_path / "pwr_only.json"
    out_pwr = tmp_path / "detour_pwr_sp.json"
    bp_pwr.write_text(json.dumps(_board(comps_pwr, tracks_pwr)), encoding="utf-8")
    assert cli_main(["detour-audit", str(bp_pwr), "--skip-power", "-o", str(out_pwr)]) == 0
    rep_pwr = json.loads(out_pwr.read_text(encoding="utf-8"))
    assert rep_pwr["ok"] is True
    assert rep_pwr["flagged_count"] == 0
