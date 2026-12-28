"""Synthetic unit and CLI tests guarding _TR_P_RE against non-transceiver audio/speaker outputs."""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks.diff_pair import _pair_candidates, auto_detect_diff_pairs, check_diff_pairs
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
        "outline": [[-20.0, -20.0], [20.0, -20.0], [20.0, 20.0], [-20.0, 20.0]],
        "cutouts": [],
        "keepouts": [],
        "comps": comps,
        "tracks": tracks,
        "arcs": [],
        "vias": list(vias or []),
        "regions": [],
    }


def test_tr_p_re_excludes_audio_speaker_stems_and_preserves_transceivers() -> None:
    blocked_pairs = [
        ("SPK_RP", "SPK_RN"),
        ("spk_rp", "spk_rn"),
        ("SPK1_RP", "SPK1_RN"),
        ("SPK-RP", "SPK-RN"),
        ("MAIN_SPK_RP", "MAIN_SPK_RN"),
        ("SPK_OUT_RP", "SPK_OUT_RN"),
        ("SPK_TP", "SPK_TN"),
        ("SPEAKER_RP", "SPEAKER_RN"),
        ("HP_RP", "HP_RN"),
        ("HP_OUT_RP", "HP_OUT_RN"),
        ("HEADPHONE_RP", "HEADPHONE_RN"),
        ("EAR_RP", "EAR_RN"),
        ("BUZ_RP", "BUZ_RN"),
        ("BEEP_RP", "BEEP_RN"),
        ("AMP_RP", "AMP_RN"),
        ("AUDIO_AMP_RP", "AUDIO_AMP_RN"),
        ("LOUDSPK_RP", "LOUDSPK_RN"),
    ]
    preserved_pairs = [
        ("MDI_RP", "MDI_RN"),
        ("MDI_TP", "MDI_TN"),
        ("ETH_RP", "ETH_RN"),
        ("PHY_TP", "PHY_TN"),
        ("SERDES_RP", "SERDES_RN"),
        ("LANE0_TP", "LANE0_TN"),
        ("SAMPLE_TP", "SAMPLE_TN"),
        ("CHIP_RP", "CHIP_RN"),
        ("LINEAR_RP", "LINEAR_RN"),
        ("MIC_P", "MIC_N"),
        ("AUDIO_P", "AUDIO_N"),
    ]

    for net_p, net_n in blocked_pairs:
        assert net_n not in _pair_candidates(net_p), f"Unexpected candidate for {net_p}: {_pair_candidates(net_p)}"
        assert auto_detect_diff_pairs({net_p, net_n}) == [], f"Should not auto-detect {net_p}/{net_n}"

    all_nets = {n for pair in (*blocked_pairs, *preserved_pairs) for n in pair}
    detected = set(auto_detect_diff_pairs(all_nets))
    for pair in blocked_pairs:
        assert pair not in detected, f"Blocked pair leaked: {pair}"
    for pair in preserved_pairs:
        assert pair in detected, f"Valid pair missing: {pair}"


def test_explicit_pair_still_works_for_audio_btl_and_auto_skips(tmp_path: Path) -> None:
    comps = {
        "J10": {
            "pkg": "CONN-2P",
            "pads": [_pad("1", "SPK_RP", -8.0, 0.0), _pad("2", "SPK_RN", -8.0, 1.0)],
        },
        "J11": {
            "pkg": "CONN-2P",
            "pads": [_pad("1", "SPK_RP", 8.0, 0.0), _pad("2", "SPK_RN", 8.0, 1.0)],
        },
    }
    tracks = [
        {"id": "t_rp", "layer": "TOP", "net": "SPK_RP", "w": 0.25, "pts": [[-8.0, 0.0], [8.0, 0.0]]},
        # Intentionally longer detour on SPK_RN so explicit check emits DIFF_SKEW
        {
            "id": "t_rn",
            "layer": "TOP",
            "net": "SPK_RN",
            "w": 0.25,
            "pts": [[-8.0, 1.0], [-4.0, 4.0], [4.0, 4.0], [8.0, 1.0]],
        },
    ]
    bd = _board(comps, tracks)

    # Auto mode must produce zero pairs and zero false positives
    auto_rep = check_diff_pairs(bd, None, auto=True)
    assert auto_rep["pair_count"] == 0
    assert auto_rep["finding_count"] == 0

    # Explicit mode must still honor user-requested pair
    exp_rep = check_diff_pairs(bd, None, pairs=[("SPK_RP", "SPK_RN")])
    assert exp_rep["pair_count"] == 1
    assert exp_rep["finding_count"] > 0
    assert any(f["kind"] == "DIFF_SKEW" for f in exp_rep["findings"])

    # CLI parity check
    bp = tmp_path / "btl.json"
    out_auto = tmp_path / "btl_auto.json"
    out_exp = tmp_path / "btl_exp.json"
    bp.write_text(json.dumps(bd), encoding="utf-8")

    assert cli_main(["diff-check", str(bp), "--auto", "-o", str(out_auto)]) == 0
    auto_cli = json.loads(out_auto.read_text(encoding="utf-8"))
    assert auto_cli["pair_count"] == 0
    assert auto_cli["finding_count"] == 0

    cli_rc = cli_main(["diff-check", str(bp), "--pair", "SPK_RP:SPK_RN", "-o", str(out_exp)])
    exp_cli = json.loads(out_exp.read_text(encoding="utf-8"))
    assert cli_rc != 0
    assert exp_cli["pair_count"] == 1
    assert exp_cli["finding_count"] > 0


def test_check_diff_pairs_auto_mixed_board_preserves_transceivers_and_pn_audio() -> None:
    pair_specs = [
        ("MDI_RP", "MDI_RN", -10.0),
        ("MDI_TP", "MDI_TN", -7.0),
        ("ETH_RP", "ETH_RN", -4.0),
        ("LANE0_TP", "LANE0_TN", -1.0),
        ("MIC_P", "MIC_N", 2.0),
        ("AUDIO_P", "AUDIO_N", 5.0),
        ("SPK_RP", "SPK_RN", 8.0),
        ("SPEAKER_RP", "SPEAKER_RN", 11.0),
        ("HP_RP", "HP_RN", 14.0),
    ]
    comps: dict = {}
    tracks: list = []
    for idx, (np_net, nn_net, y0) in enumerate(pair_specs):
        comps[f"J{idx}A"] = {
            "pkg": "HDR-2",
            "pads": [_pad("1", np_net, -6.0, y0), _pad("2", nn_net, -6.0, y0 + 0.45)],
        }
        comps[f"J{idx}B"] = {
            "pkg": "HDR-2",
            "pads": [_pad("1", np_net, 6.0, y0), _pad("2", nn_net, 6.0, y0 + 0.45)],
        }
        tracks.append({"id": f"tp_{idx}", "layer": "TOP", "net": np_net, "w": 0.15, "pts": [[-6.0, y0], [6.0, y0]]})
        tracks.append(
            {"id": f"tn_{idx}", "layer": "TOP", "net": nn_net, "w": 0.15, "pts": [[-6.0, y0 + 0.45], [6.0, y0 + 0.45]]}
        )

    rep = check_diff_pairs(_board(comps, tracks), None, auto=True)
    got_pairs = {(p["net_p"], p["net_n"]) for p in rep["pairs"]}
    assert got_pairs == {
        ("MDI_RP", "MDI_RN"),
        ("MDI_TP", "MDI_TN"),
        ("ETH_RP", "ETH_RN"),
        ("LANE0_TP", "LANE0_TN"),
        ("MIC_P", "MIC_N"),
        ("AUDIO_P", "AUDIO_N"),
    }
