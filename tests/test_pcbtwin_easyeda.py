"""Unit and round-trip integration tests for pcbtwin EasyEDA Pro parser and sync engine."""
from __future__ import annotations

import json
import math
import zipfile

from pcbtwin.checks import check_hv_isolation, scan_craft_defects
from pcbtwin.cli import main
from pcbtwin.core import easyeda, route_check
from pcbtwin.craft import arcify_route, make_c1_taper_region, make_via_pair_region, padfix_route
from pcbtwin.sync import easyeda_sync


def _line(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def _make_synthetic_eprj3(tmp_path):
    """Build a synthetic 4-layer EasyEDA Pro .eprj3 folder with TOP + BOT rotated parts & a milled slot."""
    proj = tmp_path / "demo.eprj3"
    (proj / "FOOTPRINT").mkdir(parents=True)
    (proj / "PCB").mkdir(parents=True)

    # Footprint: 2-pin SMD at local (-20 mil, 0) and (+20 mil, +10 mil) — asymmetric Y tests BOT Y-mirror!
    fp_lines = [
        _line("DOCHEAD", "DH_FP", 1, {"docType": "FOOTPRINT", "uuid": "fp_asym2"}),
        _line("META", "META", 2, {"title": "ASYM_2P"}),
        _line(
            "PAD",
            "p1",
            3,
            {
                "layerId": 1,
                "num": "1",
                "centerX": -20.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 24.0, "height": 16.0},
            },
        ),
        _line(
            "PAD",
            "p2",
            4,
            {
                "layerId": 1,
                "num": "2",
                "centerX": 20.0,
                "centerY": 10.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 24.0, "height": 16.0},
            },
        ),
    ]
    (proj / "FOOTPRINT" / "fp_asym2.efoo2").write_text("\n".join(fp_lines) + "\n", encoding="utf-8")

    # Board outline: 0..1000 mil x 0..1000 mil (center = 500, 500 mil = 12.7, 12.7 mm)
    # Plus an interior milled cutout slot at x=480..520, y=100..900 mil
    pcb_lines = [
        _line("DOCHEAD", "DH_PCB", 1, {"docType": "PCB", "uuid": "pcb_main"}),
        _line("META", "META", 2, {"title": "DemoBoard"}),
        _line("LAYER", '["LAYER",1]', 3, {"layerId": 1, "layerType": "TOP", "layerName": "Top Layer", "use": True}),
        _line("LAYER", '["LAYER",15]', 4, {"layerId": 15, "layerType": "SIGNAL", "layerName": "Inner1", "use": True}),
        _line("LAYER", '["LAYER",16]', 5, {"layerId": 16, "layerType": "SIGNAL", "layerName": "Inner2", "use": True}),
        _line("LAYER", '["LAYER",2]', 6, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
        _line(
            "POLY",
            "outline1",
            7,
            {
                "layerId": 11,
                "width": 10,
                "polyType": "BOARD_OUTLINE",
                "path": [0, 0, "L", 1000, 0, 1000, 1000, 0, 1000, 0, 0],
            },
        ),
        _line(
            "POLY",
            "slot1",
            8,
            {
                "layerId": 11,
                "width": 10,
                "polyType": "NORMAL",
                "path": [480, 100, "L", 520, 100, 520, 900, 480, 900, 480, 100],
            },
        ),
        # U1 on TOP at (300, 500) mil, angle=0 -> pin1=(280,500), pin2=(320,510)
        _line("COMPONENT", "c_u1", 9, {"layerId": 1, "x": 300.0, "y": 500.0, "angle": 0.0, "locked": False, "attrs": {}}),
        _line("ATTR", "a_u1_des", 10, {"parentId": "c_u1", "key": "Designator", "value": "U1"}),
        _line("ATTR", "a_u1_fp", 11, {"parentId": "c_u1", "key": "Footprint", "value": "fp_asym2"}),
        _line("PAD_NET", '["PAD_NET","c_u1","1","p1"]', 12, {"padNet": "HV_BUS"}),
        _line("PAD_NET", '["PAD_NET","c_u1","2","p2"]', 13, {"padNet": "SIG1"}),
        # U2 on BOT at (700, 500) mil, angle=90 CCW:
        # EasyEDA BOT transform: (+lx, -ly) rotated +90 -> (+ly, +lx)
        # pin1 (-20, 0) -> (700 + 0, 500 - 20) = (700, 480)
        # pin2 (+20, +10) -> (+20, -10) rot +90 -> (+10, +20) -> (710, 520)
        _line("COMPONENT", "c_u2", 14, {"layerId": 2, "x": 700.0, "y": 500.0, "angle": 90.0, "locked": False, "attrs": {}}),
        _line("ATTR", "a_u2_des", 15, {"parentId": "c_u2", "key": "Designator", "value": "U2"}),
        _line("ATTR", "a_u2_fp", 16, {"parentId": "c_u2", "key": "Footprint", "value": "fp_asym2"}),
        _line("PAD_NET", '["PAD_NET","c_u2","1","p1"]', 17, {"padNet": "LV_SIG"}),
        _line("PAD_NET", '["PAD_NET","c_u2","2","p2"]', 18, {"padNet": "SIG1"}),
        # Existing GND track (to verify GND protection during sync)
        _line(
            "LINE",
            "gnd_t1",
            19,
            {
                "partitionId": "",
                "groupId": 0,
                "netName": "GND",
                "layerId": 1,
                "startX": 100.0,
                "startY": 100.0,
                "endX": 200.0,
                "endY": 100.0,
                "width": 10.0,
                "locked": False,
                "zIndex": None,
            },
        ),
    ]
    epcb_path = proj / "PCB" / "main.epcb2"
    epcb_path.write_text("\n".join(pcb_lines) + "\n", encoding="utf-8")
    return proj, epcb_path, fp_lines + pcb_lines


def test_parse_eprj3_top_and_bot_transforms_and_cutouts(tmp_path):
    proj, _, _ = _make_synthetic_eprj3(tmp_path)
    board = easyeda.build(proj)
    assert board["eda"] == "easyeda-pro"
    assert board["layers"] == ["TOP", "L2", "L3", "BOT"]
    assert board["origin_mil"] == [500.0, 500.0]
    assert len(board["cutouts"]) == 1

    # Verify U2 (BOT, angle=90) pad 2 exact world coordinates in mm:
    # (710 - 500, 520 - 500) mil = (210, 20) mil = (5.334, 0.508) mm
    u2_p2 = next(p for p in board["comps"]["U2"]["pads"] if p["pin"] == "2")
    assert abs(u2_p2["ax"] - 210.0 * 0.0254) < 1e-3
    assert abs(u2_p2["ay"] - 20.0 * 0.0254) < 1e-3
    assert u2_p2["layers"] == ["BOT"]

    # Route SIG1 from U1.2 (TOP) via a through-via to U2.2 (BOT) and check connectivity == done!
    u1_p2 = next(p for p in board["comps"]["U1"]["pads"] if p["pin"] == "2")
    design = {
        "tracks": [
            {"id": "t1", "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[u1_p2["ax"], u1_p2["ay"]], [0.0, u1_p2["ay"]]]},
            {"id": "t2", "net": "SIG1", "layer": "BOT", "w": 0.15, "pts": [[0.0, u1_p2["ay"]], [u2_p2["ax"], u2_p2["ay"]]]},
        ],
        "vias": [{"id": "v1", "net": "SIG1", "x": 0.0, "y": u1_p2["ay"], "d": 0.35, "h": 0.20}],
    }
    ck = route_check.check(board, design)
    assert ck["net_map"]["SIG1"] == "done"

    # Verify extracted milled slot works directly with pcbtwin.checks.hv_creepage!
    # Place a TOP-layer LV_SIG trace at x=2.5 mm (straight air gap ~7.68 mm >= 5.5 mm air clearance
    # for 1000 V basic, < 10.0 mm creepage -> passes ONLY because EasyEDA slot elongates creepage > 15 mm!)
    design_hv = {
        "tracks": list(design["tracks"]) + [
            {"id": "t_lv_top", "net": "LV_SIG", "layer": "TOP", "w": 0.2, "pts": [[2.5, 0.0], [3.5, 0.0]]},
        ],
        "vias": list(design["vias"]),
    }
    hv_res = check_hv_isolation(board, design_hv, hv_nets={"HV_BUS": 1000.0}, lv_nets={"LV_SIG"}, grade="basic")
    assert hv_res["ok"], f"Expected milled slot to satisfy 1000V basic creepage: {hv_res}"
    assert hv_res["min_creepage_mm"] is not None
    assert hv_res["min_creepage_mm"] > 15.0


def test_parse_epro2_archive_and_live_snapshot(tmp_path):
    _, _, combined = _make_synthetic_eprj3(tmp_path)
    epro2 = tmp_path / "board.epro2"
    with zipfile.ZipFile(epro2, "w") as zf:
        zf.writestr("Demo.epru", "\n".join(combined) + "\n")
    board = easyeda.build(epro2)
    assert len(board["comps"]) == 2
    assert len(board["cutouts"]) == 1
    assert board["layers"] == ["TOP", "L2", "L3", "BOT"]

    # Also test live snapshot JSON parser
    snap = {
        "layers": [{"id": 1, "name": "Top", "layerStatus": 1}, {"id": 2, "name": "Bot", "layerStatus": 1}],
        "outline": [[0, 0], [1000, 0], [1000, 1000], [0, 1000]],
        "cutouts": [],
        "components": [
            {
                "id": "c1",
                "designator": "R1",
                "layer": 1,
                "x": 500,
                "y": 500,
                "rotation": 0,
                "pads": [{"pin": "1", "net": "N1", "layer": 1, "x": 480, "y": 500, "w": 20, "h": 20, "hole": 0}],
            }
        ],
        "lines": [{"net": "N1", "layer": 1, "x1": 480, "y1": 500, "x2": 600, "y2": 500, "w": 10}],
        "arcs": [{"net": "N1", "layer": 1, "x1": 600, "y1": 500, "x2": 650, "y2": 550, "angle": 90.0, "w": 10}],
        "vias": [{"net": "N1", "x": 650, "y": 550, "d": 20, "h": 10}],
        "fills": [],
    }
    snap_p = tmp_path / "live.json"
    snap_p.write_text(json.dumps(snap), encoding="utf-8")
    b_live = easyeda.build(snap_p)
    assert len(b_live["tracks"]) == 1
    assert len(b_live["arcs"]) == 1
    assert len(b_live["vias"]) == 1


def test_arc_math_roundtrip_and_epcb_patch_verify_and_cli(tmp_path, capsys):
    proj, epcb_path, _ = _make_synthetic_eprj3(tmp_path)
    board = easyeda.build(proj)

    # Full craft pipeline (padfix -> arcify -> solid Region + C1 taper) -> patch_epcb -> roundtrip parse -> diff==(0,0)
    u1_p2 = next(p for p in board["comps"]["U1"]["pads"] if p["pin"] == "2")
    via_reg = make_via_pair_region("SIG1", (0.0, 2.0), (0.0, 2.6), ["TOP"], pad_half_mm=0.18, chamfer_mm=0.06)[0]
    taper_reg = make_c1_taper_region("SIG1", "TOP", (-2.0, 2.0), 0.5, (-1.0, 2.0), 0.2, n_arc=8)

    raw_route = {
        "replace_nets": ["SIG1"],
        "tracks": [
            {"id": "t1", "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[u1_p2["ax"], u1_p2["ay"]], [-2.0, 2.0], [0.0, 2.0]]}
        ],
        "arcs": [],
        "vias": [{"id": "v1", "net": "SIG1", "x": 0.0, "y": 2.0, "d": 0.35, "h": 0.20}],
        "regions": [via_reg, taper_reg],
    }
    pf_route, _ = padfix_route(board, raw_route)
    arc_route, _ = arcify_route(board, pf_route)
    assert len(arc_route.get("arcs", [])) >= 1
    aud = scan_craft_defects(board, arc_route, skip_nets={"GND"})
    assert isinstance(aud["total"], int)

    # Also test GND protection: adding a GND track without authorize_gnd must be skipped!
    arc_route["tracks"].append({"id": "tgnd", "net": "GND", "layer": "TOP", "w": 0.2, "pts": [[1.0, 1.0], [2.0, 1.0]]})

    patched = tmp_path / "patched.epcb2"
    res = easyeda_sync.patch_epcb_file(epcb_path, patched, board, arc_route, validate=False)
    assert res["added"]["ARC"] >= 1
    assert res["added"]["FILL"] == 2
    assert res["added"]["VIA"] == 1

    # Round-trip parse patched .epcb2 and verify diff == (0, 0) on SIG1
    rb_board = easyeda.build(patched, footprints_dir=proj / "FOOTPRINT")
    ver = easyeda_sync.verify_easyeda_readback(arc_route, rb_board, nets={"SIG1"}, tol_mm=0.015)
    assert ver["ok"], f"Roundtrip mismatch: {ver}"
    assert ver["diff"] == (0, 0)

    # Verify GND was untouched (still only the original 1 track, NOT the unauthorized tgnd)
    gnd_tracks = [t for t in rb_board["tracks"] if t[1] == "GND"]
    assert len(gnd_tracks) == 1

    # Verify collinear split-track reconciliation (simulating EasyEDA native intersection split)
    rb_split = json.loads(json.dumps(rb_board))
    expected_single = {"tracks": [{"id": "s1", "net": "SPLIT_NET", "layer": "TOP", "w": 0.2, "pts": [[0.0, 0.0], [4.0, 0.0]]}], "arcs": [], "vias": [], "regions": []}
    rb_split["tracks"].extend([
        ["TOP", "SPLIT_NET", 0.0, 0.0, 2.0, 0.0, 0.2],
        ["TOP", "SPLIT_NET", 2.0, 0.0, 4.0, 0.0, 0.2],
    ])
    ver_split = easyeda_sync.verify_easyeda_readback(expected_single, rb_split, nets={"SPLIT_NET"})
    assert ver_split["reconciled_split_tracks"] == 1
    assert ver_split["diff"][0] == 0

    # CLI smoke test: parse-easyeda & sync-easyeda dump-js / plan / patch-epcb / verify
    bp = tmp_path / "board.json"
    sp = tmp_path / "scen.json"
    sp.write_text(json.dumps({"route": arc_route}), encoding="utf-8")
    assert main(["parse-easyeda", str(proj), str(bp)]) == 0
    assert json.loads(capsys.readouterr().out)["eda"] == "easyeda-pro"

    js_dump = tmp_path / "dump.js"
    assert main(["sync-easyeda", "dump-js", "-o", str(js_dump)]) == 0
    assert "pcb_PrimitiveArc" in js_dump.read_text(encoding="utf-8")
    capsys.readouterr()

    js_wb = tmp_path / "wb.js"
    assert main(["sync-easyeda", "plan", str(bp), str(sp), "--js-out", str(js_wb)]) == 0
    assert "createComplexPolygon" in js_wb.read_text(encoding="utf-8")
    capsys.readouterr()

    cli_patched = tmp_path / "cli_patched.epcb2"
    assert main(["sync-easyeda", "patch-epcb", str(epcb_path), str(bp), str(sp), "-o", str(cli_patched)]) == 0
    capsys.readouterr()

    rb_json = tmp_path / "rb.json"
    assert main(["parse-easyeda", str(cli_patched), str(rb_json), "--footprints-dir", str(proj / "FOOTPRINT")]) == 0
    capsys.readouterr()

    assert main(["sync-easyeda", "verify", str(sp), str(rb_json), "--nets", "SIG1", "--tol", "0.015"]) == 0
    out_v = json.loads(capsys.readouterr().out)
    assert out_v["ok"] and out_v["diff"] == [0, 0]
