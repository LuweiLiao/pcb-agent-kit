"""Synthetic regression tests for route/scenario list normalization, outline protrusion,
keepout policy flags, repeatable stackup trace specs, and CLI summary metadata.

Strictly generic geometry — zero board-specific names, coordinates, or local paths.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_detour_audit
from pcbtwin.cli import main as cli_main
from pcbtwin.craft._geom import extract_copper_objects, normalize_route_primitives
from pcbtwin.craft.arcify import arcify_route
from pcbtwin.craft.padfix import padfix_route


def _synth_board(
    *,
    outline: list[list[float]] | None = None,
    comps: dict | None = None,
    keepouts: list[dict] | None = None,
) -> dict:
    return {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": outline
        if outline is not None
        else [[-10.0, -10.0], [10.0, -10.0], [10.0, 10.0], [-10.0, 10.0]],
        "comps": comps or {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
        "keepouts": keepouts or [],
    }


def _synth_stackup_payload() -> dict:
    return {
        "layers": [
            {"name": "TOP", "kind": "copper", "copper_mm": 0.035},
            {"name": "PREPREG_1", "kind": "dielectric", "dielectric_mm": 0.20, "dk": 4.2},
            {"name": "L2", "kind": "copper", "copper_mm": 0.035},
            {"name": "CORE", "kind": "dielectric", "dielectric_mm": 1.06, "dk": 4.5},
            {"name": "L3", "kind": "copper", "copper_mm": 0.035},
            {"name": "PREPREG_2", "kind": "dielectric", "dielectric_mm": 0.20, "dk": 4.2},
            {"name": "BOT", "kind": "copper", "copper_mm": 0.035},
        ]
    }


# ---------------------------------------------------------------------------
# 1. route/scenario list-schema & via drill alias normalization
# ---------------------------------------------------------------------------


def test_normalize_route_primitives_list_and_mixed_schema_with_drill_aliases() -> None:
    raw = {
        "tracks": [
            ["TOP", "SIG_A", -4.0, 0.0, 0.0, 0.0, 0.20],
            {"id": "t_0", "layer": "TOP", "net": "SIG_B", "pts": [[0.0, 2.0], [3.0, 2.0]], "w": 0.18},
        ],
        "arcs": [
            ["TOP", "SIG_A", 0.0, 1.0, 1.0, 270.0, 360.0, 0.20],
        ],
        "vias": [
            [2.0, 0.0, 0.45, 0.22, "SIG_A", "TOP", "BOT"],
            {"id": "v_drill", "x": 4.0, "y": 0.0, "dia": 0.50, "drill": 0.25, "net": "SIG_B"},
            {"id": "v_hole", "x": 6.0, "y": 0.0, "d": 0.40, "hole": 0.20, "net": "SIG_C"},
        ],
        "regions": [
            [
                "TOP",
                "GND",
                [[-8.0, -8.0], [8.0, -8.0], [8.0, 8.0], [-8.0, 8.0]],
                [
                    [[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
                    [[0.0, 0.0], [1.0, 1.0]],  # degenerate ring dropped
                ],
            ]
        ],
    }

    norm = normalize_route_primitives(raw)
    # Original input must not be mutated
    assert isinstance(raw["tracks"][0], list)
    assert isinstance(raw["vias"][0], list)

    track_ids = [t["id"] for t in norm["tracks"]]
    assert len(set(track_ids)) == 2
    assert "t_0" in track_ids  # existing dict id preserved without collision

    assert norm["arcs"][0]["cx"] == pytest.approx(0.0)
    assert norm["arcs"][0]["ea"] == pytest.approx(360.0)

    v_map = {v["id"]: v for v in norm["vias"]}
    assert v_map["v_drill"]["h"] == pytest.approx(0.25)
    assert v_map["v_drill"]["d"] == pytest.approx(0.50)
    assert v_map["v_hole"]["h"] == pytest.approx(0.20)
    list_via = next(v for v in norm["vias"] if v["net"] == "SIG_A")
    assert list_via["h"] == pytest.approx(0.22)
    assert list_via["l1"] == "TOP"
    assert list_via["l2"] == "BOT"

    assert len(norm["regions"][0]["holes"]) == 1
    assert len(norm["regions"][0]["holes"][0]) == 4

    # Direct extract_copper_objects call on un-normalized list-schema route must succeed
    board = _synth_board()
    objs = extract_copper_objects(board, raw)
    assert len([o for o in objs if o[3] == "track"]) == 2
    assert len([o for o in objs if o[3] == "arc"]) == 1
    assert len([o for o in objs if o[3] == "via"]) == 3
    reg_objs = [o for o in objs if o[3] == "region"]
    assert len(reg_objs) == 1
    # 16x16=256 minus 10x10=100 -> 156 mm^2
    assert reg_objs[0][2].area == pytest.approx(156.0, abs=1e-3)
    via_holes = {o[1]: o[5] for o in objs if o[3] == "via"}
    assert via_holes == pytest.approx({"SIG_A": 0.22, "SIG_B": 0.25, "SIG_C": 0.20})


def test_padfix_and_arcify_accept_canonical_list_schema_route(tmp_path: Path) -> None:
    board = _synth_board(
        comps={
            "U_TEST": {
                "pkg": "SOIC-8",
                "x": -3.0,
                "y": 0.0,
                "pads": [
                    {
                        "pin": "1",
                        "net": "NET_A",
                        "ax": -3.0,
                        "ay": 0.0,
                        "w": 1.2,
                        "h": 0.5,
                        "layer": "TOP",
                        "shape": "rect",
                        "th": False,
                        "hole": 0.0,
                    }
                ],
            }
        }
    )
    list_route = {
        "tracks": [
            ["TOP", "NET_A", -3.0, 0.0, -1.0, 2.0, 0.20],
            ["TOP", "NET_B", -4.0, -3.0, 0.0, -3.0, 0.20],
            ["TOP", "NET_B", 0.0, -3.0, 0.0, -6.0, 0.20],
        ],
        "arcs": [
            ["BOT", "NET_C", 2.0, 2.0, 1.0, 0.0, 90.0, 0.20],
        ],
        "vias": [
            [4.0, -4.0, 0.45, 0.22, "NET_C", "TOP", "BOT"],
        ],
        "regions": [
            [
                "TOP",
                "GND",
                [[-9.0, -9.0], [9.0, -9.0], [9.0, 9.0], [-9.0, 9.0]],
                [[[-6.0, -7.0], [6.0, -7.0], [6.0, 5.0], [-6.0, 5.0]]],
            ]
        ],
    }

    r_pf, st_pf = padfix_route(board, list_route)
    assert st_pf["total_tracks"] == 3
    assert all(isinstance(t, dict) for t in r_pf["tracks"])
    assert all(isinstance(v, dict) for v in r_pf["vias"])

    r_arc, st_arc = arcify_route(board, r_pf)
    assert st_arc["remaining_conflicts"] == 0
    assert all(isinstance(a, dict) for a in r_arc["arcs"])

    # Also test dict-style polyline list route directly through CLI
    board_path = tmp_path / "board.json"
    scen_path = tmp_path / "list_scen.json"
    pf_out = tmp_path / "pf_out.json"
    arc_out = tmp_path / "arc_out.json"
    board_path.write_text(json.dumps(board), encoding="utf-8")
    scen_path.write_text(json.dumps(list_route), encoding="utf-8")
    assert cli_main(["padfix", str(board_path), str(scen_path), "-o", str(pf_out)]) == 0
    assert cli_main(["arcify", str(board_path), str(pf_out), "-o", str(arc_out)]) == 0
    loaded = json.loads(arc_out.read_text(encoding="utf-8"))
    assert len(loaded["vias"]) == 1
    assert loaded["vias"][0]["h"] == pytest.approx(0.22)


# ---------------------------------------------------------------------------
# 2. fab-check non-rectangular polygon outline protrusion
# ---------------------------------------------------------------------------


def test_fab_check_detects_non_rect_outline_protrusion_and_emits_flag() -> None:
    # Notched L-shaped polygon removing upper-right quadrant (x>2, y>2)
    l_outline = [
        [-10.0, -10.0],
        [10.0, -10.0],
        [10.0, 2.0],
        [2.0, 2.0],
        [2.0, 10.0],
        [-10.0, 10.0],
    ]
    board = _synth_board(outline=l_outline)

    # Clean case: copper stays strictly inside L-shape
    clean_route = {
        "tracks": [
            {"id": "t_ok", "net": "SIG_OK", "layer": "TOP", "w": 0.20, "pts": [[-5.0, -5.0], [5.0, -5.0]]}
        ],
        "arcs": [
            {"id": "a_ok", "net": "SIG_OK", "layer": "TOP", "cx": -3.0, "cy": 3.0, "r": 1.0, "sa": 0.0, "ea": 90.0, "w": 0.20}
        ],
        "vias": [
            {"id": "v_ok", "net": "SIG_OK", "x": 0.0, "y": 5.0, "d": 0.40, "h": 0.20}
        ],
    }
    res_ok = check_fab_dfm(board, clean_route)
    assert res_ok["outline_checked"] is True
    assert res_ok["ok"] is True
    assert res_ok["counts"].get("OUTLINE_PROTRUSION", 0) == 0

    # Protruding track, arc, and via inside the missing upper-right notch (x>2, y>2)
    bad_route = {
        "tracks": [
            {"id": "t_out", "net": "SIG_1", "layer": "TOP", "w": 0.20, "pts": [[1.0, 5.0], [6.0, 5.0]]}
        ],
        "arcs": [
            {"id": "a_out", "net": "SIG_2", "layer": "BOT", "cx": 4.0, "cy": 4.0, "r": 1.2, "sa": 0.0, "ea": 90.0, "w": 0.20}
        ],
        "vias": [
            {"id": "v_out", "net": "SIG_3", "x": 5.0, "y": 6.0, "d": 0.40, "h": 0.20}
        ],
    }
    res_bad = check_fab_dfm(board, bad_route)
    assert res_bad["outline_checked"] is True
    assert res_bad["ok"] is False
    assert res_bad["counts"].get("OUTLINE_PROTRUSION") == 3
    kinds = {v["kind"] for v in res_bad["violations"] if v["type"] == "OUTLINE_PROTRUSION"}
    assert kinds == {"track", "arc", "via"}

    # Missing outline explicitly reports outline_checked=False
    no_outline_board = _synth_board(outline=[])
    res_no = check_fab_dfm(no_outline_board, clean_route)
    assert res_no["outline_checked"] is False


# ---------------------------------------------------------------------------
# 3. keepout_policy metadata & --strict-keepout CLI option
# ---------------------------------------------------------------------------


def test_fab_check_keepout_policy_default_vs_strict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    board = _synth_board(
        keepouts=[
            {
                "id": "ko_cu",
                "layer": "TOP",
                "kind": "PROHIBIT",
                "prohibit_types": ["COPPER"],
                "poly": [[-2.0, -2.0], [2.0, -2.0], [2.0, 2.0], [-2.0, 2.0]],
            }
        ]
    )
    route_track_in_ko = {
        "tracks": [
            {"id": "t_ko", "net": "SW_NET", "layer": "TOP", "w": 0.20, "pts": [[-4.0, 0.0], [4.0, 0.0]]}
        ],
        "arcs": [
            {"id": "a_ko", "net": "SW_NET", "layer": "TOP", "cx": 0.0, "cy": 0.5, "r": 0.8, "sa": 0.0, "ea": 90.0, "w": 0.20}
        ],
        "vias": [
            {"id": "v_ko", "net": "SW_NET", "x": 0.0, "y": -0.5, "d": 0.40, "h": 0.20}
        ],
    }

    # Default preserves NONBUG-1 pour-only semantics
    res_def = check_fab_dfm(board, route_track_in_ko)
    assert res_def["keepout_policy"] == {
        "strict_keepout": False,
        "copper_prohibit_scope": "regions_only",
    }
    assert res_def["ok"] is True

    # Strict mode checks ALL copper primitives (track, arc, via)
    res_strict = check_fab_dfm(board, route_track_in_ko, strict_keepout=True)
    assert res_strict["keepout_policy"] == {
        "strict_keepout": True,
        "copper_prohibit_scope": "all_primitives",
    }
    assert res_strict["ok"] is False
    assert res_strict["counts"].get("COPPER_IN_KEEPOUT") == 2
    assert res_strict["counts"].get("VIA_IN_KEEPOUT") == 1

    # CLI check with --strict-keepout and --json compatibility flag
    bp = tmp_path / "b.json"
    rp = tmp_path / "r.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    rp.write_text(json.dumps(route_track_in_ko), encoding="utf-8")
    capsys.readouterr()
    rc = cli_main(["fab-check", str(bp), str(rp), "--strict-keepout", "--json"])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["outline_checked"] is True
    assert payload["keepout_policy"] == {
        "strict_keepout": True,
        "copper_prohibit_scope": "all_primitives",
    }
    assert payload["counts"]["COPPER_IN_KEEPOUT"] == 2
    assert payload["counts"]["VIA_IN_KEEPOUT"] == 1


# ---------------------------------------------------------------------------
# 4. stackup-audit --check-trace repeated and multi-value accumulation
# ---------------------------------------------------------------------------


def test_stackup_audit_check_trace_accumulates_repeated_and_multi(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    st_path = tmp_path / "stackup.json"
    st_path.write_text(json.dumps(_synth_stackup_payload()), encoding="utf-8")

    # Repeated flags
    capsys.readouterr()
    cli_main(
        [
            "stackup-audit",
            str(st_path),
            "--check-trace",
            "TOP:0.20:0.15:100",
            "--check-trace",
            "BOT:0.26:0.15:90",
        ]
    )
    rep_repeat = json.loads(capsys.readouterr().out)
    assert len(rep_repeat["impedance_results"]) == 2
    assert [r["layer"] for r in rep_repeat["impedance_results"]] == ["TOP", "BOT"]

    # Multi-value single flag + repeated extra flag
    capsys.readouterr()
    cli_main(
        [
            "stackup-audit",
            str(st_path),
            "--check-trace",
            "TOP:0.20:0.15:100",
            "BOT:0.26:0.15:90",
            "--check-trace",
            "TOP:0.30:50",
        ]
    )
    rep_combo = json.loads(capsys.readouterr().out)
    assert len(rep_combo["impedance_results"]) == 3
    assert [r["layer"] for r in rep_combo["impedance_results"]] == ["TOP", "BOT", "TOP"]


# ---------------------------------------------------------------------------
# 5. clearance-check omitted count, detour-audit gnd_vias_excluded, --json
# ---------------------------------------------------------------------------


def test_cli_ux_omitted_count_gnd_vias_excluded_and_json_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Build 25 deliberately close cross-net pairs so violations[:20] omits 5.
    tracks = []
    for i in range(25):
        y = -8.0 + i * 0.65
        tracks.append(
            {"id": f"ta_{i}", "net": f"SA_{i}", "layer": "TOP", "w": 0.20, "pts": [[-5.0, y], [0.0, y]]}
        )
        tracks.append(
            {"id": f"tb_{i}", "net": f"SB_{i}", "layer": "TOP", "w": 0.20, "pts": [[-5.0, y + 0.24], [0.0, y + 0.24]]}
        )
    board = _synth_board()
    route = {
        "tracks": tracks,
        "vias": [
            {"id": "vg", "net": "GND", "x": 8.0, "y": 8.0, "d": 0.40, "h": 0.20},
            {"id": "vs", "net": "SA_0", "x": 0.0, "y": -8.0, "d": 0.40, "h": 0.20},
        ],
    }
    bp = tmp_path / "board.json"
    rp = tmp_path / "route.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    rp.write_text(json.dumps(route), encoding="utf-8")

    # clearance-check with --json reports violations_total and violations_omitted_count
    capsys.readouterr()
    rc = cli_main(["clearance-check", str(bp), str(rp), "--min-clearance", "0.10", "--json"])
    assert rc == 2
    clr_out = json.loads(capsys.readouterr().out)
    assert clr_out["violations_total"] == clr_out["violation_count"]
    assert clr_out["violations_total"] > 20
    assert len(clr_out["violations"]) == 20
    assert clr_out["violations_omitted_count"] == clr_out["violations_total"] - 20

    # detour-audit with --json explicitly reports gnd_vias_excluded=True and non_gnd_vias
    capsys.readouterr()
    cli_main(["detour-audit", str(bp), str(rp), "--json"])
    det_out = json.loads(capsys.readouterr().out)
    assert det_out["gnd_vias_excluded"] is True
    assert det_out["non_gnd_vias"] == det_out["total_vias"]
    assert det_out["total_vias"] == 1

    # Direct Python API also exposes gnd_vias_excluded
    det_rep = scan_detour_audit(board, route)
    assert det_rep["gnd_vias_excluded"] is True

    # audit accepts --json compatibility flag
    capsys.readouterr()
    assert cli_main(["audit", str(bp), str(rp), "--include-gnd", "--json"]) == 0
    aud_out = json.loads(capsys.readouterr().out)
    assert "total" in aud_out
