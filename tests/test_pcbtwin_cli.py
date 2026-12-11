"""End-to-end CLI smoke tests for `pcbtwin.cli`."""
from __future__ import annotations

import json
import pytest

from pcbtwin.cli import main


def _write_sample(tmp_path):
    board = {
        "units": "mm",
        "origin_mil": [1000.0, 1000.0],
        "layers": ["TOP", "BOT"],
        "layer_info": [
            {"name": "TOP", "ad_no": 1, "ad_name": "Top Layer"},
            {"name": "BOT", "ad_no": 32, "ad_name": "Bottom Layer"},
        ],
        "outline": [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "cutouts": [],
        "comps": {
            "U1": {
                "pkg": "QFN",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {"pin": "1", "net": "SIG1", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": -4.0, "ay": 0.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.4, "lx": -4.0, "ly": 0.0, "lrot": 0.0},
                    {"pin": "2", "net": "SIG1", "layers": ["TOP"], "th": False, "hole": 0.0, "ax": 4.0, "ay": 2.0, "arot": 0.0, "shape": "rect", "w": 0.8, "h": 0.4, "lx": 4.0, "ly": 2.0, "lrot": 0.0},
                ],
            }
        },
        "nets": {"SIG1": [["U1", "1", 0], ["U1", "2", 1]]},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    scen = {
        "name": "work",
        "route": {
            "tracks": [
                {"id": "t1", "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[-4.0, 0.0], [-2.0, 2.0], [4.0, 2.0]]}
            ],
            "vias": [],
            "arcs": [],
            "regions": [],
            "keep": "gnd",
            "next_id": 2,
        },
    }
    bp = tmp_path / "board.json"
    sp = tmp_path / "scen.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    sp.write_text(json.dumps(scen), encoding="utf-8")
    return bp, sp


def test_cli_pipeline_check_padfix_arcify_audit_sync(tmp_path, capsys):
    bp, sp = _write_sample(tmp_path)

    assert main(["check", str(bp), str(sp)]) == 0
    out_ck = json.loads(capsys.readouterr().out)
    assert out_ck["open_signal_rats"] == 0

    pf = tmp_path / "pf.json"
    assert main(["padfix", str(bp), str(sp), "-o", str(pf)]) == 0
    capsys.readouterr()

    arc = tmp_path / "arc.json"
    assert main(["arcify", str(bp), str(pf), "-o", str(arc)]) == 0
    capsys.readouterr()

    montage_dir = tmp_path / "montages"
    assert main(["audit", str(bp), str(arc), "--montage-dir", str(montage_dir)]) == 0
    out_aud = json.loads(capsys.readouterr().out)
    assert out_aud["montage_pages"] >= 1

    # Post-routing global detour-ratio & U-turn audit (clean route exits 0)
    assert main(["detour-audit", str(bp), str(sp)]) == 0
    out_det = json.loads(capsys.readouterr().out)
    assert out_det["ok"] is True
    assert out_det["flagged_count"] == 0

    # Detouring route with tall U-turn exits 2
    bad_scen = {
        "name": "detour",
        "route": {
            "tracks": [
                {
                    "id": "t1",
                    "net": "SIG1",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [[-4.0, 0.0], [-4.0, -8.0], [4.0, -8.0], [4.0, 2.0]],
                }
            ],
            "vias": [],
            "arcs": [],
            "regions": [],
        },
    }
    bad_sp = tmp_path / "bad_detour.json"
    bad_sp.write_text(json.dumps(bad_scen), encoding="utf-8")
    assert main(["detour-audit", str(bp), str(bad_sp)]) == 2
    out_bad_det = json.loads(capsys.readouterr().out)
    assert out_bad_det["ok"] is False
    assert "SIG1" in out_bad_det["flagged_nets"]

    # Region and taper generators
    assert main(["region", "--net", "+3V3", "--layers", "TOP", "BOT", "--pt-a", "0,0", "--pt-b", "0,0.6"]) == 0
    regs = json.loads(capsys.readouterr().out)
    assert len(regs) == 2

    assert main(["taper", "--net", "+3V3", "--layer", "TOP", "--p1", "0,0", "--w1", "0.5", "--p2", "0.8,0", "--w2", "0.2"]) == 0
    tap = json.loads(capsys.readouterr().out)
    assert len(tap["pts"]) >= 6

    # GND solver guard without --authorize-gnd
    with pytest.raises(PermissionError):
        main(["gnd-solve", str(bp), str(arc)])

    # Sync plan
    plan_p = tmp_path / "plan.json"
    assert main(["sync", "plan", str(bp), str(sp), "-o", str(plan_p)]) == 0
    out_plan = json.loads(capsys.readouterr().out)
    assert out_plan["add_tracks"] >= 2

    # 3D B2B world-coordinate pad-mating CLI check (self-mated board passes cleanly)
    assert main(["b2b-check", str(bp), str(bp), "--pair", "U1:U1", "--identical-nets"]) == 0
    out_b2b = json.loads(capsys.readouterr().out)
    assert out_b2b["ok"] is True
    assert out_b2b["total_pins_checked"] == 2
