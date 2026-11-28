#!/usr/bin/env python3
"""Check review-record coverage, not PCB quality. Never writes or connects to EDA."""
import argparse
import hashlib
import json
from pathlib import Path

from record_utils import (match_identity, nonempty, object_digest, read_json,
                          require, strings, validate_inventory)

NATIVE_KINDS = {"native-net-highlight", "native-net-selection"}


def check_review(inventory, review, evidence_root):
    nets = validate_inventory(inventory)
    match_identity(inventory, review)
    scope = review.get("scope")
    require(isinstance(scope, dict), "scope must be an object")
    mode = scope.get("mode")
    require(mode in {"module", "full-board"}, "scope.mode must be module or full-board")
    requested = strings(scope.get("nets"), "scope.nets")
    require(requested <= set(nets), "scope contains nets absent from inventory")
    require(mode != "full-board" or requested == set(nets),
            "full-board scope omits inventory nets")
    deferred = scope.get("deferred", {})
    require(isinstance(deferred, dict) and set(deferred) <= requested
            and all(nonempty(reason) for reason in deferred.values()),
            "deferred must map scoped net names to explicit user reasons")
    records = review.get("nets")
    evidence = review.get("evidence")
    require(isinstance(records, dict) and set(records) == requested,
            "review.net keys must exactly match scoped nets, including deferred nets")
    require(isinstance(evidence, dict), "evidence must be an object")
    root = Path(evidence_root).resolve()
    require(root.is_dir(), "evidence root does not exist")
    issues, completed, checked_objects = [], [], 0
    for name in sorted(requested):
        rec = records[name]
        require(isinstance(rec, dict), f"{name}: invalid review record")
        if name in deferred:
            require(rec.get("status") == "deferred-by-user", f"{name}: deferred status mismatch")
            issues.append(f"{name}: deferred by user: {deferred[name]}")
            continue
        net_issues = []
        if not nets[name]:
            net_issues.append("empty object inventory cannot establish a reviewed network")
        if rec.get("status") != "passed":
            net_issues.append("network is not recorded as passed")
        for key in ("connectivity", "clearance"):
            entry = rec.get(key)
            if not (isinstance(entry, dict) and entry.get("status") == "passed"
                    and entry.get("snapshot") == inventory["snapshot"]
                    and nonempty(entry.get("report"))):
                net_issues.append(f"{key}: missing current successful check/report reference")
        try:
            routing = rec.get("routing_analysis")
            require(isinstance(routing, dict), "routing_analysis: missing full-path explanation")
            require(routing.get("snapshot") == inventory["snapshot"],
                    "routing_analysis: stale snapshot")
            require(nonempty(routing.get("purpose")), "routing_analysis: missing network purpose")
            paths = routing.get("paths")
            require(isinstance(paths, list) and paths, "routing_analysis: no complete paths")
            traced, path_ids = set(), set()
            for path in paths:
                require(isinstance(path, dict) and nonempty(path.get("id")),
                        "routing_analysis: invalid path")
                require(path["id"] not in path_ids, "routing_analysis: duplicate path ID")
                path_ids.add(path["id"])
                require(all(nonempty(path.get(key)) for key in ("from", "to", "connection_basis")),
                        f"{path['id']}: missing terminals or actual connection basis")
                members = strings(path.get("object_ids"), f"{path['id']}.object_ids")
                unknown = members - set(nets[name])
                require(not unknown, f"{path['id']}: unknown/stale path objects: "
                        + ", ".join(sorted(unknown)))
                traced |= members
            omitted = set(nets[name]) - traced
            require(not omitted, "routing_analysis: objects absent from complete paths: "
                    + ", ".join(sorted(omitted)))
        except ValueError as exc:
            net_issues.append(str(exc))
        checks = rec.get("checks")
        require(isinstance(checks, list), f"{name}: checks must be an array")
        check_map = {}
        for item in checks:
            require(isinstance(item, dict) and nonempty(item.get("id")), f"{name}: invalid check")
            require(item["id"] not in check_map, f"{name}: duplicate check ID {item['id']}")
            check_map[item["id"]] = item
        missing = set(nets[name]) - set(check_map)
        extra = set(check_map) - set(nets[name])
        if missing:
            net_issues.append("missing objects: " + ", ".join(sorted(missing)))
        if extra:
            net_issues.append("unknown/stale objects: " + ", ".join(sorted(extra)))
        for oid in sorted(set(nets[name]) & set(check_map)):
            obj, item = nets[name][oid], check_map[oid]
            try:
                require(item.get("kind") == obj["kind"], "object kind differs")
                require(item.get("object_digest") == object_digest(obj), "object geometry digest differs")
                require(item.get("status") == "passed" and nonempty(item.get("finding")),
                        "missing passed status or actual visual finding")
                routing = item.get("routing")
                require(isinstance(routing, dict) and nonempty(routing.get("connections")),
                        "missing actual endpoint/layer connections explanation")
                if obj["kind"] in {"track", "arc", "via", "branch"}:
                    require(nonempty(routing.get("decision")) and nonempty(routing.get("alternatives")),
                            "missing routing choice or comparison with direct/alternative paths")
                refs = strings(item.get("evidence"), f"{oid}.evidence")
                covered = set()
                for eid in sorted(refs):
                    ev = evidence.get(eid)
                    require(isinstance(ev, dict), f"unknown evidence {eid}")
                    require(ev.get("snapshot") == inventory["snapshot"], f"{eid}: stale snapshot")
                    require(ev.get("net") == name, f"{eid}: wrong net")
                    require(ev.get("kind") in NATIVE_KINDS, f"{eid}: not native net evidence")
                    require(ev.get("inspected") is True and nonempty(ev.get("finding")),
                            f"{eid}: no explicit image inspection")
                    require(oid in strings(ev.get("visible_objects"), f"{eid}.visible_objects"),
                            f"{eid}: does not list this object as visible")
                    layer = ev.get("layer")
                    require(layer in obj["layers"], f"{eid}: wrong object layer")
                    require(nonempty(ev.get("file")), f"{eid}: missing image path")
                    relative = Path(ev["file"])
                    require(not relative.is_absolute(), f"{eid}: use a path relative to evidence root")
                    image_path = (root / relative).resolve()
                    require(image_path.is_relative_to(root) and image_path.is_file(),
                            f"{eid}: file absent or outside evidence root")
                    payload = image_path.read_bytes()
                    require(payload.startswith(b"\x89PNG\r\n\x1a\n") or payload.startswith(b"\xff\xd8\xff"),
                            f"{eid}: expected a PNG or JPEG file")
                    require(ev.get("sha256") == hashlib.sha256(payload).hexdigest(),
                            f"{eid}: file hash differs")
                    covered.add(layer)
                require(covered == set(obj["layers"]), "not all relevant layers have image records")
                checked_objects += 1
            except ValueError as exc:
                net_issues.append(f"{oid}: {exc}")
        if net_issues:
            issues.extend(f"{name}: {message}" for message in net_issues)
        else:
            completed.append(name)
    return {
        "record_complete": not issues,
        "scope_mode": mode,
        "inventory_nets": len(nets),
        "scoped_nets": len(requested),
        "completed_net_records": completed,
        "complete_object_records": checked_objects,
        "deferred_nets": sorted(deferred),
        "issues": issues,
        "limitation": "Record consistency and declared path coverage only; no verification of physical path order, routing reasons, live state, image content, electrical or manufacturing quality."
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("review", type=Path)
    parser.add_argument("--evidence-root", type=Path)
    args = parser.parse_args()
    try:
        result = check_review(read_json(args.inventory), read_json(args.review),
                              args.evidence_root or args.review.parent)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"record_complete": False, "input_error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["record_complete"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
