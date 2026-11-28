#!/usr/bin/env python3
"""Measure what a hand edit changed: compare two placement snapshots (same format as
check_placement.py). Never writes or connects to EDA.

Usage: python measure_edit.py before.json after.json [--refs R1,R2] [--ignore-net GND]

For each moved/rotated component, lists every netted pad's nearest same-net pad on another
component, before and after: distance and dx/dy. Use it to turn the edit into rules
(e.g. "pads now face each other, dy = 0"), not to copy coordinates.
"""
import argparse
import json
import math
import sys


def load(path):
    with open(path, encoding="utf-8") as f:
        s = json.load(f)
    if s.get("unit") != "mm":
        raise SystemExit("snapshot unit must be mm")
    return s


def nearest(snap, ref, ignore):
    by = {}
    for p in snap["pads"]:
        if p.get("net"):
            by.setdefault(p["net"], []).append(p)
    out = {}
    for p in snap["pads"]:
        if p["ref"] != ref or not p.get("net") or p["net"] in ignore:
            continue
        others = [q for q in by[p["net"]] if q["ref"] != ref]
        if not others:
            continue
        q = min(others, key=lambda q: math.dist((p["x"], p["y"]), (q["x"], q["y"])))
        dx, dy = q["x"] - p["x"], q["y"] - p["y"]
        out[str(p["name"])] = dict(net=p["net"], to=f"{q['ref']}.{q['name']}", d=round(math.hypot(dx, dy), 3),
                                   dx=round(dx, 3), dy=round(dy, 3))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("before"); ap.add_argument("after")
    ap.add_argument("--refs", default="")
    ap.add_argument("--ignore-net", action="append", default=[])
    a = ap.parse_args()
    A, B = load(a.before), load(a.after)
    ignore = set(a.ignore_net)
    refs = [r for r in a.refs.split(",") if r] or sorted(
        r for r in set(A["components"]) & set(B["components"])
        if any(abs(A["components"][r][k] - B["components"][r][k]) > 1e-3 for k in ("x", "y"))
        or round(A["components"][r]["rot"]) % 360 != round(B["components"][r]["rot"]) % 360
        or A["components"][r].get("side") != B["components"][r].get("side"))
    for r in refs:
        ca, cb = A["components"][r], B["components"][r]
        print(f"{r}: ({ca['x']:.3f},{ca['y']:.3f}) rot {ca['rot']:g} -> ({cb['x']:.3f},{cb['y']:.3f}) rot {cb['rot']:g}")
        na, nb = nearest(A, r, ignore), nearest(B, r, ignore)
        for pin in sorted(set(na) | set(nb)):
            x, y = na.get(pin), nb.get(pin)
            fmt = lambda m: f"{m['to']} {m['d']:.2f} (dx {m['dx']:+.2f}, dy {m['dy']:+.2f})" if m else "-"
            print(f"   {pin} {(y or x)['net']}: {fmt(x)}  ->  {fmt(y)}")
    if not refs:
        print("no component moved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
