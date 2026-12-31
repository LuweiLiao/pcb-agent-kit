"""Generalized PCB & schematic digital-twin verification and audit checks.

Exports:
- Full-layer all-net copper clearance & short checker (``clearance``)
- Craftsmanship defect scanner & single-net montage renderer (``net_audit``)
- High-voltage IPC-2221B / IEC 60664-1 clearance & slot-aware creepage checker (``hv_creepage``)
- True 3D component body collision checker (``body_3d``)
- 3D assembly world-coordinate B2B / castellated pad-mating verifier (``b2b_mate``)
- Internal board cutout severance & milling keepout checker (``cutout``)
- Raw-geometry pre-fab DFM & redundant signal trace loop checker (``fab_dfm``)
- Pre-SMT three-way BOM / PCB parameter sync & manufacturability auditor (``bom_sync``)
- 11-rule schematic geometry collision auditor & red-pen annotator (``sch_audit``)
- Offline stackup symmetry, thickness & impedance auditor (``stackup``)
- Offline OpenCascade (OCP) PCBA-to-enclosure 3D B-Rep & laser-DXF auditor (``mech_fit``)
- Polarity-merged RS-274X Gerber + Excellon DRL pre-fab auditor (``gerber_audit``)
- Offline schematic/board-to-firmware interface contract extractor & verifier (``sch_contract``)
- Multi-agent PCB/CAD Skill & MCP consistency auditor/unifier & portfolio check (``toolchain_sync``)
- EDA-agnostic zero-trust placement auditor & side-by-side PNG renderer (``placement_audit``)
"""
from pcbtwin.checks.b2b_mate import check_b2b_mate, classify_b2b_gender
from pcbtwin.checks.bom_sync import audit_bom_sync, load_bom_rows
from pcbtwin.checks.clearance import check_clearance
from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.freeze_verify import verify_placement_freeze
from pcbtwin.checks.gerber_audit import (
    audit_gerber_dir,
    audit_gerber_geometry,
    check_board_gerber_sync,
    expand_designator_tokens,
    gerber_file_to_geometry,
    load_excellon_drills,
    resolve_board_paste_targets,
    strip_gerber_paste,
)
from pcbtwin.checks.body_3d import (
    check_body_collisions,
    is_component_dnp,
    load_body_polygons,
    transform_body_to_board,
)
from pcbtwin.checks.hv_creepage import (
    check_hv_isolation,
    creepage_distance_mm,
    iec60664_limits_mm,
    ipc2221_clearance_mm,
)
from pcbtwin.checks.mech_fit import (
    audit_drawing_pdf_dangling,
    audit_fastener_manifest,
    audit_harness_routes,
    audit_laser_dxf,
    audit_parasolid_xt,
    audit_step_fit,
    audit_stl_meshes,
    audit_xlsx_formulas,
    load_step_solids,
    parse_parasolid_schema_token,
)
from pcbtwin.checks.net_audit import (
    render_net_montage,
    scan_craft_defects,
    scan_detour_audit,
)
from pcbtwin.checks.sch_audit import (
    audit_schematic_geometry,
    audit_schematic_page,
    cluster_issues,
    render_redpen_overlay,
)
from pcbtwin.checks.sch_contract import (
    extract_board_contract,
    parse_altium_schdoc,
    parse_ohms,
    verify_contract,
)
from pcbtwin.checks.silk_audit import (
    audit_silkscreen,
    load_board_for_silk_audit,
    silk_text_polygon,
)
from pcbtwin.checks.stackup import (
    audit_stackup,
    calc_diff_microstrip_zdiff,
    calc_diff_stripline_zdiff,
    calc_microstrip_z0,
    calc_stripline_z0,
    load_stackup,
    parse_altium_stackup,
)
from pcbtwin.checks.placement_audit import (
    audit_placement,
    classify_component_zone,
    render_placement_comparison,
)
from pcbtwin.checks.route_render import render_route_layers
from pcbtwin.checks.toolchain_sync import audit_portfolio, audit_toolchain

__all__ = [
    "check_clearance",
    "scan_craft_defects",
    "scan_detour_audit",
    "render_net_montage",
    "ipc2221_clearance_mm",
    "iec60664_limits_mm",
    "creepage_distance_mm",
    "check_hv_isolation",
    "load_body_polygons",
    "transform_body_to_board",
    "check_body_collisions",
    "is_component_dnp",
    "check_b2b_mate",
    "classify_b2b_gender",
    "check_cutouts",
    "auto_detect_diff_pairs",
    "check_diff_pairs",
    "check_fab_dfm",
    "audit_bom_sync",
    "load_bom_rows",
    "audit_schematic_page",
    "audit_schematic_geometry",
    "cluster_issues",
    "render_redpen_overlay",
    "parse_altium_stackup",
    "load_stackup",
    "audit_stackup",
    "calc_microstrip_z0",
    "calc_diff_microstrip_zdiff",
    "calc_stripline_z0",
    "calc_diff_stripline_zdiff",
    "load_step_solids",
    "audit_step_fit",
    "audit_laser_dxf",
    "parse_parasolid_schema_token",
    "audit_parasolid_xt",
    "audit_drawing_pdf_dangling",
    "audit_xlsx_formulas",
    "audit_stl_meshes",
    "audit_harness_routes",
    "audit_fastener_manifest",
    "gerber_file_to_geometry",
    "load_excellon_drills",
    "audit_gerber_geometry",
    "audit_gerber_dir",
    "check_board_gerber_sync",
    "expand_designator_tokens",
    "resolve_board_paste_targets",
    "strip_gerber_paste",
    "parse_ohms",
    "parse_altium_schdoc",
    "extract_board_contract",
    "verify_contract",
    "audit_silkscreen",
    "load_board_for_silk_audit",
    "silk_text_polygon",
    "audit_toolchain",
    "audit_portfolio",
    "classify_component_zone",
    "audit_placement",
    "render_placement_comparison",
    "render_route_layers",
    "verify_placement_freeze",
]
