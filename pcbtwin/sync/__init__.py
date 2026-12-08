"""Altium Designer bidirectional incremental synchronization primitives."""
from pcbtwin.sync.adsync import (
    AltiumSyncAdapter,
    MCPToolCaller,
    canonical_arc_key,
    canonical_region_key,
    canonical_track_key,
    canonical_via_key,
    detect_user_overrides,
    load_override_manifest,
    plan_writeback,
    save_override_manifest,
    verify_readback,
)

__all__ = [
    "canonical_track_key",
    "canonical_via_key",
    "canonical_arc_key",
    "canonical_region_key",
    "detect_user_overrides",
    "save_override_manifest",
    "load_override_manifest",
    "plan_writeback",
    "verify_readback",
    "AltiumSyncAdapter",
    "MCPToolCaller",
]
