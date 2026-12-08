"""Generalized Phase 2 PCB craftsmanship and GND island solver toolkit."""

from .arcify import arcify_route
from .finalize import finalize_route
from .gnd_solve import simulate_gnd_pours, solve_gnd_islands
from .padfix import padfix_route
from .region_taper import (
    check_region_clearance,
    make_c1_taper_region,
    make_multi_pad_region,
    make_via_pair_region,
)

__all__ = [
    "padfix_route",
    "arcify_route",
    "finalize_route",
    "make_via_pair_region",
    "make_multi_pad_region",
    "make_c1_taper_region",
    "check_region_clearance",
    "simulate_gnd_pours",
    "solve_gnd_islands",
]
