#!/usr/bin/env python3
"""Validate declared deletion scope. Read-only; never executes an edit plan."""
import argparse
import json
from pathlib import Path

from record_utils import (match_identity, nonempty, object_digest, read_json,
                          require, strings, validate_inventory)


def check_edit_scope(inventory, plan):
    nets = validate_inventory(inventory)
    match_identity(inventory, plan)
    objects = {oid: (name, obj) for name, group in nets.items() for oid, obj in group.items()}
    scope = plan.get("scope")
    require(isinstance(scope, dict), "scope must be an object")
    allowed_nets = strings(scope.get("nets"), "scope.nets")
    require(allowed_nets <= set(nets), "scope has unknown nets")
    editable = strings(scope.get("editable_ids"), "scope.editable_ids")
    protected = strings(scope.get("protected_ids"), "scope.protected_ids", allow_empty=True)
    crossing = strings(scope.get("cross_boundary_ids"), "scope.cross_boundary_ids", allow_empty=True)
    require((editable | protected | crossing) <= set(objects), "scope has unknown object IDs")
    require(not editable & protected, "editable and protected sets overlap")
    require(crossing <= editable, "cross-boundary IDs must be classified as editable")
    require(all(objects[oid][0] in allowed_nets for oid in editable), "editable object outside scoped nets")
    scoped_ids = {oid for name in allowed_nets for oid in nets[name]}
    require(scoped_ids <= editable | protected, "unclassified objects exist on scoped nets")
    deletions = plan.get("delete")
    require(isinstance(deletions, list) and deletions, "delete must be a nonempty array")
    seen, issues = set(), []
    for item in deletions:
        require(isinstance(item, dict) and nonempty(item.get("id")), "invalid deletion record")
        oid = item["id"]
        require(oid not in seen, f"duplicate deletion ID {oid}")
        seen.add(oid)
        if oid not in editable or oid in protected:
            issues.append(f"{oid}: deletion is outside editable scope or hits a protected object")
            continue
        net, obj = objects[oid]
        if item.get("net") != net or item.get("object_digest") != object_digest(obj):
            issues.append(f"{oid}: stale geometry or wrong network")
        if not nonempty(item.get("reason")):
            issues.append(f"{oid}: deletion reason is missing")
        if oid in crossing:
            reconnect = item.get("reconnect")
            valid = isinstance(reconnect, dict) and nonempty(reconnect.get("plan"))
            points = reconnect.get("preserved_boundary_points") if valid else None
            if not isinstance(points, list) or not points:
                issues.append(f"{oid}: cross-boundary deletion lacks preserved endpoints/reconnection plan")
            else:
                for point in points:
                    if not (isinstance(point, dict) and nonempty(point.get("layer"))
                            and point["layer"] in obj["layers"]
                            and all(isinstance(point.get(k), (int, float))
                                    and not isinstance(point[k], bool) for k in ("x", "y"))):
                        issues.append(f"{oid}: invalid boundary point")
    return {"scope_record_valid": not issues, "deletion_count": len(deletions),
            "issues": issues,
            "limitation": "Checks declared IDs and records only; does not classify geometry, authorize edits, or prove reconnection."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    try:
        result = check_edit_scope(read_json(args.inventory), read_json(args.plan))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"scope_record_valid": False, "input_error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["scope_record_valid"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
