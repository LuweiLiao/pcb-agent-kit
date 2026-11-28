#!/usr/bin/env python3
"""Check a placement snapshot against a module rule sheet. Never writes or connects to EDA.

Usage: python check_placement.py snapshot.json rules.json [--json out.json]

snapshot.json (from the current saved/reloaded design, any EDA):
  {"unit": "mm",
   "components": {"R1": {"x": 0, "y": 0, "rot": 90, "side": "top"}, ...},
   "pads": [{"ref": "R1", "name": "1", "net": "SIG", "x": 0, "y": 0.5,
             "layer": "top", "w": 0.3, "h": 0.3}, ...]}
  Pad "layer" is the copper layer name ("all" or absent: through-hole, on every layer);
  "w"/"h" are the copper box as placed (absent: the centre point only).

rules.json:
  {"schema_version": 1, "unit": "mm", "module": "...",
   "rules": [{"id": "...", "type": "max_distance|facing|row|rotation|order",
              "why": "source of the rule", ...type fields...}]}

Endpoints are "REF.PAD" (pad centre) or "REF" (component origin). When a pad name occurs
more than once on a component, the pad nearest the other endpoint is used.

Types:
  max_distance  a, b, max                       centre distance <= max
  facing        a, b, max_gap, max_offset=0.05  on one horizontal or vertical line:
                                                offset across <= max_offset, gap along <= max_gap
  row           parts, axis ("x": same y, "y": same x), max_offset=0.05, same_rotation=true
  rotation      parts, allowed [deg, ...]
  order         parts, axis ("x"|"y"), direction ("+"|"-")  strictly increasing/decreasing
  keepout       rect [x1,y1,x2,y2], margin=0, allow_nets [..], layer  no pad of another net on
                                                that layer overlaps the rect grown by margin
                                                (a routing corridor)
  clear_path    a, b, clearance=0.5, end_skip=0.6, layer  no pad of a net other than a's, on
                                                that layer (default: a's layer), within clearance
                                                of the straight a-b segment, ignoring the first/
                                                last end_skip of it (pin neighbours); end_skip
                                                shrinks to a quarter of the length on short paths

Exit code 0: all rules pass; 1: input error; 2: at least one rule fails.
Only pads are obstacles, as boxes: existing tracks, vias, copper areas and non-rectangular pad
shapes are not modelled, so keepout/clear_path are a coarse screen, not proof that a corridor is routable.
Passing rules do not prove a good layout: routing, return paths and assembly are checked separately.
"""
import argparse
import json
import math
import sys


class InputError(Exception):
    pass


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Board:
    def __init__(self, snap):
        if snap.get("unit") != "mm":
            raise InputError("snapshot unit must be mm")
        self.comps = snap.get("components") or {}
        self.pads = {}
        self.all_pads = snap.get("pads") or []
        for p in self.all_pads:
            self.pads.setdefault((p["ref"], str(p["name"])), []).append(p)

    def comp(self, ref):
        if ref not in self.comps:
            raise InputError(f"component {ref} not in snapshot")
        return self.comps[ref]

    def points(self, end):
        if "." in end:
            ref, name = end.split(".", 1)
            self.comp(ref)
            ps = self.pads.get((ref, name))
            if not ps:
                raise InputError(f"pad {end} not in snapshot")
            return [(p["x"], p["y"]) for p in ps]
        c = self.comp(end)
        return [(c["x"], c["y"])]

    def pair(self, a, b):
        pa, pb = self.points(a), self.points(b)
        return min(((p, q) for p in pa for q in pb), key=lambda t: math.dist(*t))


def r3(v):
    return round(v, 3)


def on_layer(pad, layer):
    """A pad with no layer or layer "all" (through-hole) is on every layer."""
    return not layer or pad.get("layer") in (None, "all", layer)


def pad_rect(pad):
    """Axis-aligned copper box of a pad as placed; a centre point when w/h are not given."""
    hw, hh = pad.get("w", 0) / 2, pad.get("h", 0) / 2
    return (pad["x"] - hw, pad["y"] - hh, pad["x"] + hw, pad["y"] + hh)


def rects_overlap(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def point_rect_dist(pt, r):
    dx = max(r[0] - pt[0], 0, pt[0] - r[2])
    dy = max(r[1] - pt[1], 0, pt[1] - r[3])
    return math.hypot(dx, dy)


def point_seg_dist(pt, a, b):
    L2 = (b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2
    s = 0 if L2 == 0 else max(0, min(1, ((pt[0] - a[0]) * (b[0] - a[0]) + (pt[1] - a[1]) * (b[1] - a[1])) / L2))
    return math.dist(pt, (a[0] + s * (b[0] - a[0]), a[1] + s * (b[1] - a[1])))


def seg_rect_dist(a, b, r):
    """Distance from segment a-b to rectangle r; 0 when they touch or cross."""
    def cross(p, q, s, t):
        d = lambda u, v, w: (v[0] - u[0]) * (w[1] - u[1]) - (v[1] - u[1]) * (w[0] - u[0])
        return d(p, q, s) * d(p, q, t) <= 0 and d(s, t, p) * d(s, t, q) <= 0
    if point_rect_dist(a, r) == 0 or point_rect_dist(b, r) == 0:
        return 0.0
    corners = [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]
    if any(cross(a, b, corners[i], corners[(i + 1) % 4]) for i in range(4)):
        return 0.0
    return min([point_rect_dist(a, r), point_rect_dist(b, r)] +
               [point_seg_dist(c, a, b) for c in corners])


def check(board, rule):
    t = rule.get("type")
    if t == "max_distance":
        p, q = board.pair(rule["a"], rule["b"])
        d = math.dist(p, q)
        return d <= rule["max"] + 1e-9, dict(distance=r3(d), max=rule["max"], over=r3(max(0, d - rule["max"])))
    if t == "facing":
        p, q = board.pair(rule["a"], rule["b"])
        dx, dy = q[0] - p[0], q[1] - p[1]
        gap, off = (abs(dx), abs(dy)) if abs(dx) >= abs(dy) else (abs(dy), abs(dx))
        mo = rule.get("max_offset", 0.05)
        ok = off <= mo + 1e-9 and gap <= rule["max_gap"] + 1e-9
        return ok, dict(gap=r3(gap), max_gap=rule["max_gap"], offset=r3(off), max_offset=mo,
                        axis="x" if abs(dx) >= abs(dy) else "y")
    if t == "row":
        parts = rule["parts"]
        k = 1 if rule["axis"] == "x" else 0
        vals = [(board.points(r)[0], r) for r in parts]
        cs = [v[0][k] for v in vals]
        spread = max(cs) - min(cs)
        mo = rule.get("max_offset", 0.05)
        rots = {r: board.comp(r.split(".")[0])["rot"] % 360 for r in parts}
        same = len({round(v) for v in rots.values()}) == 1 or not rule.get("same_rotation", True)
        return spread <= mo + 1e-9 and same, dict(spread=r3(spread), max_offset=mo, rotations=rots)
    if t == "rotation":
        allowed = {a % 360 for a in rule["allowed"]}
        rots = {r: board.comp(r)["rot"] % 360 for r in rule["parts"]}
        bad = {r: v for r, v in rots.items() if round(v) % 360 not in allowed}
        return not bad, dict(allowed=sorted(allowed), wrong=bad)
    if t == "order":
        k = 0 if rule["axis"] == "x" else 1
        cs = [board.points(r)[0][k] for r in rule["parts"]]
        sgn = 1 if rule.get("direction", "+") == "+" else -1
        ok = all(sgn * (b - a) > 0 for a, b in zip(cs, cs[1:]))
        return ok, dict(coords=dict(zip(rule["parts"], map(r3, cs))))
    if t == "keepout":
        x1, y1, x2, y2 = rule["rect"]
        m = rule.get("margin", 0.0)
        box = (min(x1, x2) - m, min(y1, y2) - m, max(x1, x2) + m, max(y1, y2) + m)
        allow = set(rule.get("allow_nets") or [])
        layer = rule.get("layer")
        hits = sorted(f"{p['ref']}.{p['name']}" for p in board.all_pads
                      if p.get("net") not in allow and on_layer(p, layer)
                      and rects_overlap(pad_rect(p), box))
        return not hits, dict(intruders=hits, layer=layer or "all")
    if t == "clear_path":
        p, q = board.pair(rule["a"], rule["b"])
        pa = board.pads[tuple(rule["a"].split(".", 1))][0]
        net = pa.get("net")
        layer = rule.get("layer") or (pa.get("layer") if pa.get("layer") not in (None, "all") else None)
        cl = rule.get("clearance", 0.5)
        L = math.dist(p, q)
        # A path no longer than two end zones is still checked: the end zones shrink to a
        # quarter of its length each instead of skipping the whole path.
        skip = rule.get("end_skip", 0.6)
        if L <= 2 * skip:
            skip = L / 4
        hits = []
        if L > 0:
            ux, uy = (q[0] - p[0]) / L, (q[1] - p[1]) / L
            for o in board.all_pads:
                if (net and o.get("net") == net) or not on_layer(o, layer):
                    continue
                s_ = (o["x"] - p[0]) * ux + (o["y"] - p[1]) * uy
                if s_ < skip or s_ > L - skip:
                    continue
                if seg_rect_dist(p, q, pad_rect(o)) < cl:
                    hits.append(f"{o['ref']}.{o['name']}")
        return not hits, dict(length=r3(L), end_skip=r3(skip), layer=layer or "all",
                              blockers=sorted(hits))
    raise InputError(f"unknown rule type {t!r}")


def run(snap, rules):
    if rules.get("schema_version") != 1 or rules.get("unit") != "mm":
        raise InputError("rules need schema_version 1 and unit mm")
    board = Board(snap)
    out, ids = [], set()
    for rule in rules.get("rules") or []:
        rid = rule.get("id")
        if not rid or rid in ids:
            raise InputError(f"rule id missing or repeated: {rid!r}")
        ids.add(rid)
        ok, detail = check(board, rule)
        out.append(dict(id=rid, type=rule["type"], ok=ok, why=rule.get("why", ""), **detail))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot"); ap.add_argument("rules"); ap.add_argument("--json")
    a = ap.parse_args()
    try:
        res = run(load(a.snapshot), load(a.rules))
    except (InputError, KeyError, ValueError, OSError) as e:
        print(f"input error: {e}", file=sys.stderr)
        return 1
    for r in res:
        extra = {k: v for k, v in r.items() if k not in ("id", "type", "ok", "why")}
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['id']}  {json.dumps(extra, ensure_ascii=False)}")
    bad = sum(not r["ok"] for r in res)
    print(f"{len(res) - bad}/{len(res)} rules pass")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    return 2 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
