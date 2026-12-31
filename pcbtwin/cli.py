"""Unified command-line interface for pcbtwin (digital twin, craft, audit, safety, GND, sync)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def _load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _save_json(path: str | Path, payload: Any, *, compact: bool = False) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, p)


def _parse_xy(raw: str) -> tuple[float, float]:
    parts = [s.strip() for s in raw.split(",")]
    if len(parts) != 2:
        raise argparse.ArgumentTypeError(f"Expected 'x,y' coordinate pair, got {raw!r}")
    return (float(parts[0]), float(parts[1]))


def _parse_bbox(raw: str) -> tuple[float, float, float, float]:
    parts = [s.strip() for s in raw.split(",")]
    if len(parts) != 4:
        raise argparse.ArgumentTypeError(f"Expected 'x0,y0,x1,y1' zoom box, got {raw!r}")
    x0, y0, x1, y1 = (float(p) for p in parts)
    if not (x1 > x0 and y1 > y0):
        raise argparse.ArgumentTypeError(f"Expected x1 > x0 and y1 > y0, got {raw!r}")
    return (x0, y0, x1, y1)


def _unwrap_scenario(data: dict) -> tuple[dict, dict | None, bool]:
    """Return (route_dict, placements_or_none, was_wrapped_scenario)."""
    if "route" in data and isinstance(data["route"], dict):
        return data["route"], data.get("placements"), True
    return data, data.get("placements"), False


def _rewrap_scenario(orig: dict, new_route: dict, was_wrapped: bool) -> dict:
    if was_wrapped:
        out = dict(orig)
        out["route"] = new_route
        return out
    return new_route


def _cmd_parse(args: argparse.Namespace) -> int:
    src_p = Path(args.pcbdoc)
    ext = src_p.suffix.lower()
    if src_p.is_dir() or ext in {".epro2", ".eprj3", ".epcb", ".epcb2", ".json"}:
        from pcbtwin.core import easyeda

        out = easyeda.build(src_p)
    else:
        from pcbtwin.core import build_board

        out = build_board.build(args.pcbdoc)
    _save_json(args.output, out, compact=True)
    s = out["stats"]
    print(
        json.dumps(
            {
                "output": str(Path(args.output).resolve()),
                "eda": out.get("eda", "altium"),
                "comps": len(out["comps"]),
                "pads": sum(len(c["pads"]) for c in out["comps"].values()),
                "nets": len(out["nets"]),
                "tracks": len(out["tracks"]),
                "arcs": len(out.get("arcs", [])),
                "vias": len(out["vias"]),
                "regions": len(out["regions"]),
                "cutouts": len(out.get("cutouts", [])),
                "keepouts": len(out.get("keepouts", [])),
                "layers": out["layers"],
                "origin_mil": out["origin_mil"],
                "stray_pads": s.get("stray_pads", 0),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_parse_easyeda(args: argparse.Namespace) -> int:
    from pcbtwin.core import easyeda

    out = easyeda.build(
        args.source,
        footprints_dir=args.footprints_dir or None,
        pcb_index=args.pcb_index,
    )
    _save_json(args.output, out, compact=True)
    s = out["stats"]
    print(
        json.dumps(
            {
                "output": str(Path(args.output).resolve()),
                "eda": "easyeda-pro",
                "comps": len(out["comps"]),
                "pads": sum(len(c["pads"]) for c in out["comps"].values()),
                "nets": len(out["nets"]),
                "tracks": len(out["tracks"]),
                "arcs": len(out.get("arcs", [])),
                "vias": len(out["vias"]),
                "regions": len(out["regions"]),
                "cutouts": len(out.get("cutouts", [])),
                "keepouts": len(out.get("keepouts", [])),
                "layers": out["layers"],
                "origin_mil": out["origin_mil"],
                "pours_decoded": s.get("pours_decoded", 0),
                "thermal_spokes_decoded": s.get("thermal_spokes_decoded", 0),
                "missing_footprints": s.get("missing_footprints", 0),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    srv_py = Path(__file__).resolve().parent / "core" / "server.py"
    cmd = [sys.executable, str(srv_py), args.board_dir]
    if args.port:
        cmd += ["--port", str(args.port)]
    return subprocess.call(cmd)


def _cmd_pt(args: argparse.Namespace) -> int:
    pt_py = Path(__file__).resolve().parent / "core" / "pt.py"
    return subprocess.call([sys.executable, str(pt_py), *args.pt_args])


def _cmd_check(args: argparse.Namespace) -> int:
    from pcbtwin.core import route_check

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    ck = route_check.check(
        board,
        route,
        placements=placements,
        with_clearance=bool(args.with_clearance),
        min_clearance_mm=args.min_clearance,
        exclude_gnd=bool(args.exclude_gnd),
    )
    out = {
        "summary": ck["summary"],
        "drc_checked": ck["drc_checked"],
        "drc_note": ck["drc_note"],
        "open_signal_rats": len(ck["rats"]),
        "open_gnd_rats": len(ck["rats_gnd"]),
        "sec": ck["sec"],
    }
    if args.output:
        _save_json(args.output, ck)
    print(json.dumps(out, ensure_ascii=False))
    if args.with_clearance and ck["summary"]["err"] > 0:
        return 2
    return 0


def _cmd_clearance_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_clearance

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    report = check_clearance(
        board,
        route,
        placements=placements,
        min_clearance_mm=args.min_clearance,
        exclude_gnd=bool(args.exclude_gnd),
        include_same_comp_pads=bool(args.include_same_comp_pads),
    )
    if args.output:
        _save_json(args.output, report)
    viols = report["violations"]
    shown_viols = viols[:20]
    omitted_viols = max(0, len(viols) - len(shown_viols))
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "min_clearance_mm": report["min_clearance_mm"],
                "exclude_gnd": report["exclude_gnd"],
                "short_count": report["short_count"],
                "clearance_violation_count": report["clearance_violation_count"],
                "violation_count": report["violation_count"],
                "violations_total": len(viols),
                "violations_omitted_count": omitted_viols,
                "global_min_clearance_with_gnd_mm": report["global_min_clearance_with_gnd_mm"],
                "global_min_clearance_no_gnd_mm": report["global_min_clearance_no_gnd_mm"],
                "per_layer_min_clearance_mm": report["per_layer_min_clearance_mm"],
                "violations": shown_viols,
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_padfix(args: argparse.Namespace) -> int:
    from pcbtwin.craft import padfix_route

    board = _load_json(args.board)
    scen = _load_json(args.scenario)
    route, placements, wrapped = _unwrap_scenario(scen)
    new_route, stats = padfix_route(
        board,
        route,
        placements=placements,
        min_clearance_mm=args.min_clearance,
        min_aspect=args.min_aspect,
        stub_margin_mm=args.stub_margin,
    )
    _save_json(args.output, _rewrap_scenario(scen, new_route, wrapped))
    print(json.dumps(stats, ensure_ascii=False))
    return 0


def _cmd_arcify(args: argparse.Namespace) -> int:
    from pcbtwin.craft import arcify_route

    board = _load_json(args.board)
    scen = _load_json(args.scenario)
    route, placements, wrapped = _unwrap_scenario(scen)
    skip_nets = {s.strip() for s in str(args.skip_nets or "").split(",") if s.strip()}
    new_route, stats = arcify_route(
        board,
        route,
        placements=placements,
        min_clearance_mm=args.min_clearance,
        max_radius_mm=args.max_radius,
        min_radius_mm=args.min_radius,
        pad_margin_mm=args.pad_margin,
        via_margin_mm=args.via_margin,
        skip_nets=skip_nets or None,
        lock_diff_pairs=bool(args.lock_diff_pairs),
    )
    _save_json(args.output, _rewrap_scenario(scen, new_route, wrapped))
    print(json.dumps(stats, ensure_ascii=False))
    return 0


def _cmd_finalize(args: argparse.Namespace) -> int:
    from pcbtwin.craft import finalize_route

    board = _load_json(args.board)
    scen = _load_json(args.scenario)
    route, _, wrapped = _unwrap_scenario(scen)
    zones = _load_json(args.zones) if args.zones else None
    new_route, stats = finalize_route(
        board,
        route,
        zones=zones,
        default_min_width_mm=args.default_width,
        inner_width_mm=args.inner_width,
        pad_escape_mm=args.pad_escape,
        min_clearance_mm=args.min_clearance,
    )
    _save_json(args.output, _rewrap_scenario(scen, new_route, wrapped))
    print(json.dumps(stats, ensure_ascii=False))
    return 0


def _cmd_region(args: argparse.Namespace) -> int:
    from pcbtwin.craft import make_multi_pad_region, make_via_pair_region

    if args.centers:
        regs = [
            make_multi_pad_region(
                args.net,
                lay,
                args.centers,
                pad_half_mm=args.pad_half,
                chamfer_mm=args.chamfer,
            )
            for lay in args.layers
        ]
    else:
        if args.pt_a is None or args.pt_b is None:
            raise SystemExit("Provide either --pt-a and --pt-b, or --centers x1,y1 ...")
        regs = make_via_pair_region(
            args.net,
            args.pt_a,
            args.pt_b,
            args.layers,
            pad_half_mm=args.pad_half,
            chamfer_mm=args.chamfer,
        )
    if args.output:
        _save_json(args.output, regs)
    print(json.dumps(regs, ensure_ascii=False))
    return 0


def _cmd_taper(args: argparse.Namespace) -> int:
    from pcbtwin.craft import make_c1_taper_region

    reg = make_c1_taper_region(
        args.net,
        args.layer,
        args.p1,
        args.w1,
        args.p2,
        args.w2,
        n_arc=args.n_arc,
    )
    if args.output:
        _save_json(args.output, reg)
    print(json.dumps(reg, ensure_ascii=False))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import render_net_montage, scan_craft_defects
    from pcbtwin.checks._geom import apply_drop_ad
    from pcbtwin.core.route_check import is_gnd_plane_net

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    board, route = apply_drop_ad(board, route)
    if args.skip_nets is None:
        skip: set[str] | None = set() if args.include_gnd else None
    else:
        skip = {s.strip() for s in args.skip_nets if s and s.strip()}
        if args.include_gnd:
            skip = {n for n in skip if not is_gnd_plane_net(n)}
    report = scan_craft_defects(
        board,
        route,
        skip_nets=skip,
        placements=placements,
        bulge_ratio=args.bulge_ratio,
        short_seg_mm=args.short_seg,
        allow_pofv=bool(args.allow_pofv),
        pofv_pads=set(args.pofv_pads) if args.pofv_pads else None,
        strict_45=bool(args.strict_45),
    )
    if args.montage_dir:
        pages = render_net_montage(
            board,
            route,
            args.montage_dir,
            skip_nets=skip,
            cols=args.cols,
            rows=args.rows,
            tile_px=args.tile_px,
            placements=placements,
            findings=report["findings"],
        )
        report["montage_pages"] = pages
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "total": report["total"],
                "defect_total": report.get("defect_total", report["total"]),
                "info_total": report.get("info_total", 0),
                "gnd_included": report.get("gnd_included", False),
                "skip_nets": report.get("skip_nets", sorted(skip or ())),
                "summary": report["summary"],
                "duplicate_overlap_mm": report["duplicate_overlap_mm"],
                "unrouted_pad_findings": report["unrouted_pad_findings"],
                "dead_end_via_count": report["dead_end_via_count"],
                "montage_pages": len(report.get("montage_pages", [])),
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_diff_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_diff_pairs
    from pcbtwin.checks._geom import apply_drop_ad

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    board, route = apply_drop_ad(board, route)
    manual_pairs: list[tuple[str, str]] = []
    for raw in args.pair:
        if ":" not in raw:
            raise SystemExit(f"Expected NET_P:NET_N in --pair, got {raw!r}")
        np_name, nn_name = raw.split(":", 1)
        manual_pairs.append((np_name.strip(), nn_name.strip()))
    auto = bool(args.auto) or not manual_pairs
    report = check_diff_pairs(
        board,
        route,
        pairs=manual_pairs or None,
        auto=auto,
        placements=placements,
        skew_med_mm=args.skew_med,
        skew_high_mm=args.skew_high,
        max_gap_mm=args.max_gap,
        max_median_gap_mm=args.max_median_gap,
        gap_ratio=args.gap_ratio,
        coupling_window_mm=args.coupling_window,
        return_via_max_mm=args.return_via_max_mm,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "pair_count": report["pair_count"],
                "finding_count": report["finding_count"],
                "high_count": report["high_count"],
                "medium_count": report["medium_count"],
                "summary": report["summary"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_detour_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import scan_detour_audit
    from pcbtwin.checks._geom import apply_drop_ad
    from pcbtwin.core.route_check import is_gnd_plane_net

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    board, route = apply_drop_ad(board, route)
    skip = set(args.skip_nets) if args.skip_nets is not None else None
    report = scan_detour_audit(
        board,
        route,
        skip_nets=skip,
        skip_power=bool(args.skip_power),
        placements=placements,
        min_ratio=args.min_ratio,
        min_extra_mm=args.min_extra,
        min_u_turn_mm=args.min_u_turn,
        max_branch_turn_deg=args.max_branch_turn,
        min_reversals=args.min_reversals,
        max_branch_segs=args.max_branch_segs,
    )
    if args.output:
        _save_json(args.output, report)
    gnd_vias_excluded = bool(
        report.get("gnd_vias_excluded", skip is None or any(is_gnd_plane_net(s) for s in skip))
    )
    out_det: dict[str, Any] = {
        "ok": report["ok"],
        "flagged_count": report["flagged_count"],
        "parallel_power_bus_count": report.get("parallel_power_bus_count", 0),
        "matched_parallel_bus_count": report.get("matched_parallel_bus_count", 0),
        "total_nets": report["total_nets"],
        "total_length_mm": report["total_length_mm"],
        "total_vias": report["total_vias"],
        "gnd_vias_excluded": gnd_vias_excluded,
        "flagged_nets": [r["net"] for r in report["flagged"][:20]],
        "parallel_power_bus_nets": [
            r["net"] for r in report.get("parallel_power_bus_info", [])[:20]
        ],
        "matched_parallel_bus_stems": [
            r["stem"] for r in report.get("matched_parallel_bus_info", [])[:20]
        ],
    }
    if gnd_vias_excluded:
        out_det["non_gnd_vias"] = report["total_vias"]
    print(json.dumps(out_det, ensure_ascii=False))
    return 0 if report["ok"] else 2


def _cmd_b2b_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_b2b_mate

    base_board = _load_json(args.base_board)
    mate_board = _load_json(args.mate_board)
    pairs: list[tuple[str, str]] = []
    for raw in args.pair:
        if ":" not in raw:
            raise SystemExit(f"Expected BASE_REF:MATE_REF in --pair, got {raw!r}")
        b_ref, m_ref = raw.split(":", 1)
        pairs.append((b_ref.strip(), m_ref.strip()))
    report = check_b2b_mate(
        base_board,
        mate_board,
        pairs,
        mount=args.mount,
        angle_deg=args.angle,
        power_nets=set(args.power_nets) if args.power_nets else None,
        require_identical_nets=args.identical_nets,
        pitch_tol_mm=args.pitch_tol,
        centroid_tol_mm=args.centroid_tol,
        check_gender=not args.no_gender_check,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "mount": report["mount"],
                "rotation_deg": report["rotation_deg"],
                "total_pins_checked": report["total_pins_checked"],
                "max_pitch_err_mm": report["max_pitch_err_mm"],
                "violation_count": report["violation_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_cutout_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_cutouts

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, _placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    skip = set(args.skip_nets) if args.skip_nets else None
    report = check_cutouts(
        board,
        route,
        min_cutout_clearance_mm=args.min_cutout,
        min_outline_clearance_mm=args.min_outline,
        check_outline=not args.no_outline,
        only_new=args.only_new,
        skip_nets=skip,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "cutouts_checked": report["cutouts_checked"],
                "npth_holes_checked": report.get("npth_holes_checked", 0),
                "severed_count": report["severed_count"],
                "protrusion_count": report["protrusion_count"],
                "clearance_count": report["clearance_count"],
                "npth_severed_count": report.get("npth_severed_count", 0),
                "npth_clearance_count": report.get("npth_clearance_count", 0),
                "violation_count": report["violation_count"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_hv_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_hv_isolation
    from pcbtwin.checks._geom import apply_drop_ad

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else {}
    route, placements, _ = _unwrap_scenario(scen) if args.scenario else (None, None, False)
    board, route = apply_drop_ad(board, route)
    cfg = _load_json(args.hv_config)
    if isinstance(cfg, dict) and "hv_nets" in cfg:
        hv_nets = cfg["hv_nets"]
        lv_nets = set(cfg["lv_nets"]) if cfg.get("lv_nets") else None
        slots = cfg.get("slots")
        fg_list: list[Any] = []
        if isinstance(cfg.get("floating_groups"), list):
            fg_list.extend(cfg["floating_groups"])
        if isinstance(cfg.get("same_domain_pairs"), list):
            fg_list.extend(cfg["same_domain_pairs"])
        floating_groups = fg_list or None
    else:
        hv_nets = cfg
        lv_nets = None
        slots = None
        floating_groups = None
    res = check_hv_isolation(
        board,
        route,
        hv_nets=hv_nets,
        lv_nets=lv_nets,
        grade=args.grade,
        slots=slots,
        placements=placements,
        pollution_degree=args.pollution_degree,
        material_group=args.material_group,
        floating_groups=floating_groups,
        dedupe_pairs=True if args.dedupe_pairs else None,
        verbose=bool(args.verbose),
    )
    if args.output:
        _save_json(args.output, res)
    print(
        json.dumps(
            {
                "ok": res["ok"],
                "effective_slots": res.get("effective_slots", 0),
                "ignored_thin_slots": res.get("ignored_thin_slots", 0),
                "embedded_outline_slots": len(res.get("embedded_outline_slots", [])),
                "sub_min_width_slots": len(res.get("sub_min_width_slots", [])),
                "min_creepage_mm": res.get("min_creepage_mm"),
                "raw_min_creepage_mm": res.get("raw_min_creepage_mm"),
                "min_clearance_mm": res.get("min_clearance_mm"),
                "min_layout_clearance_mm": res.get("min_layout_clearance_mm"),
                "violations": len(res.get("violations", [])),
                "raw_violation_count": res.get("raw_violation_count", len(res.get("violations", []))),
                "grouped_violation_count": res.get("grouped_violation_count", len(res.get("violations", []))),
                "violations_deduped": res.get("violations_deduped", False),
                "suppressed_floating_pair_count": res.get("suppressed_floating_pair_count", 0),
                "layout_introduced_count": res.get("layout_introduced_count", 0),
                "fixed_same_component_count": res.get("fixed_same_component_count", 0),
                "architecture_warnings": len(res.get("architecture_findings", [])),
            },
            ensure_ascii=False,
        )
    )
    return 0 if res["ok"] else 2


def _cmd_fab_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_fab_dfm

    board = _load_json(args.board)
    scen = _load_json(args.scenario) if args.scenario else None
    res = check_fab_dfm(
        board,
        scen,
        min_hole_gap_mm=args.min_hole_gap,
        min_mask_web_mm=args.min_mask_web,
        default_mask_exp_mm=args.mask_exp,
        min_pad_edge_mm=args.min_pad_edge,
        min_trace_width_mm=args.min_trace_width,
        min_via_drill=args.min_via_drill,
        min_annular_ring=args.min_annular_ring,
        max_drill_aspect_ratio=args.max_drill_aspect_ratio,
        skip_castellated=args.skip_castellated,
        include_power_loops=args.include_power_loops,
        strict_keepout=bool(args.strict_keepout),
        skip_nets=set(args.skip_nets) if args.skip_nets else None,
        power_nets=set(args.power_nets) if args.power_nets else None,
    )
    if args.output:
        _save_json(args.output, res)
    print(
        json.dumps(
            {
                "ok": res["ok"],
                "error_count": res["error_count"],
                "warning_count": res["warning_count"],
                "info_count": res.get("info_count", 0),
                "outline_checked": res["outline_checked"],
                "keepout_policy": res["keepout_policy"],
                "min_trace_width_mm": res["min_trace_width_mm"],
                "min_trace_width_measured_mm": res["min_trace_width_measured_mm"],
                "sub_5mil_count": res["sub_5mil_count"],
                "min_via_drill_mm": res["min_via_drill_mm"],
                "min_via_drill_measured_mm": res["min_via_drill_measured_mm"],
                "min_annular_ring_mm": res["min_annular_ring_mm"],
                "min_annular_ring_measured_mm": res["min_annular_ring_measured_mm"],
                "board_thickness_mm": res["board_thickness_mm"],
                "max_drill_aspect_ratio": res["max_drill_aspect_ratio"],
                "max_drill_aspect_ratio_measured": res["max_drill_aspect_ratio_measured"],
                "checked_keepouts": res["checked_keepouts"],
                "counts": res["counts"],
                "violations": len(res["violations"]),
            },
            ensure_ascii=False,
        )
    )
    return 0 if res["ok"] else 2


def _cmd_bom_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_bom_sync, load_bom_rows

    board = _load_json(args.board)
    bom_rows = load_bom_rows(args.bom) if args.bom else None
    res = audit_bom_sync(
        board,
        bom_rows,
        min_hole_clearance_mm=args.min_hole_clearance,
        check_comment_automatch=not args.no_comment_check,
        check_package_ceiling=not args.no_package_ceiling,
    )
    if args.output:
        _save_json(args.output, res)
    print(
        json.dumps(
            {
                "ok": res["ok"],
                "fitted_count": res["fitted_count"],
                "dnp_count": res["dnp_count"],
                "error_count": res["error_count"],
                "warning_count": res["warning_count"],
                "counts": res["counts"],
                "violations": len(res["violations"]),
            },
            ensure_ascii=False,
        )
    )
    return 0 if res["ok"] else 2


def _cmd_body_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import check_body_collisions, load_body_polygons

    board = _load_json(args.board)
    placements = None
    if args.scenario:
        _, placements, _ = _unwrap_scenario(_load_json(args.scenario))
    body_db = load_body_polygons(args.bodies_dir)
    res = check_body_collisions(
        board,
        body_db,
        placements=placements,
        clearance_mm=args.clearance,
        pad_clearance_mm=args.pad_clearance,
        tolerance_expand_mm=args.tolerance_expand,
        skip_dnp=not args.include_dnp,
        exclude_refs=set(args.exclude) if args.exclude else None,
    )
    if args.output:
        _save_json(args.output, res)
    print(
        json.dumps(
            {
                "ok": res["ok"],
                "checked_comps": res["checked_comps"],
                "min_body_gap_mm": res["min_body_gap_mm"],
                "collisions": len(res["collisions"]),
                "body_pad_violations": len(res["body_pad_violations"]),
                "skipped_dnp": len(res["skipped_dnp_refs"]),
            },
            ensure_ascii=False,
        )
    )
    return 0 if res["ok"] else 2


def _cmd_gnd_solve(args: argparse.Namespace) -> int:
    from pcbtwin.craft import simulate_gnd_pours, solve_gnd_islands

    board = _load_json(args.board)
    scen = _load_json(args.scenario)
    route, placements, wrapped = _unwrap_scenario(scen)
    layers = args.layers if args.layers else None

    if args.sim_only:
        sim = simulate_gnd_pours(
            board,
            route,
            gnd_net=args.gnd_net,
            layers=layers,
            clearance_mm=args.clearance,
            placements=placements,
        )
        summary = {
            "gnd_net": args.gnd_net,
            "connected_components": sim.get("connected_components"),
            "island_count": len(sim.get("islands", [])),
            "unconnected_pads": len(sim.get("unconnected_pads", [])),
        }
        if args.output:
            _save_json(args.output, summary)
        print(json.dumps(summary, ensure_ascii=False))
        return 0

    new_route, report = solve_gnd_islands(
        board,
        route,
        authorize_gnd=args.authorize_gnd,
        gnd_net=args.gnd_net,
        via_d=args.via_d,
        via_h=args.via_h,
        min_clearance_mm=args.clearance,
        grid_step_mm=args.grid_step,
        layers=layers,
        placements=placements,
    )
    if args.output:
        _save_json(args.output, _rewrap_scenario(scen, new_route, wrapped))
    print(json.dumps(report, ensure_ascii=False))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    from pcbtwin.sync import detect_user_overrides, plan_writeback, verify_readback

    if args.sync_cmd == "detect-overrides":
        base = _load_json(args.baseline)
        live = _load_json(args.live)
        skip = set(args.skip_nets) if args.skip_nets else None
        manifest = detect_user_overrides(base, live, skip_nets=skip, tol_mm=args.tol)
        if args.output:
            _save_json(args.output, manifest)
        print(
            json.dumps(
                {
                    "frozen_nets": manifest["frozen_nets"],
                    "user_added": len(manifest.get("user_added", [])),
                    "user_deleted": len(manifest.get("user_deleted", [])),
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.sync_cmd == "plan":
        live = _load_json(args.live)
        scen = _load_json(args.scenario)
        route, _, _ = _unwrap_scenario(scen)
        overrides = _load_json(args.overrides) if args.overrides else None
        plan = plan_writeback(
            live,
            route,
            overrides=overrides,
            protect_gnd=not args.no_protect_gnd,
            authorize_gnd=args.authorize_gnd,
            tol_mm=args.tol,
        )
        if args.output:
            _save_json(args.output, plan)
        print(
            json.dumps(
                {
                    "add_tracks": len(plan["add_tracks"]),
                    "del_tracks": len(plan["del_tracks"]),
                    "add_vias": len(plan["add_vias"]),
                    "del_vias": len(plan["del_vias"]),
                    "add_arcs": len(plan["add_arcs"]),
                    "del_arcs": len(plan["del_arcs"]),
                    "add_regions": len(plan["add_regions"]),
                    "del_regions": len(plan["del_regions"]),
                    "skipped_frozen_nets": plan["skipped_frozen_nets"],
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.sync_cmd == "verify":
        scen = _load_json(args.scenario)
        route, _, _ = _unwrap_scenario(scen)
        rb = _load_json(args.readback)
        nets = set(args.nets) if args.nets else None
        res = verify_readback(route, rb, nets=nets, tol_mm=args.tol)
        if args.output:
            _save_json(args.output, res)
        print(json.dumps({"ok": res["ok"], "diff": list(res["diff"])}, ensure_ascii=False))
        return 0 if res["ok"] else 2

    raise SystemExit(f"Unknown sync command: {args.sync_cmd}")


def _cmd_sync_easyeda(args: argparse.Namespace) -> int:
    from pcbtwin.sync import (
        build_invoke_writeback_js,
        build_readback_js,
        patch_epcb_file,
        plan_easyeda_writeback,
        verify_easyeda_readback,
    )

    if args.ee_sync_cmd == "dump-js":
        js = build_readback_js()
        if args.output:
            Path(args.output).parent.mkdir(parents=True, exist_ok=True)
            Path(args.output).write_text(js, encoding="utf-8")
            print(json.dumps({"output": str(Path(args.output).resolve()), "bytes": len(js)}, ensure_ascii=False))
        else:
            print(js)
        return 0

    if args.ee_sync_cmd == "plan":
        live = _load_json(args.live)
        scen = _load_json(args.scenario)
        route, _, _ = _unwrap_scenario(scen)
        overrides = _load_json(args.overrides) if args.overrides else None
        plan = plan_easyeda_writeback(
            live,
            route,
            overrides=overrides,
            protect_gnd=not args.no_protect_gnd,
            authorize_gnd=args.authorize_gnd,
            tol_mm=args.tol,
        )
        if args.output:
            _save_json(args.output, plan)
        if args.js_out:
            Path(args.js_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.js_out).write_text(build_invoke_writeback_js(plan), encoding="utf-8")
        print(
            json.dumps(
                {
                    "add_lines": len(plan["add_lines"]),
                    "del_tracks": len(plan["del_tracks"]),
                    "add_arcs": len(plan["add_arcs"]),
                    "del_arcs": len(plan["del_arcs"]),
                    "add_vias": len(plan["add_vias"]),
                    "del_vias": len(plan["del_vias"]),
                    "add_fills": len(plan["add_fills"]),
                    "del_regions": len(plan["del_regions"]),
                    "skipped_frozen_nets": plan["skipped_frozen_nets"],
                    "js_out": str(Path(args.js_out).resolve()) if args.js_out else "",
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.ee_sync_cmd == "patch-epcb":
        live = _load_json(args.live)
        scen = _load_json(args.scenario)
        route, _, _ = _unwrap_scenario(scen)
        overrides = _load_json(args.overrides) if args.overrides else None
        res = patch_epcb_file(
            args.src_epcb,
            args.output,
            live,
            route,
            overrides=overrides,
            protect_gnd=not args.no_protect_gnd,
            authorize_gnd=args.authorize_gnd,
            tol_mm=args.tol,
            validate=args.validate,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.ee_sync_cmd == "verify":
        scen = _load_json(args.scenario)
        route, _, _ = _unwrap_scenario(scen)
        rb = _load_json(args.readback)
        nets = set(args.nets) if args.nets else None
        res = verify_easyeda_readback(route, rb, nets=nets, tol_mm=args.tol)
        if args.output:
            _save_json(args.output, res)
        print(
            json.dumps(
                {
                    "ok": res["ok"],
                    "diff": list(res["diff"]),
                    "reconciled_split_tracks": res.get("reconciled_split_tracks", 0),
                },
                ensure_ascii=False,
            )
        )
        return 0 if res["ok"] else 2

    raise SystemExit(f"Unknown sync-easyeda command: {args.ee_sync_cmd}")


def _find_matching_png(png_dir: Path, schematic: str, page_index: int, page_name: str) -> Path | None:
    pngs = sorted(png_dir.glob("*.png"))
    if not pngs:
        return None
    for p in pngs:
        stem = p.stem
        if page_name and page_name in stem and (not schematic or schematic in stem):
            return p
    for p in pngs:
        if page_name and page_name in p.stem:
            return p
    idx_tok = f"_{page_index}-"
    for p in pngs:
        if (not schematic or schematic in p.stem) and idx_tok in p.stem:
            return p
    return None


def _cmd_sch_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_schematic_geometry, render_redpen_overlay

    raw = _load_json(args.geom)
    pages = raw.get("pages", []) if isinstance(raw, dict) else raw
    report = audit_schematic_geometry(pages, min_font_size=args.min_font)

    rendered: list[dict[str, Any]] = []
    if args.png_dir and args.redpen_dir:
        png_dir = Path(args.png_dir)
        out_dir = Path(args.redpen_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for page_obj, page_rep in zip(pages, report["pages"]):
            if not page_rep["issues"]:
                continue
            src_png = _find_matching_png(
                png_dir,
                str(page_rep.get("schematic") or ""),
                int(page_rep.get("pageIndex") or 1),
                str(page_rep.get("pageName") or ""),
            )
            if src_png is None:
                continue
            safe_name = f"{page_rep['schematic']}_P{int(page_rep['pageIndex']):02d}_{page_rep['pageName']}_redpen.png"
            for ch in '<>:"/\\|?*':
                safe_name = safe_name.replace(ch, "_")
            info = render_redpen_overlay(
                page_obj,
                page_rep["issues"],
                src_png,
                out_dir / safe_name,
                cluster_radius=args.cluster_radius,
            )
            rendered.append(info)
        report["redpen_overlays"] = rendered

    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "total": report["total"],
                "pages_checked": report["pages_checked"],
                "summary": report["summary"],
                "redpen_overlays": len(rendered),
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_sch_easyeda(args: argparse.Namespace) -> int:
    from pcbtwin.sync import build_sch_dump_js, build_sch_engine_js, build_sch_polish_js

    if args.ee_sch_cmd == "dump-js":
        js = build_sch_dump_js(schematics=args.schematics or None)
    elif args.ee_sch_cmd == "polish-js":
        overrides = _load_json(args.label_overrides) if args.label_overrides else None
        js = build_sch_polish_js(
            schematics=args.schematics or None,
            min_font_size=args.min_font,
            hide_gnd_text=not args.keep_gnd_text,
            label_overrides=overrides,
            save=not args.no_save,
        )
    elif args.ee_sch_cmd == "engine-js":
        js = build_sch_engine_js()
    else:
        raise SystemExit(f"Unknown sch-easyeda command: {args.ee_sch_cmd}")

    if args.output:
        out_p = Path(args.output)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(js, encoding="utf-8")
        print(json.dumps({"output": str(out_p.resolve()), "bytes": len(js)}, ensure_ascii=False))
    else:
        print(js)
    return 0


def _parse_trace_spec(raw: str) -> dict[str, Any]:
    """Parse 'LAYER:W_MM:TARGET_OHM' (SE) or 'LAYER:W_MM:S_MM:TARGET_OHM' (diff)."""
    parts = [p.strip() for p in raw.split(":")]
    if len(parts) == 3:
        return {"layer": parts[0], "width_mm": float(parts[1]), "target_ohm": float(parts[2])}
    if len(parts) == 4:
        return {
            "layer": parts[0],
            "width_mm": float(parts[1]),
            "spacing_mm": float(parts[2]),
            "target_ohm": float(parts[3]),
        }
    raise SystemExit(
        f"Expected LAYER:W_MM:TARGET_OHM or LAYER:W_MM:S_MM:TARGET_OHM in --check-trace, got {raw!r}"
    )


def _cmd_stackup_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_stackup, load_stackup

    st = load_stackup(args.source)
    raw_specs: list[str] = []
    for entry in (args.check_trace or []):
        if isinstance(entry, (list, tuple)):
            raw_specs.extend(str(s) for s in entry if str(s).strip())
        elif str(entry).strip():
            raw_specs.append(str(entry))
    checks = [_parse_trace_spec(s) for s in raw_specs]
    report = audit_stackup(
        st,
        nominal_thickness_mm=args.nominal_thickness,
        thickness_tol_mm=args.thickness_tol,
        max_asymmetry_mm=args.max_asymmetry,
        impedance_checks=checks or None,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "copper_layer_count": report["copper_layer_count"],
                "total_thickness_mm": report["total_thickness_mm"],
                "nominal_thickness_mm": report["nominal_thickness_mm"],
                "error_count": report["error_count"],
                "warning_count": report["warning_count"],
                "info_count": report.get("info_count", 0),
                "reference_impedance_guidance": report.get("reference_impedance_guidance"),
                "impedance_results": report["impedance_results"],
                "findings": report["findings"][:20],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_silk_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks.silk_audit import audit_silkscreen

    report = audit_silkscreen(
        args.source,
        pcb_index=args.pcb_index,
        max_owner_dist_mm=args.max_owner_dist,
        min_pad_clearance_mm=args.min_pad_clearance,
        min_text_clearance_mm=args.min_text_clearance,
        ambiguity_tol_mm=args.ambiguity_tol,
        max_designator_chars=args.max_designator_chars,
        max_legend_offset_mm=args.max_legend_offset,
        skip_dnp=not args.include_dnp,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "silk_checked": report["silk_checked"],
                "error_count": report["error_count"],
                "warning_count": report["warning_count"],
                "info_count": report.get("info_count", 0),
                "finding_count": report["finding_count"],
                "designators_total": report["designators_total"],
                "designators_visible": report["designators_visible"],
                "designators_hidden": report["designators_hidden"],
                "free_strings_visible": report["free_strings_visible"],
                "by_rule": report["by_rule"],
                "findings": report["findings"][:20],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_mech_fit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import (
        audit_drawing_pdf_dangling,
        audit_fastener_manifest,
        audit_harness_routes,
        audit_laser_dxf,
        audit_parasolid_xt,
        audit_step_fit,
        audit_stl_meshes,
        audit_xlsx_formulas,
    )

    z_offs = [float(z.strip()) for z in args.z_offsets.split(",") if z.strip()]
    report: dict[str, Any] = {}

    def _merge_subreport(key: str, sub_rep: dict[str, Any]) -> None:
        nonlocal report
        if report:
            if "ok" not in report:
                report["ok"] = True
            report[key] = sub_rep
            report["ok"] = bool(report["ok"] and sub_rep["ok"])
        else:
            report = sub_rep

    if args.pcba_step and args.shell:
        report = audit_step_fit(
            args.pcba_step,
            args.shell,
            min_clearance_mm=args.min_clearance,
            tolerance_budget_mm=args.tolerance_budget,
            z_offsets_mm=z_offs,
            skip_substrate=args.skip_substrate,
        )
    if args.laser_dxf:
        exp_sz = None
        if args.dxf_expected_size:
            w, h = [float(v.strip()) for v in args.dxf_expected_size.split(",")]
            exp_sz = (w, h)
        dxf_rep = audit_laser_dxf(
            args.laser_dxf,
            required_layers=tuple(args.dxf_layers),
            expected_size_mm=exp_sz,
        )
        _merge_subreport("laser_dxf", dxf_rep)
    if args.parasolid_xt:
        xt_rep = audit_parasolid_xt(args.parasolid_xt, max_schema_version=args.xt_max_schema)
        _merge_subreport("parasolid_xt", xt_rep)
    if args.drawing_pdf:
        pdf_rep = audit_drawing_pdf_dangling(args.drawing_pdf)
        _merge_subreport("drawing_pdf", pdf_rep)
    if args.fab_xlsx:
        xlsx_rep = audit_xlsx_formulas(args.fab_xlsx)
        _merge_subreport("fab_xlsx", xlsx_rep)
    if args.stl:
        stl_rep = audit_stl_meshes(args.stl)
        _merge_subreport("stl_meshes", stl_rep)
    if args.harness_json:
        harn_rep = audit_harness_routes(
            args.harness_json,
            min_exit_stub_mm=args.min_exit_stub,
            min_bend_ratio=args.min_bend_ratio,
        )
        _merge_subreport("harness_routes", harn_rep)
    if args.fastener_json:
        fast_rep = audit_fastener_manifest(
            args.fastener_json,
            min_engagement_turns=args.min_engagement_turns,
            min_nyloc_protrusion_mm=args.min_nyloc_protrusion,
        )
        _merge_subreport("fastener_manifest", fast_rep)
    if not report:
        raise SystemExit(
            "Provide at least one check target: --pcba-step + --shell, --laser-dxf, --parasolid-xt, "
            "--drawing-pdf, --fab-xlsx, --stl, --harness-json, or --fastener-json."
        )
    if args.output:
        _save_json(args.output, report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") else 2


def _cmd_gerber_audit(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_gerber_dir, strip_gerber_paste

    pf_pts = _load_json(args.paste_free) if args.paste_free else None
    board = _load_json(args.board_json) if args.board_json else None
    strip_refs = list(args.strip_paste_refs or [])
    strip_dnp = bool(args.strip_paste_dnp)
    audit_target = args.gerber_dir
    strip_rep: dict[str, Any] | None = None

    if args.strip_paste_out:
        if board is None and not pf_pts:
            raise SystemExit("--strip-paste-out requires --board-json (with --strip-paste-refs/--strip-paste-dnp) or --paste-free")
        strip_rep = strip_gerber_paste(
            args.gerber_dir,
            args.strip_paste_out,
            board=board,
            refs=strip_refs or None,
            include_dnp=strip_dnp,
            pad_points=pf_pts,
        )
        audit_target = args.strip_paste_out

    roi_tuple: tuple[float, float, float, float] | None = None
    if getattr(args, "roi", ""):
        parts = [tok.strip() for tok in str(args.roi).split(",") if tok.strip()]
        if len(parts) != 4:
            raise SystemExit("--roi requires 4 comma-separated numbers: XMIN,YMIN,XMAX,YMAX")
        try:
            rx0, ry0, rx1, ry1 = (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))
        except ValueError as exc:
            raise SystemExit(f"Invalid --roi coordinates {args.roi!r}: {exc}") from exc
        if rx0 > rx1 or ry0 > ry1:
            raise SystemExit(f"Invalid --roi {args.roi!r}: expected XMIN<=XMAX and YMIN<=YMAX")
        roi_tuple = (rx0, ry0, rx1, ry1)

    report = audit_gerber_dir(
        audit_target,
        copper_oz=args.copper_oz,
        min_copper_gap_mm=args.min_gap,
        min_copper_neck_mm=args.min_neck,
        min_drill_gap_mm=args.min_drill_gap,
        min_annular_ring_mm=args.min_ring,
        min_castellated_ring_mm=args.min_castellated_ring,
        min_mask_bridge_mm=args.min_mask_bridge,
        min_plugged_via_silk_gap_mm=args.min_silk_via_gap,
        paste_free_points=pf_pts,
        board=board,
        paste_free_refs=strip_refs or None,
        paste_free_dnp=strip_dnp,
        max_findings_per_kind=args.max_per_kind,
        roi=roi_tuple,
    )
    if strip_rep is not None:
        report["paste_strip"] = strip_rep
    if args.output:
        _save_json(args.output, report)
    out_summary: dict[str, Any] = {
        "ok": report["ok"],
        "copper_layers_checked": report["copper_layers_checked"],
        "silk_layers_checked": report.get("silk_layers_checked", []),
        "drill_count": report["drill_count"],
        "via_in_paste_count": report.get("via_in_paste_count", 0),
        "error_count": report["error_count"],
        "warning_count": report["warning_count"],
        "info_count": report.get("info_count", 0),
        "truncated": report.get("truncated", False),
        "total_untruncated_findings": report.get("total_untruncated_findings", len(report["findings"])),
        "untruncated_counts": report.get("untruncated_counts", {}),
        "roi": report.get("roi"),
        "findings_sample": report["findings"][:20],
    }
    if strip_rep is not None:
        out_summary["paste_strip"] = {
            "output_path": strip_rep["output_path"],
            "targets_count": strip_rep["targets_count"],
            "stripped_regions": strip_rep["stripped_regions"],
            "stripped_flashes": strip_rep["stripped_flashes"],
            "max_residual_target_area_mm2": strip_rep["max_residual_target_area_mm2"],
            "max_outside_sym_diff_mm2": strip_rep["max_outside_sym_diff_mm2"],
        }
    print(json.dumps(out_summary, ensure_ascii=False))
    return 0 if report["ok"] else 2


def _cmd_sch_contract(args: argparse.Namespace) -> int:
    from pcbtwin.checks import extract_board_contract, parse_altium_schdoc, verify_contract

    src = Path(args.source)
    if src.suffix.lower() == ".schdoc":
        contract = parse_altium_schdoc(src)
    else:
        board = _load_json(src)
        contract = extract_board_contract(board, source_path=src, mcu_refs=args.mcu_refs or None)

    if args.expected:
        exp = _load_json(args.expected)
        ver = verify_contract(contract, exp, divider_tol_pct=args.divider_tol_pct)
        out = {"contract": contract, "verification": ver}
        if args.output:
            _save_json(args.output, out)
        print(json.dumps({"ok": ver["ok"], "error_count": ver["error_count"], "findings": ver["findings"]}, ensure_ascii=False))
        return 0 if ver["ok"] else 2

    if args.output:
        _save_json(args.output, contract)
    print(
        json.dumps(
            {
                "source": contract.get("source", ""),
                "sha256": contract.get("sha256", ""),
                "component_count": contract.get("component_count", len(contract.get("components", {}))),
                "mcu_count": len(contract.get("mcu_pins", {})),
                "dividers": contract.get("dividers", {}),
                "leds": contract.get("leds", {}),
                "buses": {k: len(v) for k, v in (contract.get("buses") or {}).items()},
            },
            ensure_ascii=False,
        )
    )
    return 0


def _cmd_toolchain_sync(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_toolchain

    manifest = _load_json(args.manifest)
    report = audit_toolchain(
        manifest,
        home_dir=args.home_dir or None,
        apply=args.apply,
        upgrade_pypi=args.upgrade_pypi,
    )
    if args.output:
        _save_json(args.output, report)
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "apply": report["apply"],
                "drift_count": report["drift_count"],
                "skill_findings": len(report["skill_findings"]),
                "mcp_findings": len(report["mcp_findings"]),
                "obsolete_findings": len(report["obsolete_findings"]),
                "deferred_locked": len(report["deferred_locked"]),
                "pypi_checks": report["pypi_checks"],
                "errors": report["errors"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 2


def _cmd_portfolio_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_portfolio

    report = audit_portfolio(args.roots, max_depth=args.max_depth)
    if args.output:
        _save_json(args.output, report)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 2


def _load_placements_override(path: str | Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    data = _load_json(path)
    if isinstance(data, dict) and isinstance(data.get("placements"), dict) and "route" in data:
        return data["placements"]
    if isinstance(data, dict):
        return data
    raise SystemExit(f"Expected JSON object in --placements, got {type(data).__name__}")


def _cmd_place_check(args: argparse.Namespace) -> int:
    from pcbtwin.checks import audit_placement
    from pcbtwin.checks.body_3d import load_body_polygons

    board = _load_json(args.board)
    placements = _load_placements_override(args.placements)
    ref_board = _load_json(args.ref) if args.ref else None
    body_db = load_body_polygons(args.bodies) if args.bodies else None
    report = audit_placement(
        board,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        min_courtyard_gap_mm=args.min_gap,
        edge_clearance_mm=args.edge_clearance,
        hole_head_diameter_mm=args.hole_head,
        decap_max_mm=args.decap_max,
        xtal_max_mm=args.xtal_max,
        rf_noise_min_mm=args.rf_noise_min,
        density_target_pct=args.density_target,
    )
    if args.output:
        _save_json(args.output, report)
    mech = report["mechanical"]
    rout = report["routability"]
    eng = report["engineering"]
    summary: dict[str, Any] = {
        "hard_gate_passed": report["hard_gate_passed"],
        "score_100": report["score_100"],
        "component_count": report["component_count"],
        "hard_collision_total": mech["hard_collision_total"],
        "body_overlaps": len(mech["body_overlaps"]),
        "body_3d_overlaps": len(mech["body_3d_overlaps"]),
        "out_of_board": len(mech["out_of_board"]),
        "mounting_hole_intrusions": len(mech["mounting_hole_intrusions"]),
        "keepout_intrusions": len(mech["keepout_intrusions"]),
        "total_hpwl_mm": rout["total_hpwl_mm"],
        "weighted_hpwl_mm": rout["weighted_hpwl_mm"],
        "ratsnest_crossings": rout["ratsnest_crossings"],
        "max_side_density_pct": rout["max_side_density_pct"],
        "tight_gap_count": rout["tight_gap_count"],
        "decap_within_limit": eng["decap_within_limit"],
        "decap_total": eng["decap_total"],
        "pre_freeze_fab_passed": (eng.get("pre_freeze_fab") or {}).get("passed", True),
        "pre_freeze_fab_high_count": (eng.get("pre_freeze_fab") or {}).get("high_count", 0),
        "escape_congested_count": (eng.get("escape_congestion") or {}).get("congested_count", 0),
        "connector_orientation_unknown_count": (eng.get("rf_connectors") or {}).get("unknown_orientation_count", 0),
        "side_entry_misoriented_count": (eng.get("edge_connectors_orientation") or {}).get("misoriented_count", 0),
        "fine_pitch_choke_count": (eng.get("fine_pitch_bot_choke") or {}).get("choke_count", 0),
        "th_backside_overlap_count": (eng.get("th_backside_clearance") or {}).get("overlap_count", 0),
        "isolation_moat_high_count": (eng.get("galvanic_isolation_moat") or {}).get("high_count", 0),
        "isolation_moat_medium_count": (eng.get("galvanic_isolation_moat") or {}).get("medium_count", 0),
    }
    if report["vs_reference"] is not None:
        summary["vs_reference"] = {
            k: v for k, v in report["vs_reference"].items() if k != "ref_summary"
        }
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if report["hard_gate_passed"] else 2


def _cmd_place_render(args: argparse.Namespace) -> int:
    from pcbtwin.checks import render_placement_comparison
    from pcbtwin.checks.body_3d import load_body_polygons

    board = _load_json(args.board)
    placements = _load_placements_override(args.placements)
    ref_board = _load_json(args.ref) if args.ref else None
    body_db = load_body_polygons(args.bodies) if args.bodies else None
    res = render_placement_comparison(
        board,
        args.output,
        placements=placements,
        ref_board=ref_board,
        body_db=body_db,
        heatmap_path=args.heatmap or None,
        px_per_mm=args.px_per_mm,
        show_ratsnest=not args.no_ratsnest,
    )
    out = {
        "output_path": res["output_path"],
        "width": res["width"],
        "height": res["height"],
        "side_by_side": res["side_by_side"],
        "hard_gate_passed": res["hard_gate_passed"],
        "score_100": res["score_100"],
    }
    if "heatmap" in res:
        out["heatmap"] = res["heatmap"]
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _cmd_route_render(args: argparse.Namespace) -> int:
    from pcbtwin.checks import render_route_layers

    if not args.out_dir and not args.out:
        raise SystemExit("route-render requires either --out-dir <dir> or --out <file.png>")

    board = _load_json(args.board)
    route = None
    placements = None
    if args.scenario:
        route, placements, _ = _unwrap_scenario(_load_json(args.scenario))

    compare_board = _load_json(args.compare) if args.compare else None
    compare_route = None
    compare_placements = None
    if args.compare_scenario:
        compare_route, compare_placements, _ = _unwrap_scenario(_load_json(args.compare_scenario))

    if args.titles:
        parts = [t.strip() for t in str(args.titles).split(",")]
        left_t = parts[0] if parts and parts[0] else Path(args.board).stem
        right_t = (
            parts[1]
            if len(parts) >= 2 and parts[1]
            else (Path(args.compare).stem if args.compare else "")
        )
        titles: tuple[str, str] = (left_t, right_t)
    elif compare_board is not None:
        titles = (Path(args.board).stem, Path(args.compare).stem)
    else:
        titles = (Path(args.board).stem, "")

    report = render_route_layers(
        board,
        out_dir=args.out_dir or None,
        out_file=args.out or None,
        layers=args.layers or None,
        layer=args.layer or None,
        route=route,
        placements=placements,
        compare_board=compare_board,
        compare_route=compare_route,
        compare_placements=compare_placements,
        titles=titles,
        dpi=args.dpi,
        zoom=args.zoom,
    )
    print(json.dumps(report, ensure_ascii=False))
    return 0


def _cmd_verify_freeze(args: argparse.Namespace) -> int:
    from pcbtwin.checks import verify_placement_freeze

    placed = _load_json(args.placed)
    routed = _load_json(args.routed)
    locked_refs: list[str] = []
    for raw in args.locked_refs or []:
        for tok in str(raw).split(","):
            tok_s = tok.strip()
            if tok_s:
                locked_refs.append(tok_s)
    report = verify_placement_freeze(
        placed,
        routed,
        locked_refs=locked_refs or None,
        tol=args.tol,
    )
    if args.output:
        _save_json(args.output, report)
    summary = {k: v for k, v in report.items() if k != "violations"}
    summary["violations"] = report["violations"][:20]
    summary["violations_omitted_count"] = max(0, len(report["violations"]) - 20)
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if report["ok"] else 2


def _cmd_init_orca_bot(args: argparse.Namespace) -> int:
    from pcbtwin.bot_setup import (
        default_kit_dir,
        export_orca_bot_package,
        find_orca_bot_home,
        hydrate_orca_bot_home,
        parse_hhmm,
        register_daily_patrol_automation,
    )
    from pcbtwin.checks import audit_toolchain

    kit = Path(args.kit_dir).resolve() if args.kit_dir else default_kit_dir()
    hh, mm = parse_hhmm(args.patrol_time)

    if args.export_package:
        exp = export_orca_bot_package(
            args.export_package,
            bot_name=args.name,
            agent_hint=args.agent,
            kit_dir=kit,
            patrol_hour=hh,
            patrol_minute=mm,
            timezone=args.timezone,
            lang=args.lang,
        )
        print(json.dumps(exp, ensure_ascii=False))
        return 0

    home = Path(args.home_dir).resolve() if args.home_dir else Path.home()
    bot_home = Path(args.bot_dir).resolve() if args.bot_dir else find_orca_bot_home(args.name, home_dir=home)
    if bot_home is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "orca_bot_not_found",
                    "bot_name": args.name,
                    "next_step": (
                        f"Create the bot named {args.name!r} in Orca first (Bots -> + New Bot, or run "
                        f"`orca bot create --offer --name '{args.name}' --agent {args.agent}` from an Orca bot chat), "
                        "then re-run `pcbtwin init-orca-bot` (or pass `--bot-dir <path>` / `--export-package <file.zip>`)."
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 2

    res = hydrate_orca_bot_home(
        bot_home,
        bot_name=args.name,
        kit_dir=kit,
        hw_roots=args.hw_roots or [],
        manifest_path=args.manifest or None,
        lang=args.lang,
        force=args.force,
        home_dir=home,
    )

    if args.sync_toolchain:
        mf = _load_json(res["manifest_path"])
        res["toolchain_sync"] = audit_toolchain(mf, home_dir=home, apply=True, upgrade_pypi=args.upgrade_pypi)

    if args.enable_patrol:
        res["automation"] = register_daily_patrol_automation(
            bot_name=args.name,
            bot_home=bot_home,
            kit_dir=kit,
            manifest_path=res["manifest_path"],
            hw_roots=args.hw_roots or [],
            patrol_time=args.patrol_time,
            timezone=args.timezone,
            enabled=not args.patrol_disabled,
            allow_git_push=args.allow_git_push,
        )

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 2


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="pcbtwin",
        description="Offline PCB digital twin, interactive review, craft derivation, audit, and Altium sync CLI.",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    # parse (auto-detects Altium .PcbDoc or EasyEDA Pro .eprj3/.epro2/.epcb/.epcb2/.json)
    p_parse = sub.add_parser("parse", help="Offline parse Altium .PcbDoc or EasyEDA Pro .eprj3/.epro2/.epcb2 into board.json")
    p_parse.add_argument("pcbdoc", help="Input .PcbDoc, .eprj3 folder, .epro2, .epcb2, or live snapshot .json")
    p_parse.add_argument("output", help="Output board.json path")
    p_parse.set_defaults(func=_cmd_parse)

    # parse-easyeda
    p_pee = sub.add_parser("parse-easyeda", help="Offline parse EasyEDA Pro (.eprj3/.epro2/.epcb/.epcb2/snapshot .json) into board.json")
    p_pee.add_argument("source", help="Input .eprj3 folder, .epro2 zip, .epcb/.epcb2 file, or live snapshot .json")
    p_pee.add_argument("output", help="Output board.json path")
    p_pee.add_argument("--footprints-dir", default="", help="Optional folder containing .efoo2/.efoo footprints")
    p_pee.add_argument("--pcb-index", type=int, default=0, help="PCB document index when project has multiple boards")
    p_pee.set_defaults(func=_cmd_parse_easyeda)

    # serve
    p_serve = sub.add_parser("serve", help="Start interactive dark-theme Web digital twin workbench")
    p_serve.add_argument("board_dir", help="Board directory containing board.json")
    p_serve.add_argument("--port", type=int, default=8796, help="HTTP port (default: 8796)")
    p_serve.set_defaults(func=_cmd_serve)

    # pt
    p_pt = sub.add_parser("pt", help="Pass arguments through to interactive pt CLI")
    p_pt.add_argument("pt_args", nargs=argparse.REMAINDER)
    p_pt.set_defaults(func=_cmd_pt)

    # check
    p_chk = sub.add_parser("check", help="Check net connectivity and ratsnest (optionally with full-layer clearance DRC)")
    p_chk.add_argument("board", help="board.json path")
    p_chk.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_chk.add_argument("--with-clearance", action="store_true", help="Also run full-layer all-net clearance-check and populate err/items")
    p_chk.add_argument("--min-clearance", type=float, default=0.10, help="Minimum foreign-net copper clearance in mm when --with-clearance is set (default: 0.10)")
    p_chk.add_argument("--exclude-gnd", action="store_true", help="Exclude GND pairs from clearance violations when --with-clearance is set")
    p_chk.add_argument("-o", "--output", default="", help="Optional full JSON report output")
    p_chk.set_defaults(func=_cmd_check)

    # clearance-check
    p_clr = sub.add_parser(
        "clearance-check",
        help="Full-layer all-net (including GND & through-via penetration) Euclidean copper short and clearance check",
    )
    p_clr.add_argument("board", help="board.json path")
    p_clr.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_clr.add_argument("--min-clearance", type=float, default=0.10, help="Minimum foreign-net copper clearance in mm (default: 0.10)")
    p_clr.add_argument("--exclude-gnd", action="store_true", help="Exclude pairs involving GND from reported violations")
    p_clr.add_argument("--include-same-comp-pads", action="store_true", help="Also inspect fixed pad-to-pad clearance within the same component")
    p_clr.add_argument("--json", action="store_true", help="Emit JSON to stdout (default; accepted for CLI compatibility)")
    p_clr.add_argument("-o", "--output", default="", help="Optional full JSON report output")
    p_clr.set_defaults(func=_cmd_clearance_check)

    # padfix
    p_pf = sub.add_parser("padfix", help="Ensure perpendicular SMD pad exits")
    p_pf.add_argument("board", help="board.json path")
    p_pf.add_argument("scenario", help="scenario.json / route.json path")
    p_pf.add_argument("-o", "--output", required=True, help="Output JSON path")
    p_pf.add_argument("--min-clearance", type=float, default=0.10)
    p_pf.add_argument("--min-aspect", type=float, default=1.15)
    p_pf.add_argument("--stub-margin", type=float, default=0.05)
    p_pf.set_defaults(func=_cmd_padfix)

    # arcify
    p_arc = sub.add_parser("arcify", help="Convert parallel corners into concentric native circular arcs")
    p_arc.add_argument("board", help="board.json path")
    p_arc.add_argument("scenario", help="scenario.json / route.json path")
    p_arc.add_argument("-o", "--output", required=True, help="Output JSON path")
    p_arc.add_argument("--min-clearance", type=float, default=0.10)
    p_arc.add_argument("--max-radius", type=float, default=3.0)
    p_arc.add_argument("--min-radius", type=float, default=0.15)
    p_arc.add_argument("--pad-margin", type=float, default=0.12)
    p_arc.add_argument("--via-margin", type=float, default=0.12)
    p_arc.add_argument("--skip-nets", default="", help="Comma-separated net names to leave untouched (still checked as obstacles)")
    p_arc.add_argument("--lock-diff-pairs", action="store_true", help="Auto-detect differential pairs and lock them untouched to preserve skew/coupling")
    p_arc.set_defaults(func=_cmd_arcify)

    # finalize
    p_fin = sub.add_parser("finalize", help="Split tracks at fine-pitch/BGA zone borders and widen outside")
    p_fin.add_argument("board", help="board.json path")
    p_fin.add_argument("scenario", help="scenario.json / route.json path")
    p_fin.add_argument("-o", "--output", required=True, help="Output JSON path")
    p_fin.add_argument("--zones", default="", help="Optional JSON file listing fine-pitch zones")
    p_fin.add_argument("--default-width", type=float, default=0.1016)
    p_fin.add_argument("--inner-width", type=float, default=0.090)
    p_fin.add_argument("--pad-escape", type=float, default=0.35)
    p_fin.add_argument("--min-clearance", type=float, default=0.10)
    p_fin.set_defaults(func=_cmd_finalize)

    # region
    p_reg = sub.add_parser("region", help="Generate chamfered solid copper Region for via pairs or multi-pad drops")
    p_reg.add_argument("--net", required=True)
    p_reg.add_argument("--layers", nargs="+", required=True)
    p_reg.add_argument("--pt-a", type=_parse_xy, default=None)
    p_reg.add_argument("--pt-b", type=_parse_xy, default=None)
    p_reg.add_argument("--centers", nargs="+", type=_parse_xy, default=None)
    p_reg.add_argument("--pad-half", type=float, default=0.18)
    p_reg.add_argument("--chamfer", type=float, default=0.06)
    p_reg.add_argument("-o", "--output", default="")
    p_reg.set_defaults(func=_cmd_region)

    # taper
    p_tap = sub.add_parser("taper", help="Generate C1-smooth tangent width-transition solid Region")
    p_tap.add_argument("--net", required=True)
    p_tap.add_argument("--layer", required=True)
    p_tap.add_argument("--p1", type=_parse_xy, required=True)
    p_tap.add_argument("--w1", type=float, required=True)
    p_tap.add_argument("--p2", type=_parse_xy, required=True)
    p_tap.add_argument("--w2", type=float, required=True)
    p_tap.add_argument("--n-arc", type=int, default=8)
    p_tap.add_argument("-o", "--output", default="")
    p_tap.set_defaults(func=_cmd_taper)

    # audit
    p_aud = sub.add_parser("audit", help="Scan craftsmanship defects and optionally render per-net highlight montages")
    p_aud.add_argument("board", help="board.json path")
    p_aud.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json path")
    p_aud.add_argument("--montage-dir", default="", help="Optional directory to write per-net PNG contact sheets")
    p_aud.add_argument(
        "--skip-nets",
        nargs="*",
        default=None,
        help="Net names to omit (default: GND when omitted; empty --skip-nets or --skip-nets \"\" audits all nets including GND)",
    )
    p_aud.add_argument(
        "--include-gnd",
        action="store_true",
        help="Explicitly include GND in the audit (overrides default GND skip and strips GND from --skip-nets)",
    )
    p_aud.add_argument("--bulge-ratio", type=float, default=1.6)
    p_aud.add_argument("--short-seg", type=float, default=0.25)
    p_aud.add_argument("--allow-pofv", action="store_true", help="Allow via-in-pad (VIPPO/POFV) on non-EP SMD pads")
    p_aud.add_argument("--pofv-pads", nargs="*", default=[], help="Explicit pad/ref exemptions for POFV (e.g. U3.12 C1.*)")
    p_aud.add_argument(
        "--strict-45",
        action="store_true",
        help="Opt-in strict geometric style check for non-0/45/90-deg oblique segments and oblique rectangular SMD pad exits",
    )
    p_aud.add_argument("--cols", type=int, default=4)
    p_aud.add_argument("--rows", type=int, default=3)
    p_aud.add_argument("--tile-px", type=int, default=360)
    p_aud.add_argument("--json", action="store_true", help="Emit JSON to stdout (default; accepted for CLI compatibility)")
    p_aud.add_argument("-o", "--output", default="")
    p_aud.set_defaults(func=_cmd_audit)

    # diff-check
    p_dif = sub.add_parser(
        "diff-check",
        help="Audit differential pairs for end-to-end/Type-C same-face skew, decoupling, and via symmetry",
    )
    p_dif.add_argument("board", help="board.json path")
    p_dif.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_dif.add_argument(
        "--pair",
        nargs="+",
        action="extend",
        default=[],
        help="Manual differential pair specs NET_P:NET_N (repeatable or space-separated)",
    )
    p_dif.add_argument("--auto", action="store_true", help="Also auto-detect differential pairs alongside --pair")
    p_dif.add_argument("--skew-med", type=float, default=0.15, help="MEDIUM skew threshold in mm (default: 0.15)")
    p_dif.add_argument("--skew-high", type=float, default=0.50, help="HIGH skew threshold in mm (default: 0.50)")
    p_dif.add_argument("--max-gap", type=float, default=0.80, help="Max allowed local edge gap in mm before decoupling flag (default: 0.80)")
    p_dif.add_argument("--max-median-gap", type=float, default=0.80, help="Max allowed sustained median edge gap in mm before decoupling flag (default: 0.80; 0 to disable)")
    p_dif.add_argument("--gap-ratio", type=float, default=2.5, help="Max-to-median edge gap ratio for decoupling flag (default: 2.5)")
    p_dif.add_argument("--coupling-window", type=float, default=2.5, help="Search window in mm for co-layer partner coupling (default: 2.5)")
    p_dif.add_argument("--return-via-max-mm", type=float, default=1.50, help="Max allowed distance in mm from multilayer diff-pair transition via to nearest ground-domain via (default: 1.50; <= 0 disables)")
    p_dif.add_argument("-o", "--output", default="")
    p_dif.set_defaults(func=_cmd_diff_check)

    # detour-audit
    p_det = sub.add_parser(
        "detour-audit",
        help="Audit post-routing detour ratios (actual/pad-MST), via counts, tall U-turns, and pretzel branches",
    )
    p_det.add_argument("board", help="board.json path")
    p_det.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_det.add_argument(
        "--skip-nets",
        nargs="*",
        default=None,
        help="Net names to omit (default: auto-skip all ground-plane nets via is_gnd_plane_net; pass explicit names or empty --skip-nets to override)",
    )
    p_det.add_argument("--skip-power", action="store_true", help="Skip power-rail nets during detour-ratio auditing")
    p_det.add_argument("--min-ratio", type=float, default=1.65, help="Flag detour ratio >= threshold (default: 1.65)")
    p_det.add_argument("--min-extra", type=float, default=6.0, help="Flag extra length >= mm (default: 6.0)")
    p_det.add_argument("--min-u-turn", type=float, default=2.0, help="Flag same-layer U-turn leg depth >= mm (default: 2.0)")
    p_det.add_argument("--max-branch-turn", type=float, default=225.0, help="Flag single-branch cumulative turn >= deg (0 to disable; default: 225.0)")
    p_det.add_argument("--min-reversals", type=int, default=2, help="Minimum axis reversals for S-curve pretzel detection (default: 2)")
    p_det.add_argument("--max-branch-segs", type=int, default=6, help="Minimum segments for multi-jog staircase pretzel detection (default: 6)")
    p_det.add_argument("--json", action="store_true", help="Emit JSON to stdout (default; accepted for CLI compatibility)")
    p_det.add_argument("-o", "--output", default="")
    p_det.set_defaults(func=_cmd_detour_audit)

    # b2b-check
    p_b2b = sub.add_parser(
        "b2b-check",
        help="Verify 3D assembly world-coordinate pin-by-pin mating across B2B or castellated boards",
    )
    p_b2b.add_argument("base_board", help="Carrier/base board.json path")
    p_b2b.add_argument("mate_board", help="Daughter/mate board.json path")
    p_b2b.add_argument("--pair", nargs="+", required=True, help="Connector ref pairs BASE_REF:MATE_REF (e.g. CN1:CN3 CN2:CN2)")
    p_b2b.add_argument(
        "--mount",
        choices=["top-to-bottom", "face-to-face-x", "face-to-face-y"],
        default="top-to-bottom",
        help="3D mating orientation (default: top-to-bottom, both boards facing +Z)",
    )
    p_b2b.add_argument("--angle", type=float, default=None, help="Optional explicit rotation angle in deg (auto-fitted when >=2 pairs)")
    p_b2b.add_argument("--power-nets", nargs="*", default=[], help="Additional explicit power rail net names")
    p_b2b.add_argument("--identical-nets", action="store_true", help="Require exact net-name equality on every mated non-NC pin")
    p_b2b.add_argument("--pitch-tol", type=float, default=0.15, help="Maximum allowed physical pin pitch offset in mm (default: 0.15)")
    p_b2b.add_argument("--centroid-tol", type=float, default=0.25, help="Maximum allowed inter-connector centroid drift in mm (default: 0.25)")
    p_b2b.add_argument("--no-gender-check", action="store_true", help="Disable B2B plug/receptacle gender complementarity check")
    p_b2b.add_argument("-o", "--output", default="")
    p_b2b.set_defaults(func=_cmd_b2b_check)

    # cutout-check
    p_cut = sub.add_parser(
        "cutout-check",
        help="Check internal board cutouts (ISBOARDCUTOUT/slots) severance and milling edge clearance",
    )
    p_cut.add_argument("board", help="board.json path")
    p_cut.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_cut.add_argument("--min-cutout", type=float, default=0.50, help="Minimum copper-to-cutout margin in mm (default: 0.50)")
    p_cut.add_argument("--min-outline", type=float, default=0.50, help="Minimum copper-to-outline margin in mm (default: 0.50)")
    p_cut.add_argument("--no-outline", action="store_true", help="Skip outer board outline check (check internal cutouts only)")
    p_cut.add_argument("--only-new", action="store_true", help="Inspect only newly added scenario copper")
    p_cut.add_argument("--skip-nets", nargs="*", default=[])
    p_cut.add_argument("-o", "--output", default="")
    p_cut.set_defaults(func=_cmd_cutout_check)

    # fab-check
    p_fab = sub.add_parser(
        "fab-check",
        help="Run raw-geometry pre-fab DFM (drill-to-drill, cross-net mask bridge, pad-to-edge/cutout) & redundant signal trace loop checks",
    )
    p_fab.add_argument("board", help="board.json path")
    p_fab.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_fab.add_argument("--min-hole-gap", type=float, default=0.20, help="Minimum drill-edge to drill-edge distance in mm (default: 0.20)")
    p_fab.add_argument("--min-mask-web", type=float, default=0.075, help="Minimum cross-net solder-mask bridge in mm (default: 0.075)")
    p_fab.add_argument("--mask-exp", type=float, default=0.0508, help="Default per-side solder-mask expansion in mm (default: 0.0508 = 2 mil)")
    p_fab.add_argument("--min-pad-edge", type=float, default=0.20, help="Minimum fixed-pad copper distance to board outline/cutouts in mm (default: 0.20)")
    p_fab.add_argument("--min-trace-width", type=float, default=0.125, help="Minimum allowed track/arc width in mm (default: 0.125; 0 to disable)")
    p_fab.add_argument("--min-via-drill", type=float, default=0.15, help="Minimum allowed through-via drill diameter in mm (default: 0.15; 0 to disable)")
    p_fab.add_argument("--min-annular-ring", type=float, default=0.075, help="Minimum allowed through-via annular ring (dia - drill) / 2 in mm (default: 0.075; 0 to disable)")
    p_fab.add_argument("--max-drill-aspect-ratio", type=float, default=8.0, help="Maximum allowed through-via drill aspect ratio board_thickness / drill (default: 8.0; 0 to disable)")
    p_fab.add_argument("--skip-castellated", action="store_true", help="Skip outer-outline pad clearance check for edge-straddling castellated pads")
    p_fab.add_argument("--include-power-loops", action="store_true", help="Also report single-layer trace cycles on power/ground nets")
    p_fab.add_argument("--strict-keepout", action="store_true", help="Check all copper primitives (tracks/arcs/vias/regions) against COPPER keepouts instead of regions-only default")
    p_fab.add_argument("--skip-nets", nargs="*", default=[])
    p_fab.add_argument("--power-nets", nargs="*", default=[])
    p_fab.add_argument("--json", action="store_true", help="Emit JSON to stdout (default; accepted for CLI compatibility)")
    p_fab.add_argument("-o", "--output", default="")
    p_fab.set_defaults(func=_cmd_fab_check)

    # silk-audit
    p_slk = sub.add_parser(
        "silk-audit",
        help="Offline audit PCB silkscreen designator ownership (<=1.0 mm & nearest==self), bottom double-mirror, and pad/text overlaps",
    )
    p_slk.add_argument("source", help="EasyEDA .epro2/.epcb2/.eprj3 or pcbtwin board.json path")
    p_slk.add_argument("--pcb-index", type=int, default=0, help="PCB document index inside .epro2 (default: 0)")
    p_slk.add_argument("--max-owner-dist", type=float, default=1.0, help="Maximum allowed visible designator distance to own component in mm (default: 1.0)")
    p_slk.add_argument("--min-pad-clearance", type=float, default=0.10, help="Minimum silkscreen clearance to same-side exposed pads in mm (default: 0.10)")
    p_slk.add_argument("--min-text-clearance", type=float, default=0.05, help="Minimum silkscreen text-to-text clearance in mm (default: 0.05)")
    p_slk.add_argument("--ambiguity-tol", type=float, default=0.05, help="Tolerance margin before flagging closer neighbor ownership in mm (default: 0.05)")
    p_slk.add_argument("--max-designator-chars", type=int, default=12, help="Info threshold for overly long designator strings; 0 to disable (default: 12)")
    p_slk.add_argument("--max-legend-offset", type=float, default=2.5, help="Maximum allowed pinout-legend lateral/envelope offset from connector in mm; 0 to disable (default: 2.5)")
    p_slk.add_argument("--include-dnp", action="store_true", help="Also audit DNP component designators")
    p_slk.add_argument("--json", action="store_true", help="Emit JSON to stdout (default; accepted for CLI compatibility)")
    p_slk.add_argument("-o", "--output", default="")
    p_slk.set_defaults(func=_cmd_silk_audit)

    # hv-check
    p_hv = sub.add_parser("hv-check", help="Check IEC 60664-1 high-voltage creepage (around milled slots) and clearance")
    p_hv.add_argument("board", help="board.json path")
    p_hv.add_argument("scenario", nargs="?", default="", help="Optional scenario.json / route.json")
    p_hv.add_argument("--hv-config", required=True, help="JSON mapping HV net names to voltages (or {hv_nets, lv_nets, slots, floating_groups})")
    p_hv.add_argument("--grade", choices=["basic", "reinforced"], default="basic")
    p_hv.add_argument("--pollution-degree", type=int, default=2)
    p_hv.add_argument("--material-group", default="IIIa")
    p_hv.add_argument("--dedupe-pairs", action="store_true", help="Keep only worst violation per (net_a, net_b, layer, kind) pair")
    p_hv.add_argument("--verbose", action="store_true", help="Emit all raw primitive-pair violations without pair deduplication")
    p_hv.add_argument("-o", "--output", default="")
    p_hv.set_defaults(func=_cmd_hv_check)

    # bom-audit
    p_bom = sub.add_parser(
        "bom-audit",
        help="Audit three-way BOM/PCB material parameter sync, DNP hygiene, EMS Comment auto-match risk, MLCC CV ceiling, and square-pin PTH holes",
    )
    p_bom.add_argument("board", help="board.json path")
    p_bom.add_argument("--bom", default="", help="Optional single-board BOM (.csv or .json)")
    p_bom.add_argument("--min-hole-clearance", type=float, default=0.08, help="Minimum PTH hole margin over square-pin diagonal in mm (default: 0.08)")
    p_bom.add_argument("--no-comment-check", action="store_true", help="Disable EMS Comment auto-match ambiguity warnings")
    p_bom.add_argument("--no-package-ceiling", action="store_true", help="Disable small-package MLCC capacitance/voltage ceiling check")
    p_bom.add_argument("-o", "--output", default="")
    p_bom.set_defaults(func=_cmd_bom_audit)

    # body-check
    p_b3d = sub.add_parser("body-check", help="Check true 3D component body clearances, max-tolerance envelopes, and neighbor-pad overhangs")
    p_b3d.add_argument("board", help="board.json path")
    p_b3d.add_argument("--bodies-dir", required=True, help="Directory of footprint 3D body JSON files")
    p_b3d.add_argument("--scenario", default="", help="Optional scenario.json containing placement overrides")
    p_b3d.add_argument("--clearance", type=float, default=0.254, help="Minimum 3D body-to-body spacing in mm (default: 0.254)")
    p_b3d.add_argument("--pad-clearance", type=float, default=0.0, help="Minimum 3D body-to-neighbor-exposed-pad spacing in mm (0 to disable)")
    p_b3d.add_argument("--tolerance-expand", type=float, default=0.0, help="Per-body outward tolerance expansion in mm for worst-case max dimensions")
    p_b3d.add_argument("--include-dnp", action="store_true", help="Include DNP / Not Fitted components instead of skipping them")
    p_b3d.add_argument("--exclude", nargs="*", default=[])
    p_b3d.add_argument("-o", "--output", default="")
    p_b3d.set_defaults(func=_cmd_body_check)

    # gnd-solve
    p_gnd = sub.add_parser("gnd-solve", help="Simulate multi-layer GND pours and optionally solve islands (--authorize-gnd)")
    p_gnd.add_argument("board", help="board.json path")
    p_gnd.add_argument("scenario", help="scenario.json / route.json path")
    p_gnd.add_argument("--sim-only", action="store_true", help="Only simulate pours & report islands without modifying copper")
    p_gnd.add_argument("--authorize-gnd", action="store_true", help="Explicitly unlock GND via/bridge synthesis (owner opt-in)")
    p_gnd.add_argument("--gnd-net", default="GND")
    p_gnd.add_argument("--layers", nargs="*", default=None)
    p_gnd.add_argument("--via-d", type=float, default=0.35)
    p_gnd.add_argument("--via-h", type=float, default=0.20)
    p_gnd.add_argument("--clearance", type=float, default=0.126)
    p_gnd.add_argument("--grid-step", type=float, default=0.05)
    p_gnd.add_argument("-o", "--output", default="")
    p_gnd.set_defaults(func=_cmd_gnd_solve)

    # sync
    p_sync = sub.add_parser("sync", help="Bidirectional Altium sync: detect-overrides / plan / verify")
    s_sub = p_sync.add_subparsers(dest="sync_cmd", required=True)

    s_det = s_sub.add_parser("detect-overrides", help="Detect manual user AD edits to freeze")
    s_det.add_argument("baseline", help="Baseline board.json")
    s_det.add_argument("live", help="Live readback board.json")
    s_det.add_argument("--skip-nets", nargs="*", default=[])
    s_det.add_argument("--tol", type=float, default=0.005)
    s_det.add_argument("-o", "--output", default="")
    s_det.set_defaults(func=_cmd_sync)

    s_plan = s_sub.add_parser("plan", help="Plan minimal atomic Altium writeback (respecting frozen nets & GND guard)")
    s_plan.add_argument("live", help="Live board.json")
    s_plan.add_argument("scenario", help="Target scenario.json / route.json")
    s_plan.add_argument("--overrides", default="", help="Optional overrides.json manifest")
    s_plan.add_argument("--authorize-gnd", action="store_true")
    s_plan.add_argument("--no-protect-gnd", action="store_true")
    s_plan.add_argument("--tol", type=float, default=0.005)
    s_plan.add_argument("-o", "--output", default="")
    s_plan.set_defaults(func=_cmd_sync)

    s_ver = s_sub.add_parser("verify", help="Verify post-writeback readback diff == (0, 0)")
    s_ver.add_argument("scenario", help="Expected scenario.json / route.json")
    s_ver.add_argument("readback", help="Post-writeback board.json")
    s_ver.add_argument("--nets", nargs="*", default=[])
    s_ver.add_argument("--tol", type=float, default=0.01)
    s_ver.add_argument("-o", "--output", default="")
    s_ver.set_defaults(func=_cmd_sync)

    # sync-easyeda
    p_see = sub.add_parser("sync-easyeda", help="Bidirectional EasyEDA Pro sync: dump-js / plan / patch-epcb / verify")
    ee_sub = p_see.add_subparsers(dest="ee_sync_cmd", required=True)

    ee_dump = ee_sub.add_parser("dump-js", help="Emit async JS for `lceda-pro invoke` live/cloud PCB snapshot")
    ee_dump.add_argument("-o", "--output", default="")
    ee_dump.set_defaults(func=_cmd_sync_easyeda)

    ee_plan = ee_sub.add_parser("plan", help="Plan minimal EasyEDA Pro writeback & optionally emit `lceda-pro invoke` JS")
    ee_plan.add_argument("live", help="Live board.json")
    ee_plan.add_argument("scenario", help="Target scenario.json / route.json")
    ee_plan.add_argument("--overrides", default="", help="Optional overrides.json manifest")
    ee_plan.add_argument("--authorize-gnd", action="store_true")
    ee_plan.add_argument("--no-protect-gnd", action="store_true")
    ee_plan.add_argument("--tol", type=float, default=0.005)
    ee_plan.add_argument("-o", "--output", default="")
    ee_plan.add_argument("--js-out", default="", help="Optional path to write `lceda-pro invoke` batch JS")
    ee_plan.set_defaults(func=_cmd_sync_easyeda)

    ee_patch = ee_sub.add_parser("patch-epcb", help="Patch .epcb2/.epcb directly with delta copper & optionally run `lceda-pro format validate`")
    ee_patch.add_argument("src_epcb", help="Input .epcb2 / .epcb file")
    ee_patch.add_argument("live", help="Live board.json parsed from src_epcb")
    ee_patch.add_argument("scenario", help="Target scenario.json / route.json")
    ee_patch.add_argument("-o", "--output", required=True, help="Output patched .epcb2 file")
    ee_patch.add_argument("--overrides", default="")
    ee_patch.add_argument("--authorize-gnd", action="store_true")
    ee_patch.add_argument("--no-protect-gnd", action="store_true")
    ee_patch.add_argument("--tol", type=float, default=0.005)
    ee_patch.add_argument("--validate", action="store_true", help="Run official `lceda-pro format validate` on output")
    ee_patch.set_defaults(func=_cmd_sync_easyeda)

    ee_ver = ee_sub.add_parser("verify", help="Verify EasyEDA post-writeback readback diff == (0, 0) (reconciling split segments)")
    ee_ver.add_argument("scenario", help="Expected scenario.json / route.json")
    ee_ver.add_argument("readback", help="Post-writeback board.json")
    ee_ver.add_argument("--nets", nargs="*", default=[])
    ee_ver.add_argument("--tol", type=float, default=0.01)
    ee_ver.add_argument("-o", "--output", default="")
    ee_ver.set_defaults(func=_cmd_sync_easyeda)

    # sch-audit
    p_sa = sub.add_parser("sch-audit", help="Run 11-rule zero-tolerance schematic geometry collision audit & optional red-pen PNG overlays")
    p_sa.add_argument("geom", help="Schematic geometry JSON exported by `pcbtwin sch-easyeda dump-js` (or compatible adapter)")
    p_sa.add_argument("--min-font", type=float, default=9.0, help="Minimum allowed visible attribute font size in pt (0 to disable; default: 9.0)")
    p_sa.add_argument("--png-dir", default="", help="Optional directory containing exported schematic PNGs for red-pen annotation")
    p_sa.add_argument("--redpen-dir", default="", help="Optional output directory for numbered red-pen overlay PNGs")
    p_sa.add_argument("--cluster-radius", type=float, default=28.0, help="Spatial clustering radius in schematic raw units for red circles")
    p_sa.add_argument("-o", "--output", default="", help="Optional full JSON audit report path")
    p_sa.set_defaults(func=_cmd_sch_audit)

    # sch-easyeda
    p_se = sub.add_parser("sch-easyeda", help="EasyEDA Pro schematic native CLI JS helpers: dump-js / polish-js / engine-js")
    se_sub = p_se.add_subparsers(dest="ee_sch_cmd", required=True)

    se_dump = se_sub.add_parser("dump-js", help="Emit async JS for `lceda-pro invoke` to dump all schematic page geometry")
    se_dump.add_argument("--schematics", nargs="*", default=[], help="Optional schematic names to include (default: all)")
    se_dump.add_argument("-o", "--output", default="")
    se_dump.set_defaults(func=_cmd_sch_easyeda)

    se_pol = se_sub.add_parser("polish-js", help="Emit async JS to normalize fonts (10pt), hide redundant GND text, and center 100% horizontal wire labels")
    se_pol.add_argument("--schematics", nargs="*", default=[], help="Optional schematic names to include (default: all)")
    se_pol.add_argument("--min-font", type=float, default=10.0, help="Target normalized font size in pt (default: 10.0)")
    se_pol.add_argument("--keep-gnd-text", action="store_true", help="Keep visible 'GND' text on Ground flags instead of clean blue bars")
    se_pol.add_argument("--label-overrides", default="", help="Optional JSON file mapping net names to {x, y, rot}")
    se_pol.add_argument("--no-save", action="store_true", help="Do not call eda.sch_Document.save() after polishing each page")
    se_pol.add_argument("-o", "--output", default="")
    se_pol.set_defaults(func=_cmd_sch_easyeda)

    se_eng = se_sub.add_parser("engine-js", help="Emit reusable two-pass ONLINE-safe EasyEDA Pro modular schematic builder JS library")
    se_eng.add_argument("-o", "--output", default="")
    se_eng.set_defaults(func=_cmd_sch_easyeda)

    # stackup-audit
    p_st = sub.add_parser("stackup-audit", help="Offline audit PCB stackup thickness, mirror symmetry, default-FR4 leftovers & controlled impedance")
    p_st.add_argument("source", help="Altium .PcbDoc, EasyEDA .epro2, or stackup JSON")
    p_st.add_argument("--nominal-thickness", type=float, default=None, help="Nominal target total board thickness in mm (e.g. 1.60)")
    p_st.add_argument("--thickness-tol", type=float, default=0.12, help="Allowed thickness tolerance in mm (default: 0.12)")
    p_st.add_argument("--max-asymmetry", type=float, default=0.03, help="Maximum allowed mirrored dielectric asymmetry in mm (default: 0.03)")
    p_st.add_argument("--check-trace", action="append", nargs="*", default=[], help="Impedance check specs: LAYER:W_MM:TARGET_OHM or LAYER:W_MM:S_MM:TARGET_OHM (repeatable or space-separated)")
    p_st.add_argument("-o", "--output", default="")
    p_st.set_defaults(func=_cmd_stackup_audit)

    # mech-fit
    p_mf = sub.add_parser("mech-fit", help="Offline OpenCascade (OCP) PCBA STEP <-> enclosure STEP clearance/tolerance sweep & laser DXF audit")
    p_mf.add_argument("--pcba-step", default="", help="PCBA 3D STEP file")
    p_mf.add_argument("--shell", nargs="*", default=[], help="One or more enclosure/shell STEP files")
    p_mf.add_argument("--min-clearance", type=float, default=0.15, help="Minimum allowed clearance in mm (default: 0.15)")
    p_mf.add_argument("--tolerance-budget", type=float, default=0.0, help="Worst-case assembly/fab tolerance budget in mm")
    p_mf.add_argument("--z-offsets", default="0.0", help="Comma-separated board Z offsets in mm (e.g. '-0.16,0,0.16')")
    p_mf.add_argument("--skip-substrate", action="store_true", help="Exclude largest board-substrate solid from clearance checks")
    p_mf.add_argument("--laser-dxf", default="", help="Optional 1:1 mm laser-marking or gasket DXF to verify")
    p_mf.add_argument("--dxf-layers", nargs="*", default=["MARK", "OUTLINE"], help="Required non-empty DXF layers")
    p_mf.add_argument("--dxf-expected-size", default="", help="Optional expected DXF extents 'W,H' in mm")
    p_mf.add_argument("--parasolid-xt", nargs="*", default=[], help="Optional Parasolid .x_t files to verify against --xt-max-schema")
    p_mf.add_argument("--xt-max-schema", type=float, default=34.0, help="Maximum allowed Parasolid schema version (default: 34.0 for SW 2022)")
    p_mf.add_argument("--drawing-pdf", nargs="*", default=[], help="Optional engineering drawing PDFs to scan for #808000 dangling dimensions")
    p_mf.add_argument("--fab-xlsx", nargs="*", default=[], help="Optional manufacturing/BOM .xlsx files to scan for accidental '=' prose formulas")
    p_mf.add_argument("--stl", nargs="*", default=[], help="Optional binary/ASCII .stl meshes to audit for watertightness, non-manifold edges & degenerate triangles")
    p_mf.add_argument("--harness-json", default="", help="Optional 3D wire-harness JSON spec to audit for self-ignore blind spots, straight exit stubs & bend ratios")
    p_mf.add_argument("--min-exit-stub", type=float, default=3.0, help="Minimum straight exit stub length from connector mouth in mm (default: 3.0)")
    p_mf.add_argument("--min-bend-ratio", type=float, default=1.4, help="Minimum centerline bend-radius to wire-OD ratio R_min/OD (default: 1.4)")
    p_mf.add_argument("--fastener-json", default="", help="Optional whole-product fastener manifest JSON to audit for total drift, unmodeled bosses, engagement & tool envelopes")
    p_mf.add_argument("--min-engagement-turns", type=float, default=1.5, help="Minimum required metric thread engagement turns (default: 1.5)")
    p_mf.add_argument("--min-nyloc-protrusion", type=float, default=1.0, help="Minimum required screw protrusion past Nyloc locknut face in mm (default: 1.0)")
    p_mf.add_argument("-o", "--output", default="")
    p_mf.set_defaults(func=_cmd_mech_fit)

    # gerber-audit
    p_ga = sub.add_parser("gerber-audit", help="Polarity-merged RS-274X Gerber + Excellon DRL pre-fab auditor (slits, necks, drills, annular rings, mask bridges, paste, plugged-via silk)")
    p_ga.add_argument("gerber_dir", help="Directory or .zip archive containing Gerber + DRL manufacturing files")
    p_ga.add_argument("--copper-oz", type=float, default=1.0, help="Copper weight in oz (sets default 0.20 mm slit/neck floor for >=2 oz)")
    p_ga.add_argument("--min-gap", type=float, default=None, help="Minimum copper air-gap / micro-slit threshold in mm")
    p_ga.add_argument("--min-neck", type=float, default=None, help="Minimum copper neck / sliver threshold in mm")
    p_ga.add_argument("--min-drill-gap", type=float, default=0.20, help="Minimum drill edge-to-edge gap in mm (default: 0.20)")
    p_ga.add_argument("--min-ring", type=float, default=0.15, help="Minimum plated annular ring in mm (default: 0.15)")
    p_ga.add_argument("--min-castellated-ring", type=float, default=0.18, help="Minimum castellated half-hole ring in mm (default: 0.18)")
    p_ga.add_argument("--min-mask-bridge", type=float, default=0.08, help="Minimum soldermask bridge width in mm (default: 0.08)")
    p_ga.add_argument("--min-silk-via-gap", type=float, default=0.05, help="Minimum silkscreen gap to tented/plugged via drill hole in mm (default: 0.05)")
    p_ga.add_argument("--paste-free", default="", help="Optional JSON list of {x, y, side, radius_mm, label} paste-free pads")
    p_ga.add_argument("--board-json", default="", help="Optional board.json for resolving DNP/ref paste-free pads and auto-aligning Gerber origin")
    p_ga.add_argument("--strip-paste-refs", nargs="*", default=[], help="Designators or ranges (e.g. C13 C14 R31 TP1..TP3) to verify/strip from GTP/GBP paste")
    p_ga.add_argument("--strip-paste-dnp", action="store_true", help="Also verify/strip all DNP components marked in --board-json from GTP/GBP paste")
    p_ga.add_argument("--strip-paste-out", default="", help="Output directory or .zip path for paste-stripped Gerber package (audited after stripping)")
    p_ga.add_argument("--max-per-kind", type=int, default=50, help="Maximum findings emitted per (code, layer) bucket; set 0 to disable truncation (default: 50)")
    p_ga.add_argument("--roi", default="", help="Optional Gerber bounding box XMIN,YMIN,XMAX,YMAX (mm) to audit a local ECO region")
    p_ga.add_argument("-o", "--output", default="")
    p_ga.set_defaults(func=_cmd_gerber_audit)

    # sch-contract
    p_sc = sub.add_parser("sch-contract", help="Extract & verify hardware-to-firmware interface contract (MCU pins, dividers, LED polarity, rails) from offline .SchDoc or board.json")
    p_sc.add_argument("source", help="Altium .SchDoc or pcbtwin board.json")
    p_sc.add_argument("--mcu-refs", nargs="*", default=[], help="Optional explicit MCU designators (default: largest U* IC)")
    p_sc.add_argument("--expected", default="", help="Optional expected firmware interface contract JSON to diff against")
    p_sc.add_argument("--divider-tol-pct", type=float, default=2.0, help="Allowed voltage-divider ratio tolerance in %% (default: 2.0)")
    p_sc.add_argument("-o", "--output", default="")
    p_sc.set_defaults(func=_cmd_sch_contract)

    # toolchain-sync
    p_ts = sub.add_parser("toolchain-sync", help="Audit & unify PCB/CAD Skills and MCP configs across all local coding agents, upgrading stale copies and purging retired versions")
    p_ts.add_argument("--manifest", required=True, help="JSON manifest specifying canonical skills, MCPs, targets, PyPI packages, and obsolete paths")
    p_ts.add_argument("--home-dir", default="", help="Optional override for user home directory (useful for testing)")
    p_ts.add_argument("--apply", action="store_true", help="Apply link repairs, config updates, PyPI upgrades, and obsolete removals")
    p_ts.add_argument("--upgrade-pypi", action="store_true", help="Check PyPI for newer canonical MCP package versions")
    p_ts.add_argument("-o", "--output", default="")
    p_ts.set_defaults(func=_cmd_toolchain_sync)

    # portfolio-check
    p_pc = sub.add_parser("portfolio-check", help="Read-only health check across hardware project folders (Git hygiene, dirty counts, Stage progress, newest EDA/CAD files)")
    p_pc.add_argument("roots", nargs="+", help="One or more hardware repo paths or parent folders")
    p_pc.add_argument("--max-depth", type=int, default=3, help="Directory scan depth per project (default: 3)")
    p_pc.add_argument("-o", "--output", default="")
    p_pc.set_defaults(func=_cmd_portfolio_check)

    # place-check
    p_plc = sub.add_parser(
        "place-check",
        help="Read-only zero-trust PCB placement audit (hard collisions, HPWL/crossings/density, engineering partitioning, optional ref delta)",
    )
    p_plc.add_argument("board", help="board.json path")
    p_plc.add_argument("--placements", default="", help="Optional placement override JSON (or scenario.json containing placements)")
    p_plc.add_argument("--ref", default="", help="Optional human reference board.json for delta ratios")
    p_plc.add_argument("--bodies", default="", help="Optional directory of footprint 3D body JSON files")
    p_plc.add_argument("--min-gap", type=float, default=0.25, help="Minimum rework courtyard gap in mm (default: 0.25)")
    p_plc.add_argument("--edge-clearance", type=float, default=0.25, help="Minimum non-connector edge clearance warning in mm (default: 0.25)")
    p_plc.add_argument("--hole-head", type=float, default=4.5, help="Minimum mounting-hole screw-head keepout diameter in mm (default: 4.5)")
    p_plc.add_argument("--decap-max", type=float, default=3.0, help="Maximum decoupling cap to IC power-pad distance in mm (default: 3.0)")
    p_plc.add_argument("--xtal-max", type=float, default=6.0, help="Maximum crystal/clock to paired IC distance in mm (default: 6.0)")
    p_plc.add_argument("--rf-noise-min", type=float, default=6.0, help="Minimum RF/analog to switching-power separation in mm (default: 6.0)")
    p_plc.add_argument("--density-target", type=float, default=60.0, help="Target max per-side occupancy density in %% (default: 60.0)")
    p_plc.add_argument("-o", "--output", default="", help="Optional full JSON audit report path")
    p_plc.set_defaults(func=_cmd_place_check)

    # place-render
    p_plr = sub.add_parser(
        "place-render",
        help="Render headless dark-slate placement audit or side-by-side reference comparison PNG (and optional congestion heatmap)",
    )
    p_plr.add_argument("board", help="board.json path")
    p_plr.add_argument("-o", "--output", required=True, help="Output PNG path")
    p_plr.add_argument("--placements", default="", help="Optional placement override JSON (or scenario.json containing placements)")
    p_plr.add_argument("--ref", default="", help="Optional human reference board.json for Left|Right side-by-side rendering")
    p_plr.add_argument("--bodies", default="", help="Optional directory of footprint 3D body JSON files")
    p_plr.add_argument("--heatmap", default="", help="Optional output PNG path for ratsnest congestion heatmap")
    p_plr.add_argument("--px-per-mm", type=float, default=24.0, help="Target rendering resolution in px/mm (auto-capped for huge boards; default: 24)")
    p_plr.add_argument("--no-ratsnest", action="store_true", help="Hide MST ratsnest lines")
    p_plr.set_defaults(func=_cmd_place_render)

    # route-render
    p_rr = sub.add_parser(
        "route-render",
        help="Render headless dark-background per-layer copper and composite PCB PNGs (supports --zoom and --compare)",
    )
    p_rr.add_argument("board", help="board.json path")
    p_rr.add_argument("--out-dir", default="", help="Output directory for <layer>.png and composite.png")
    p_rr.add_argument("-o", "--out", default="", help="Single output PNG path (paired with --layer)")
    p_rr.add_argument("--layers", default="", help="Comma-separated layer list (e.g. TOP,L2,L3,BOT,composite)")
    p_rr.add_argument("--layer", default="", help="Single layer name or 'composite' when using --out")
    p_rr.add_argument("--scenario", default="", help="Optional scenario.json overlay for board")
    p_rr.add_argument("--compare", default="", help="Optional second board.json for unified-scale Left|Right comparison")
    p_rr.add_argument("--compare-scenario", default="", help="Optional scenario.json overlay for --compare board")
    p_rr.add_argument("--titles", default="", help="Optional comma-separated panel titles 'Left,Right'")
    p_rr.add_argument("--dpi", type=int, default=180, help="Output DPI (default: 180)")
    p_rr.add_argument("--zoom", type=_parse_bbox, default=None, help="Optional ROI zoom box 'x0,y0,x1,y1' in mm")
    p_rr.set_defaults(func=_cmd_route_render)

    # verify-freeze
    p_vf = sub.add_parser(
        "verify-freeze",
        help="Read-only verification of exact pose, aoutline, pad, outline, stackup, and NPTH invariance between Phase 1 placed and Phase 2 routed boards",
    )
    p_vf.add_argument("placed", help="Frozen Phase 1 placed board.json path")
    p_vf.add_argument("routed", help="Phase 2 routed board.json path")
    p_vf.add_argument(
        "--locked-refs",
        nargs="+",
        action="extend",
        default=[],
        help="Optional explicit locked designators (comma- or space-separated, e.g. U1,U7,_FREE_PADS)",
    )
    p_vf.add_argument("--tol", type=float, default=1e-6, help="Numeric drift tolerance in mm/deg (default: 1e-6)")
    p_vf.add_argument("-o", "--output", default="", help="Optional full JSON report path")
    p_vf.set_defaults(func=_cmd_verify_freeze)

    # init-orca-bot
    p_ob = sub.add_parser(
        "init-orca-bot",
        help="Hydrate an Orca Hardware PCB Assistant bot (SOUL.md, MEMORY.md, patrol-log, Skill link, toolchain manifest, daily automation) or export a shareable Orca Bot Package ZIP",
    )
    p_ob.add_argument("--name", default="硬件pcb助手", help="Orca bot display name (default: '硬件pcb助手')")
    p_ob.add_argument("--agent", default="antigravity", help="Preferred Orca agent hint (antigravity/claude/codex/cursor)")
    p_ob.add_argument("--lang", choices=["zh", "en"], default="zh", help="Language for generated SOUL.md (default: zh)")
    p_ob.add_argument("--bot-dir", default="", help="Explicit Orca bot home directory (default: auto-detect under ~/.orca/bots/)")
    p_ob.add_argument("--kit-dir", default="", help="Path to pcb-agent-kit repository (default: auto-detect)")
    p_ob.add_argument("--hw-roots", nargs="*", default=[], help="Local hardware project parent directories for read-only patrol")
    p_ob.add_argument("--manifest", default="", help="Output path for local pcb-toolchain-manifest.json")
    p_ob.add_argument("--home-dir", default="", help="Optional override for user home directory")
    p_ob.add_argument("--force", action="store_true", help="Overwrite existing SOUL.md, MEMORY.md, and manifest")
    p_ob.add_argument("--sync-toolchain", action="store_true", help="Immediately unify all local agents' PCB/CAD Skills & MCPs")
    p_ob.add_argument("--upgrade-pypi", action="store_true", help="Also check & upgrade canonical MCP PyPI packages during --sync-toolchain")
    p_ob.add_argument("--enable-patrol", action="store_true", help="Register the daily hardware patrol & toolchain-sync Orca automation")
    p_ob.add_argument("--patrol-disabled", action="store_true", help="Create the daily patrol automation paused (--disabled)")
    p_ob.add_argument("--patrol-time", default="23:30", help="Daily patrol local time HH:MM (default: 23:30)")
    p_ob.add_argument("--timezone", default="Asia/Shanghai", help="IANA timezone for daily patrol (default: Asia/Shanghai)")
    p_ob.add_argument("--allow-git-push", action="store_true", help="Allow daily patrol prompt to push verified kit updates to git remote")
    p_ob.add_argument("--export-package", default="", help="Export a portable Orca Bot Package v1 ZIP instead of modifying local bot home")
    p_ob.set_defaults(func=_cmd_init_orca_bot)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
