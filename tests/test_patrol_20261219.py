"""Regression tests for Gerber G85/is_zero_size/DRL-dedup, EasyEDA LAYER_PHYS stackup,
DEVICE+SCH_PAGE BOM hydration (incl. UTF-16 TSV & ref ranges), and V4.1.128 live sync JS.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from pcbtwin.checks.bom_sync import audit_bom_sync, load_bom_rows
from pcbtwin.checks.gerber_audit import audit_gerber_dir, load_excellon_drills
from pcbtwin.checks.stackup import audit_stackup, load_stackup
from pcbtwin.core import easyeda
from pcbtwin.sync import easyeda_sync


def _rec(rtype: str, rid: str, ticket: int, body: dict) -> str:
    hdr = {"type": rtype, "ticket": ticket, "id": rid}
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(body, separators=(",", ":"))


def test_real_rs274x_gerber_and_excellon_g85_slot_and_via_dedup(tmp_path: Path):
    gdir = tmp_path / "gerber_out"
    gdir.mkdir()

    # Minimal valid metric RS-274X Top Layer with two 4x4 mm copper pads separated by 2 mm
    # plus copper pad surrounding a plated G85 slot at x=12.0, y=2.0..3.5 (dia 0.80 mm)
    gtl_text = "\n".join(
        [
            "%FSLAX35Y35*%",
            "%MOMM*%",
            "%ADD10R,3.00000X3.00000*%",
            "%ADD11C,1.60000*%",
            "%LPD*%",
            "D10*",
            "X300000Y300000D03*",
            "X800000Y300000D03*",
            "D11*",
            "X1200000Y200000D02*",
            "X1200000Y350000D01*",
            "M02*",
        ]
    )
    (gdir / "Gerber_TopLayer.GTL").write_text(gtl_text + "\n", encoding="utf-8")

    # Master PTH file: 2 circular vias (0.25 mm) + 1 plated G85 slot (0.80 mm)
    pth_drl = "\n".join(
        [
            "M48",
            "METRIC,TZ",
            "T01C0.2500",
            "T02C0.8000",
            "%",
            "G90",
            "G05",
            "T01",
            "X003.0000Y003.0000",
            "X008.0000Y003.0000",
            "T02",
            "X012.0000Y002.0000G85X012.0000Y003.5000",
            "M30",
        ]
    )
    # Subset Via DRL repeating the exact same 2 circular vias
    via_drl = "\n".join(
        [
            "M48",
            "METRIC,TZ",
            "T01C0.2500",
            "%",
            "G90",
            "G05",
            "T01",
            "X003.0000Y003.0000",
            "X008.0000Y003.0000",
            "M30",
        ]
    )
    (gdir / "Drill_PTH_Through.DRL").write_text(pth_drl + "\n", encoding="utf-8")
    (gdir / "Drill_PTH_Through_Via.DRL").write_text(via_drl + "\n", encoding="utf-8")

    drills = load_excellon_drills([gdir / "Drill_PTH_Through_Via.DRL", gdir / "Drill_PTH_Through.DRL"])
    assert len(drills) == 3  # 2 deduplicated vias + 1 G85 slot
    assert sum(1 for d in drills if d.get("slot")) == 1

    rep_ok = audit_gerber_dir(gdir, min_drill_gap_mm=0.25, min_annular_ring_mm=0.20)
    assert rep_ok["ok"], rep_ok
    assert rep_ok["drill_count"] == 3
    assert rep_ok["copper_layers_checked"] == ["GTL"]

    # Now add a via 0.10 mm from the G85 slot capsule wall (center at x=12.625 -> wall gap = 0.625 - 0.40 - 0.125 = 0.10 < 0.25)
    near_slot_drl = pth_drl.replace("T02", "X012.6250Y002.7500\nT02")
    (gdir / "Drill_PTH_Through.DRL").write_text(near_slot_drl + "\n", encoding="utf-8")
    rep_bad = audit_gerber_dir(gdir, min_drill_gap_mm=0.25, min_annular_ring_mm=0.20)
    codes = {f["code"] for f in rep_bad["findings"]}
    assert not rep_bad["ok"]
    assert "DRILL_TO_DRILL_SPACING" in codes


def test_easyeda_epro2_layer_phys_stackup_and_device_sch_bom_sync(tmp_path: Path):
    # Footprint with 2 SMD pads
    fp_doc = [
        _rec("DOCHEAD", "DH_FP", 1, {"docType": "FOOTPRINT", "uuid": "fp_0402"}),
        _rec("META", "META", 2, {"title": "C0402"}),
        _rec(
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
                "defaultPad": {"padType": "RECT", "width": 20.0, "height": 24.0},
            },
        ),
        _rec(
            "PAD",
            "p2",
            4,
            {
                "layerId": 1,
                "num": "2",
                "centerX": 20.0,
                "centerY": 0.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 0, "height": 0},
                "defaultPad": {"padType": "RECT", "width": 20.0, "height": 24.0},
            },
        ),
    ]
    # Shared library DEVICE carrying Supplier Part + Manufacturer Part
    dev_doc = [
        _rec("DOCHEAD", "DH_DEV", 10, {"docType": "DEVICE", "uuid": "dev_cap10p"}),
        _rec(
            "META",
            "META",
            11,
            {
                "title": "10pF_50V_C0G",
                "attributes": {
                    "Footprint": "fp_0402",
                    "Supplier Part": "C32949",
                    "Manufacturer Part": "CL05C100JB5NNNC",
                    "Value": "10pF 50V C0G",
                },
            },
        ),
    ]
    # Schematic page marking C1..C2 as fitted ('yes') and C3 as DNP ('no'), sharing dev_cap10p
    sch_doc = [
        _rec("DOCHEAD", "DH_SCH", 20, {"docType": "SCH_PAGE", "uuid": "sch_p1"}),
        _rec("ATTR", "sa1_d", 21, {"parentId": "sc1", "key": "Designator", "value": "C1"}),
        _rec("ATTR", "sa1_b", 22, {"parentId": "sc1", "key": "Add into BOM", "value": "yes"}),
        _rec("ATTR", "sa2_d", 23, {"parentId": "sc2", "key": "Designator", "value": "C2"}),
        _rec("ATTR", "sa2_b", 24, {"parentId": "sc2", "key": "Add into BOM", "value": "yes"}),
        _rec("ATTR", "sa3_d", 25, {"parentId": "sc3", "key": "Designator", "value": "C3"}),
        _rec("ATTR", "sa3_b", 26, {"parentId": "sc3", "key": "Add into BOM", "value": "no"}),
    ]
    # 4-layer PCB (1, 15, 16, 2) with untouched default 2-layer LAYER_PHYS + 1 free mounting hole PAD
    pcb_doc = [
        _rec("DOCHEAD", "DH_PCB", 30, {"docType": "PCB", "uuid": "pcb_1"}),
        _rec("LAYER", '["LAYER",1]', 31, {"layerId": 1, "layerType": "TOP", "layerName": "Top Layer", "use": True}),
        _rec("LAYER", '["LAYER",15]', 32, {"layerId": 15, "layerType": "SIGNAL", "layerName": "L2_GND", "use": True}),
        _rec("LAYER", '["LAYER",16]', 33, {"layerId": 16, "layerType": "SIGNAL", "layerName": "L3_PWR", "use": True}),
        _rec("LAYER", '["LAYER",2]', 34, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
        _rec("LAYER", '["LAYER",5]', 35, {"layerId": 5, "layerType": "TOP_SOLDER_MASK", "layerName": "Top Solder Mask", "use": True}),
        _rec("LAYER", '["LAYER",6]', 36, {"layerId": 6, "layerType": "BOT_SOLDER_MASK", "layerName": "Bottom Solder Mask", "use": True}),
        _rec("LAYER", '["LAYER",361]', 37, {"layerId": 361, "layerType": "SUBSTRATE", "layerName": "Dielectric1", "use": False}),
        _rec("LAYER_PHYS", '["LAYER_PHYS",5]', 38, {"material": "", "thickness": 0.394, "permittivity": 3.3, "zIndex": 3}),
        _rec("LAYER_PHYS", '["LAYER_PHYS",1]', 39, {"material": None, "thickness": 1.379, "permittivity": None, "zIndex": 1000}),
        _rec("LAYER_PHYS", '["LAYER_PHYS",361]', 40, {"material": "FR4", "thickness": 59.449, "permittivity": 4.5, "zIndex": 1001}),
        _rec("LAYER_PHYS", '["LAYER_PHYS",2]', 41, {"material": None, "thickness": 1.378, "permittivity": None, "zIndex": 9000}),
        _rec("LAYER_PHYS", '["LAYER_PHYS",6]', 42, {"material": "", "thickness": 0.394, "permittivity": 3.3, "zIndex": 10000}),
        _rec(
            "POLY",
            "out1",
            43,
            {"layerId": 11, "width": 10, "polyType": "BOARD_OUTLINE", "path": [0, 0, "L", 1000, 0, 1000, 1000, 0, 1000, 0, 0]},
        ),
        _rec("COMPONENT", "pc1", 44, {"layerId": 1, "x": 200.0, "y": 500.0, "angle": 0.0, "locked": False}),
        _rec("ATTR", "pa1_d", 45, {"parentId": "pc1", "key": "Designator", "value": "C1"}),
        _rec("ATTR", "pa1_dev", 46, {"parentId": "pc1", "key": "Device", "value": "dev_cap10p"}),
        _rec("COMPONENT", "pc2", 47, {"layerId": 1, "x": 400.0, "y": 500.0, "angle": 0.0, "locked": False}),
        _rec("ATTR", "pa2_d", 48, {"parentId": "pc2", "key": "Designator", "value": "C2"}),
        _rec("ATTR", "pa2_dev", 49, {"parentId": "pc2", "key": "Device", "value": "dev_cap10p"}),
        _rec("COMPONENT", "pc3", 50, {"layerId": 1, "x": 600.0, "y": 500.0, "angle": 0.0, "locked": False}),
        _rec("ATTR", "pa3_d", 51, {"parentId": "pc3", "key": "Designator", "value": "C3"}),
        _rec("ATTR", "pa3_dev", 52, {"parentId": "pc3", "key": "Device", "value": "dev_cap10p"}),
        _rec(
            "PAD",
            "mh1",
            53,
            {
                "layerId": 12,
                "num": "1",
                "centerX": 100.0,
                "centerY": 100.0,
                "padAngle": 0.0,
                "hole": {"holeType": "ROUND", "width": 86.6, "height": 86.6},
                "defaultPad": {"padType": "ELLIPSE", "width": 86.6, "height": 86.6},
            },
        ),
    ]

    epro2_p = tmp_path / "sample_4l.epro2"
    with zipfile.ZipFile(epro2_p, "w") as zf:
        zf.writestr("sample.epru", "\n".join(fp_doc + dev_doc + sch_doc + pcb_doc) + "\n")

    board = easyeda.build(epro2_p)
    assert board["comps"]["C1"]["part_code"] == "C32949"
    assert board["comps"]["C1"]["mpn"] == "CL05C100JB5NNNC"
    assert board["comps"]["C1"]["dnp"] is False
    assert board["comps"]["C3"]["dnp"] is True
    assert board["comps"]["C3"]["part_code"] == ""
    assert board["comps"]["_FREE_PADS"]["mechanical"] is True

    # UTF-16 LE BOM TSV with shorthand range "C1..C2"
    bom_tsv = tmp_path / "BOM_UTF16.tsv"
    tsv_content = "Quantity\tDesignator\tComment\tFootprint\tManufacturer Part\tSupplier Part\n2\tC1..C2\t10pF 50V C0G\tC0402\tCL05C100JB5NNNC\tC32949\n"
    bom_tsv.write_bytes(tsv_content.encode("utf-16"))
    bom_rep = audit_bom_sync(board, load_bom_rows(bom_tsv))
    assert bom_rep["ok"], bom_rep
    assert bom_rep["fitted_count"] == 2
    assert bom_rep["dnp_count"] == 1
    assert bom_rep["mechanical_count"] == 1
    assert bom_rep["error_count"] == 0

    # Stackup audit directly on .epro2 AND on saved board_twin.json
    st_epro = load_stackup(epro2_p)
    rep_st = audit_stackup(st_epro, nominal_thickness_mm=1.60)
    assert not rep_st["ok"]
    assert rep_st["copper_layer_count"] == 2
    assert any(f["code"] == "STACKUP_MISSING_ACTIVE_COPPER_LAYERS" for f in rep_st["findings"])

    board_json_p = tmp_path / "board_twin.json"
    board_json_p.write_text(json.dumps(board), encoding="utf-8")
    st_from_twin = load_stackup(board_json_p)
    assert st_from_twin["copper_layer_count"] == 2

    # Bare logical-layer-only JSON raises clean ValueError instead of AttributeError
    bare_p = tmp_path / "bare_board.json"
    bare_p.write_text(json.dumps({"layers": ["TOP", "L2", "L3", "BOT"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="logical copper layer names only"):
        load_stackup(bare_p)


@pytest.mark.skipif(shutil.which("node") is None, reason="node executable required for JS harness")
def test_easyeda_v4_1_128_writeback_deletions_and_readback_getters(tmp_path: Path):
    plan = {
        "origin_mil": [500.0, 500.0],
        "del_tracks": [{"layer": "TOP", "net": "N1", "x1": 0.0, "y1": 0.0, "x2": 2.54, "y2": 0.0, "w": 0.254}],
        "del_arcs": [],
        "del_vias": [{"net": "N1", "x": 2.54, "y": 0.0, "d": 0.508, "h": 0.254}],
        "del_regions": [{"layer": "TOP", "net": "N1", "pts": [[0.0, 0.0], [1.27, 0.0], [1.27, 1.27], [0.0, 1.27]]}],
        "add_lines": [
            {"net": "N1", "layerId": 1, "startX": 500.0, "startY": 500.0, "endX": 600.0, "endY": 550.0, "width": 10.0}
        ],
        "add_arcs": [],
        "add_vias": [{"net": "N1", "centerX": 600.0, "centerY": 550.0, "holeDiameter": 10.0, "viaDiameter": 20.0}],
        "add_fills": [],
    }
    wb_js = easyeda_sync.build_invoke_writeback_js(plan)
    rb_js = easyeda_sync.build_readback_js()

    harness = f"""
const deletedIds = {{ lines: [], vias: [], fills: [] }};
const eda = {{
  pcb_Layer: {{ getAllLayers: async () => [{{ id: 1, name: 'Top', layerStatus: 1 }}, {{ id: 2, name: 'Bot', layerStatus: 1 }}] }},
  pcb_PrimitiveLine: {{
    getAll: async () => [{{
      getState_PrimitiveId: () => 'ln_old_1',
      getState_Layer: () => 1,
      getState_Net: () => 'N1',
      getState_StartX: () => 500.0,
      getState_StartY: () => 500.0,
      getState_EndX: () => 600.0,
      getState_EndY: () => 500.0,
      getState_LineWidth: () => 10.0,
    }}],
    delete: async (ids) => {{ deletedIds.lines.push(...ids); return true; }},
    create: async () => ({{ id: 'ln_new_1' }}),
  }},
  pcb_PrimitiveArc: {{ getAll: async () => [], delete: async () => true, create: async () => ({{}}) }},
  pcb_PrimitiveVia: {{
    getAll: async () => [{{
      getState_PrimitiveId: () => 'via_old_1',
      getState_Net: () => 'N1',
      getState_X: () => 600.0,
      getState_Y: () => 500.0,
      getState_Diameter: () => 20.0,
      getState_HoleDiameter: () => 10.0,
    }}],
    delete: async (ids) => {{ deletedIds.vias.push(...ids); return true; }},
    create: async () => ({{ id: 'via_new_1' }}),
  }},
  pcb_PrimitiveFill: {{
    getAll: async () => [{{
      getState_PrimitiveId: () => 'fill_old_1',
      getState_Layer: () => 1,
      getState_Net: () => 'N1',
      getState_ComplexPolygon: () => ({{ getSource: () => [[500.0, 500.0, 'L', 550.0, 500.0, 550.0, 550.0, 500.0, 550.0, 500.0, 500.0]] }}),
    }}],
    delete: async (ids) => {{ deletedIds.fills.push(...ids); return true; }},
    create: async () => ({{}}),
  }},
  pcb_PrimitiveComponent: {{
    getAll: async () => [{{
      getState_PrimitiveId: () => 'comp_1',
      getState_Designator: () => 'J1',
      getState_Footprint: () => ({{ libraryUuid: 'lib1', uuid: 'CONN_2P' }}),
      getState_Name: () => 'Header_2P',
      getState_ManufacturerId: () => 'SM02B-GHS-TB',
      getState_SupplierId: () => 'C189893',
      getState_AddIntoBom: () => true,
      getState_Layer: () => 1,
      getState_X: () => 500.0,
      getState_Y: () => 500.0,
      getState_Rotation: () => 0.0,
      getState_PrimitiveLock: () => false,
    }}],
    getAllPinsByPrimitiveId: async () => [{{
      getState_PadNumber: () => '1',
      getState_Net: () => 'N1',
      getState_Layer: () => 12,
      getState_X: () => 480.0,
      getState_Y: () => 500.0,
      getState_Rotation: () => 0.0,
      getState_Pad: () => ['ELLIPSE', 60.0, 60.0],
      getState_Hole: () => ['ROUND', 30.0],
    }}],
  }},
  pcb_Document: {{ zoomToBoardOutline: async () => true }},
}};

(async () => {{
  const wbRes = await (async () => {{ {wb_js} }})();
  const rbRes = await (async () => {{ {rb_js} }})();
  console.log(JSON.stringify({{ wbRes, deletedIds, rbRes }}));
}})();
"""
    script_p = tmp_path / "run_mock.js"
    script_p.write_text(harness, encoding="utf-8")
    out = subprocess.check_output(["node", str(script_p)], text=True, encoding="utf-8")
    parsed = json.loads(out.strip())

    assert parsed["deletedIds"] == {"lines": ["ln_old_1"], "vias": ["via_old_1"], "fills": ["fill_old_1"]}
    assert parsed["wbRes"]["deleted"] == {"lines": 1, "arcs": 0, "vias": 1, "fills": 1}
    assert parsed["wbRes"]["lines"] == 1
    assert parsed["wbRes"]["vias"] == 1
    assert parsed["wbRes"]["errors"] == []

    live_board = easyeda.build_from_live_snapshot(parsed["rbRes"])
    j1 = live_board["comps"]["J1"]
    assert j1["pkg"] == "CONN_2P"
    assert j1["mpn"] == "SM02B-GHS-TB"
    assert j1["part_code"] == "C189893"
    assert j1["dnp"] is False
    pad1 = j1["pads"][0]
    assert pad1["shape"] == "round"
    assert abs(pad1["w"] - 60.0 * 0.0254) < 1e-3
    assert abs(pad1["h"] - 60.0 * 0.0254) < 1e-3
    assert abs(pad1["hole"] - 30.0 * 0.0254) < 1e-3
    assert pad1["th"] is True
