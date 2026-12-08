"""Generalized PCB digital-twin verification and audit checks.

Exports:
- Craftsmanship defect scanner & single-net montage renderer (``net_audit``)
- High-voltage IPC-2221B / IEC 60664-1 clearance & slot-aware creepage checker (``hv_creepage``)
- True 3D component body collision checker (``body_3d``)
"""
from pcbtwin.checks.body_3d import (
    check_body_collisions,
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
)

__all__ = [
    "scan_craft_defects",
    "render_net_montage",
    "ipc2221_clearance_mm",
    "iec60664_limits_mm",
    "creepage_distance_mm",
    "check_hv_isolation",
    "load_body_polygons",
    "transform_body_to_board",
    "check_body_collisions",
]
