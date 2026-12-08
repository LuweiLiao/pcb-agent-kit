"""Offline PcbDoc reader (Altium binary OLE). Units: mm, board coordinates as stored.

Record layouts follow KiCad's Altium importer (altium_parser_pcb.cpp).
Internal unit is 1/10000 mil.
"""
import struct, olefile

U = 0.0254 / 10000          # internal unit -> mm
NONE16 = 0xFFFF


def _mil_mm(s):
    s = s.strip()
    if s.endswith("mil"):
        return float(s[:-3]) * 0.0254
    if s.endswith("mm"):
        return float(s[:-2])
    return float(s) * 0.0254


def text_records(data):
    out, i = [], 0
    while i + 4 <= len(data):
        n = int.from_bytes(data[i:i + 4], "little")
        i += 4
        if n <= 0 or i + n > len(data):
            break
        rec = data[i:i + n].rstrip(b"\x00").decode("latin-1", "replace")
        i += n
        d = {}
        for kv in rec.split("|"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                d[k.upper()] = v
        out.append(d)
    return out


class _R:
    def __init__(self, b):
        self.b, self.i = b, 0

    def u8(self):
        v = self.b[self.i]; self.i += 1; return v

    def u16(self):
        v = struct.unpack_from("<H", self.b, self.i)[0]; self.i += 2; return v

    def i32(self):
        v = struct.unpack_from("<i", self.b, self.i)[0]; self.i += 4; return v

    def u32(self):
        v = struct.unpack_from("<I", self.b, self.i)[0]; self.i += 4; return v

    def f64(self):
        v = struct.unpack_from("<d", self.b, self.i)[0]; self.i += 8; return v

    def skip(self, n):
        self.i += n

    def done(self):
        return self.i >= len(self.b)


def _pads(b):
    r, out = _R(b), []
    while not r.done():
        if r.u8() != 2:
            raise ValueError("pad record type")
        n = r.u32(); e = r.i + n
        name = r.b[r.i + 1:r.i + 1 + r.b[r.i]].decode("latin-1"); r.i = e
        for _ in range(3):
            n = r.u32(); r.skip(n)
        n = r.u32(); e = r.i + n
        layer = r.u8(); r.skip(2)
        net = r.u16(); r.skip(2)
        comp = r.u16(); r.skip(4)
        x, y = r.i32() * U, r.i32() * U
        tw, th = r.i32() * U, r.i32() * U
        r.skip(16)                       # mid / bottom size
        hole = r.i32() * U
        shape = r.u8(); r.skip(2)
        rot = r.f64()
        r.i = e
        n = r.u32(); r.skip(n)           # size-and-shape subrecord (may be 0)
        out.append(dict(name=name, layer=layer, net=net, comp=comp, x=x, y=y,
                        w=tw, h=th, hole=hole, shape=shape, rot=rot))
    return out


def _tracks(b):
    r, out = _R(b), []
    while not r.done():
        if r.u8() != 4:
            raise ValueError("track record type")
        n = r.u32(); e = r.i + n
        layer = r.u8(); r.skip(2)
        net = r.u16(); poly = r.u16(); comp = r.u16(); r.skip(4)
        x1, y1, x2, y2 = (r.i32() * U for _ in range(4))
        w = r.i32() * U
        r.i = e
        out.append(dict(layer=layer, net=net, poly=poly, comp=comp,
                        x1=x1, y1=y1, x2=x2, y2=y2, w=w))
    return out


def _vias(b):
    r, out = _R(b), []
    while not r.done():
        if r.u8() != 3:
            raise ValueError("via record type")
        n = r.u32(); e = r.i + n
        r.skip(3)
        net = r.u16(); r.skip(8)
        x, y = r.i32() * U, r.i32() * U
        dia, hole = r.i32() * U, r.i32() * U
        l1, l2 = r.u8(), r.u8()
        r.i = e
        out.append(dict(net=net, x=x, y=y, dia=dia, hole=hole, l1=l1, l2=l2))
    return out


def _arcs(b):
    r, out = _R(b), []
    while not r.done():
        if r.u8() != 1:
            raise ValueError("arc record type")
        n = r.u32(); e = r.i + n
        layer = r.u8(); r.skip(2)
        net = r.u16(); poly = r.u16(); comp = r.u16(); r.skip(4)
        cx, cy = r.i32() * U, r.i32() * U
        rad = r.i32() * U
        sa, ea = r.f64(), r.f64()
        w = r.i32() * U
        r.i = e
        out.append(dict(layer=layer, net=net, poly=poly, comp=comp,
                        cx=cx, cy=cy, r=rad, sa=sa, ea=ea, w=w))
    return out


def read(path):
    ole = olefile.OleFileIO(path)
    get = lambda s: ole.openstream(s + "/Data").read() if ole.exists(s + "/Data") else b""
    comps = []
    for c in text_records(get("Components6")):
        comps.append(dict(
            ref=c.get("SOURCEDESIGNATOR", ""), fp=c.get("PATTERN", ""),
            x=_mil_mm(c.get("X", "0")), y=_mil_mm(c.get("Y", "0")),
            rot=float(c.get("ROTATION", "0")), side="bottom" if c.get("LAYER") == "BOTTOM" else "top",
            comment=c.get("COMMENT", ""), lib=c.get("SOURCELIBREFERENCE", "")))
    nets = [n.get("NAME", "") for n in text_records(get("Nets6"))]
    pads = _pads(get("Pads6"))
    tracks = _tracks(get("Tracks6"))
    vias = _vias(get("Vias6"))
    arcs = _arcs(get("Arcs6"))
    netname = lambda i: nets[i] if i != NONE16 and i < len(nets) else None
    for p in pads:
        p["net"] = netname(p["net"])
        p["ref"] = comps[p["comp"]]["ref"] if p["comp"] != NONE16 and p["comp"] < len(comps) else None
    for t in tracks:
        t["net"] = netname(t["net"])
    for v in vias:
        v["net"] = netname(v["net"])
    for a in arcs:
        a["net"] = netname(a["net"])
    ole.close()
    return dict(components=comps, nets=nets, pads=pads, tracks=tracks, vias=vias, arcs=arcs)


if __name__ == "__main__":
    import sys, collections
    d = read(sys.argv[1])
    print({k: len(v) for k, v in d.items()})
    ref = sys.argv[2] if len(sys.argv) > 2 else d["components"][0]["ref"]
    c = next(c for c in d["components"] if c["ref"] == ref)
    print(c)
    for p in d["pads"]:
        if p["ref"] == ref:
            print(" pad", p["name"], p["net"], round(p["x"], 3), round(p["y"], 3), round(p["w"], 3), round(p["h"], 3))
    print("track widths mm", collections.Counter(round(t["w"], 4) for t in d["tracks"] if t["net"]).most_common(6))
    print("via dia/hole mm", collections.Counter((round(v["dia"], 3), round(v["hole"], 3)) for v in d["vias"]).most_common(4))
