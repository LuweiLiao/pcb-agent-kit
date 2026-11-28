#!/usr/bin/env python3
"""Compare a netlist against its baseline. Read-only; never connects to EDA.

Usage: python diff_netlist.py base.csv new.csv [--json out.json]

Each CSV has a header row with a component column (component|designator|ref|refdes), a pin
column (pin|pin_number|pad) and a net column (net|net_name); other columns are ignored.
A pin with an empty net is treated as unconnected.

Reports: renamed nets (same pin set, different name; their pins are not listed again),
pins added, pins removed, and pins whose net changed (merges and splits show up here).
Exit code 0: no electrical difference; 1: input error; 2: differences found.
A difference is not an error by itself: match each one to a recorded change.
"""
import argparse
import csv
import json
import sys

COLS = {"component": ("component", "designator", "ref", "refdes"),
        "pin": ("pin", "pin_number", "pad"),
        "net": ("net", "net_name")}


class InputError(Exception):
    pass


def load(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        raise InputError(f"{path}: empty file")
    head = [h.strip().lower() for h in rows[0]]
    idx = {}
    for key, names in COLS.items():
        hit = [i for i, h in enumerate(head) if h in names]
        if not hit:
            raise InputError(f"{path}: no {key} column in header {rows[0]}")
        idx[key] = hit[0]
    pins = {}
    for n, r in enumerate(rows[1:], 2):
        if not any(c.strip() for c in r):
            continue
        comp, pin = r[idx["component"]].strip(), r[idx["pin"]].strip()
        net = r[idx["net"]].strip() if idx["net"] < len(r) else ""
        if not comp or not pin:
            raise InputError(f"{path}:{n}: empty component or pin")
        key = f"{comp}.{pin}"
        if key in pins and pins[key] != net:
            raise InputError(f"{path}:{n}: {key} listed on two nets ({pins[key]}, {net})")
        pins[key] = net
    return pins


def by_net(pins):
    nets = {}
    for p, n in pins.items():
        if n:
            nets.setdefault(n, set()).add(p)
    return nets


def diff(base, new):
    bn, nn = by_net(base), by_net(new)
    # A base net whose name is gone, and whose remaining pins all sit on one new name that no
    # base net had and no other base net moved to, counts as renamed (pins it gained or lost
    # are still listed as added/removed/changed).
    target = {}
    for name, members in bn.items():
        if name in nn:
            continue
        to = {new[p] for p in members if new.get(p)}
        if len(to) == 1 and next(iter(to)) not in bn:
            target[name] = next(iter(to))
    claims = {}
    for t in target.values():
        claims[t] = claims.get(t, 0) + 1
    renamed = {a: b for a, b in target.items() if claims[b] == 1}
    mapped = lambda n: renamed.get(n, n)
    added = sorted(p for p in new if p not in base)
    removed = sorted(p for p in base if p not in new)
    changed = sorted((p, base[p], new[p]) for p in base
                     if p in new and mapped(base[p]) != new[p])
    return {"renamed": [{"from": a, "to": b} for a, b in sorted(renamed.items())],
            "added": [{"pin": p, "net": new[p]} for p in added],
            "removed": [{"pin": p, "net": base[p]} for p in removed],
            "changed": [{"pin": p, "from": a, "to": b} for p, a, b in changed],
            "base_pins": len(base), "new_pins": len(new),
            "base_nets": len(bn), "new_nets": len(nn)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("base")
    ap.add_argument("new")
    ap.add_argument("--json")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        res = diff(load(a.base), load(a.new))
    except (InputError, OSError) as e:
        print(f"input error: {e}", file=sys.stderr)
        return 1
    print(f"pins {res['base_pins']} -> {res['new_pins']}, nets {res['base_nets']} -> {res['new_nets']}")
    for r in res["renamed"]:
        print(f"RENAMED {r['from']} -> {r['to']}")
    for r in res["added"]:
        print(f"ADDED   {r['pin']} on {r['net'] or '(unconnected)'}")
    for r in res["removed"]:
        print(f"REMOVED {r['pin']} was on {r['net'] or '(unconnected)'}")
    for r in res["changed"]:
        print(f"CHANGED {r['pin']}: {r['from'] or '(unconnected)'} -> {r['to'] or '(unconnected)'}")
    differs = any(res[k] for k in ("renamed", "added", "removed", "changed"))
    print("differences found" if differs else "no electrical difference")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return 2 if differs else 0


if __name__ == "__main__":
    sys.exit(main())
