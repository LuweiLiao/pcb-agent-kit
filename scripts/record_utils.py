"""Read-only helpers for supplied PCB review records; no EDA integration."""
import hashlib
import json
from pathlib import Path

KINDS = {"track", "arc", "via", "pad", "branch"}


def read_json(path):
    def reject_constant(value):
        raise ValueError(f"Non-finite JSON number: {value}")
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(Path(path).read_text(encoding="utf-8-sig"),
                      parse_constant=reject_constant, object_pairs_hook=unique_keys)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def strings(value, name, allow_empty=False):
    require(isinstance(value, list), f"{name}: expected an array")
    require((allow_empty or bool(value)) and all(nonempty(v) for v in value),
            f"{name}: expected nonempty strings")
    require(len(value) == len(set(value)), f"{name}: duplicates")
    return set(value)


def object_digest(obj):
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_inventory(data):
    require(isinstance(data, dict) and data.get("schema_version") == 1,
            "inventory: schema_version must be 1")
    for key in ("project", "document", "snapshot"):
        require(nonempty(data.get(key)), f"inventory: missing {key}")
    require(isinstance(data.get("nets"), list) and data["nets"],
            "inventory: nets must be a nonempty array")
    nets, ids = {}, set()
    for net in data["nets"]:
        require(isinstance(net, dict), "inventory: invalid net record")
        name = net.get("name")
        require(nonempty(name) and name not in nets, "inventory: invalid or duplicate net")
        require(isinstance(net.get("objects"), list), f"{name}: objects must be an array")
        # Empty copper/pad inventory is allowed for an explicitly unimplemented net.
        require(bool(net["objects"]) or nonempty(net.get("empty_reason")),
                f"{name}: empty objects require empty_reason")
        objects = {}
        for obj in net["objects"]:
            require(isinstance(obj, dict), f"{name}: invalid object")
            oid = obj.get("id")
            require(nonempty(oid) and oid not in ids, "inventory: invalid or duplicate object ID")
            require(obj.get("kind") in KINDS, f"{oid}: unsupported object kind")
            strings(obj.get("layers"), f"{oid}.layers")
            require(isinstance(obj.get("geometry"), dict) and obj["geometry"],
                    f"{oid}: geometry must be a nonempty object")
            ids.add(oid)
            objects[oid] = obj
        nets[name] = objects
    return nets


def match_identity(inventory, record):
    require(isinstance(record, dict) and record.get("schema_version") == 1,
            "record: schema_version must be 1")
    for key in ("project", "document", "snapshot"):
        require(record.get(key) == inventory[key], f"record: {key} differs from inventory")
