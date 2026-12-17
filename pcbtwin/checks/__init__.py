"""Generalized PCB & schematic digital-twin verification and audit checks.

Exports:
- Craftsmanship defect scanner & single-net montage renderer (``net_audit``)
- High-voltage IPC-2221B / IEC 60664-1 clearance & slot-aware creepage checker (``hv_creepage``)
- True 3D component body collision checker (``body_3d``)
- 3D assembly world-coordinate B2B / castellated pad-mating verifier (``b2b_mate``)
- Internal board cutout severance & milling keepout checker (``cutout``)
- Raw-geometry pre-fab DFM & redundant signal trace loop checker (``fab_dfm``)
- Pre-SMT three-way BOM / PCB parameter sync & manufacturability auditor (``bom_sync``)
- 11-rule schematic geometry collision auditor & red-pen annotator (``sch_audit``)
"""
from pcbtwin.checks.b2b_mate import check_b2b_mate
from pcbtwin.checks.bom_sync import audit_bom_sync, load_bom_rows
from pcbtwin.checks.cutout import check_cutouts
from pcbtwin.checks.fab_dfm import check_fab_dfm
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

__all__ = [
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
    "check_cutouts",
    "check_fab_dfm",
    "audit_bom_sync",
    "load_bom_rows",
    "audit_schematic_page",
    "audit_schematic_geometry",
    "cluster_issues",
    "render_redpen_overlay",
]
