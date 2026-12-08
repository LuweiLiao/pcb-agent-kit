"""和 KiCad 的连接、坐标换算、建/删/挪对象、布线。只管和 KiCad 说话，不做判断。

坐标一律用板内坐标：mm，原点是板子的钻孔/辅助原点，y 向上（和 AD、tools/ 下的脚本一致）。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(HERE), "tools")
sys.path.insert(0, TOOLS)
sys.path.insert(0, os.path.join(TOOLS, "kapi"))

import route_api as ra  # noqa: E402
from google.protobuf.any_pb2 import Any  # noqa: E402
from board import board_commands_pb2 as bc  # noqa: E402
from board import board_types_pb2 as btp  # noqa: E402
from common.commands import editor_commands_pb2 as ec  # noqa: E402
from common.commands import project_commands_pb2 as pc  # noqa: E402
from common.types import base_types_pb2 as bt  # noqa: E402
from common.types import enums_pb2 as en  # noqa: E402
from google.protobuf.empty_pb2 import Empty  # noqa: E402

GUI_SOCKET = ra.GUI_SOCKET


def layer_enum(name):
    return ra.layer_enum(name)


class Board:
    """一块打开的板子。socket 为 'gui' 时连 KiCad 图形界面。"""

    def __init__(self, socket):
        self.socket = GUI_SOCKET if socket == "gui" else socket
        self.k = ra.KiCad(self.socket, client_name="kicad-pcb-mcp")
        self.k.sock.recv_timeout = 600000
        self.doc = self.k.board()
        org = self.k.call(bc.GetBoardOrigin(board=self.doc, type=bc.BOT_DRILL), bt.Vector2)
        self.cv = ra.Coords(org)

    # ---- 通用 ----
    def header(self):
        return bt.ItemHeader(document=self.doc)

    def save(self):
        self.k.call(pc.SaveDocument(document=self.doc), Empty)

    def refill(self):
        self.k.call(bc.RefillZones(board=self.doc), Empty)

    def _commit(self, fn, message):
        c = self.k.call(ec.BeginCommit(header=self.header()), ec.BeginCommitResponse)
        try:
            out = fn()
        except Exception:
            self.k.call(ec.EndCommit(id=c.id, action=ec.CMA_DROP), ec.EndCommitResponse)
            raise
        self.k.call(ec.EndCommit(id=c.id, action=ec.CMA_COMMIT, message=message), ec.EndCommitResponse)
        return out

    def _create(self, items, message):
        def fn():
            anys = []
            for it in items:
                a = Any()
                a.Pack(it)
                anys.append(a)
            r = self.k.call(ec.CreateItems(header=self.header(), items=anys), ec.CreateItemsResponse)
            bad = [i for i, s in enumerate(r.created_items) if s.status.code != ec.ISC_OK]
            if bad:
                raise RuntimeError(f"有 {len(bad)} 个对象没建成：{[str(r.created_items[i].status) for i in bad]}")
            return [s.item for s in r.created_items]
        return self._commit(fn, message)

    # ---- 孔 ----
    def make_via(self, net, at, diameter, drill):
        v = btp.Via()
        self.cv.to_ki(at, v.position)
        v.type = btp.VT_THROUGH
        v.net.name = net
        ps = v.pad_stack
        ps.type = btp.PST_NORMAL
        ps.layers.extend([btp.BL_F_Cu, btp.BL_B_Cu])
        ps.drill.diameter.x_nm = ps.drill.diameter.y_nm = int(round(drill * 1e6))
        L = ps.copper_layers.add()
        L.layer = btp.BL_F_Cu
        L.shape = btp.PSS_CIRCLE
        L.size.x_nm = L.size.y_nm = int(round(diameter * 1e6))
        return v

    def add_vias(self, vias, message="agent: 打孔"):
        """vias: [{"net", "at": [x, y], "diameter", "drill"}]
        建成自由孔（KiCad 里的 free via）：普通孔提交时 KiCad 会按连通把它并进碰到的铜的网
        （落在还没让开的铺铜里常变成 GND）；自由孔的网不会被改，压到别的铜由 DRC 报出来。"""
        vs = []
        for v in vias:
            via = self.make_via(v["net"], v["at"], v["diameter"], v["drill"])
            via.is_free = True
            vs.append(via)
        return self._create(vs, message)

    def nets_of(self):
        """{id: 网名}，全板的线和孔"""
        return {r[0]: r[2] for r in self.tracks_and_vias()}

    def restore_nets(self, want, message="agent: 恢复网名"):
        """want: {id: 网名}，把这些线、孔的网改回去"""
        upd = []
        for it in self.items([en.KOT_PCB_TRACE, en.KOT_PCB_VIA, en.KOT_PCB_ARC]):
            for cls in (btp.Via, btp.Track, btp.Arc):
                if it.Is(cls.DESCRIPTOR):
                    x = cls()
                    it.Unpack(x)
                    if x.id.value in want:
                        x.net.name = want[x.id.value]
                        upd.append(x)
        if not upd:
            return 0

        def fn():
            anys = []
            for x in upd:
                a = Any()
                a.Pack(x)
                anys.append(a)
            self.k.call(ec.UpdateItems(header=self.header(), items=anys), ec.UpdateItemsResponse)
            return len(upd)
        return self._commit(fn, message)

    # ---- 铜皮 ----
    def add_zone(self, net, layer, outline, priority=0, name="", message="agent: 画铜皮"):
        z = btp.Zone()
        z.type = btp.ZT_COPPER
        z.layers.append(layer_enum(layer))
        z.name = name
        z.copper_settings.net.name = net
        z.priority = priority
        poly = z.outline.polygons.add()
        for p in outline:
            n = poly.outline.nodes.add()
            self.cv.to_ki(p, n.point)
        poly.outline.closed = True
        return self._create([z], message)

    # ---- 删除 ----
    def delete(self, ids, message="agent: 删除"):
        def fn():
            r = self.k.call(ec.DeleteItems(header=self.header(), item_ids=[bt.KIID(value=i) for i in ids]),
                            ec.DeleteItemsResponse)
            return len(r.deleted_items)
        return self._commit(fn, message)

    def items(self, types):
        rsp = self.k.call(ec.GetItems(header=self.header(), types=types), ec.GetItemsResponse)
        return rsp.items

    def tracks_and_vias(self, net=None):
        """[(id, kind, net, layer/层对, 起点, 终点, 宽或外径)]，板内坐标"""
        out = []
        for it in self.items([en.KOT_PCB_TRACE, en.KOT_PCB_ARC, en.KOT_PCB_VIA]):
            if it.Is(btp.Via.DESCRIPTOR):
                v = btp.Via()
                it.Unpack(v)
                if net and v.net.name != net:
                    continue
                p = self.cv.to_twin(v.position)
                out.append((v.id.value, "via", v.net.name, "通孔", p, p,
                            v.pad_stack.copper_layers[0].size.x_nm / 1e6 if v.pad_stack.copper_layers else 0))
            elif it.Is(btp.Track.DESCRIPTOR):
                t = btp.Track()
                it.Unpack(t)
                if net and t.net.name != net:
                    continue
                out.append((t.id.value, "track", t.net.name, ra.layer_name(t.layer), self.cv.to_twin(t.start),
                            self.cv.to_twin(t.end), t.width.value_nm / 1e6))
        return out

    # ---- 布线（RouteTracks） ----
    def route(self, plan, dry_run):
        """plan 格式见 tools/route_api.py 开头；返回每根的结果列表"""
        req = ra.build_request(plan, self.doc, self.cv, dry_run)
        rsp = self.k.call(req, bc.RouteTracksResponse)
        out = ra.report(plan, rsp, self.cv)

        def conv(m):
            x, y = float(m.group(1)), float(m.group(2))
            return f"({(x * 1e6 - self.cv.ox) / 1e6:.3f}, {-(y * 1e6 - self.cv.oy) / 1e6:.3f}) mm（板内坐标）"
        for r in out:
            if r.get("failure"):
                r["failure"] = re.sub(r"\(\s*([-\d.]+),\s*([-\d.]+)\s*\)\s*mm", conv, r["failure"])
        return out

    # ---- 碎线 ----
    def fragments(self, tol_nm=10000):
        """长度小于 tol_nm 的线段 id"""
        bad = []
        for it in self.items([en.KOT_PCB_TRACE]):
            t = btp.Track()
            it.Unpack(t)
            dx, dy = t.end.x_nm - t.start.x_nm, t.end.y_nm - t.start.y_nm
            if dx * dx + dy * dy < tol_nm * tol_nm:
                bad.append(t.id.value)
        return bad

    def heal(self, tol_nm=10000, box=None):
        """同网、同层（或接到孔）相距 < tol_nm 但没对上的线头，挪到对方位置。返回改了几根。
        往孔上、往线头多的点上靠，避免两头互相靠。"""
        tracks, vias = [], []
        for it in self.items([en.KOT_PCB_TRACE, en.KOT_PCB_VIA]):
            if it.Is(btp.Via.DESCRIPTOR):
                v = btp.Via()
                it.Unpack(v)
                vias.append(v)
            elif it.Is(btp.Track.DESCRIPTOR):
                t = btp.Track()
                it.Unpack(t)
                tracks.append(t)
        anch = {}
        for v in vias:
            anch.setdefault((v.net.name, "V"), []).append((v.position.x_nm, v.position.y_nm))
        for t in tracks:
            for p in (t.start, t.end):
                anch.setdefault((t.net.name, t.layer), []).append((p.x_nm, p.y_nm))
        fix = []

        def inb(pt):
            if box is None:
                return True
            x, y = self.cv.to_twin(pt)
            return box[0] <= x <= box[1] and box[2] <= y <= box[3]
        for t in tracks:
            ch = False
            for pt in (t.start, t.end):
                if not inb(pt):
                    continue
                p = (pt.x_nm, pt.y_nm)
                vs = anch.get((t.net.name, "V"), [])
                cands = vs + anch.get((t.net.name, t.layer), [])
                best = None
                for q in cands:
                    d2 = (q[0] - p[0]) ** 2 + (q[1] - p[1]) ** 2
                    if 0 < d2 < tol_nm ** 2 and (best is None or d2 < best[0]):
                        best = (d2, q)
                if best:
                    exact = sum(1 for q in cands if q == p)
                    target = sum(1 for q in cands if q == best[1])
                    if best[1] in vs or target > exact or (target == exact and best[1] < p):
                        pt.x_nm, pt.y_nm = best[1]
                        ch = True
            if ch:
                fix.append(t)
        if not fix:
            return []

        def fn():
            anys = []
            for t in fix:
                a = Any()
                a.Pack(t)
                anys.append(a)
            self.k.call(ec.UpdateItems(header=self.header(), items=anys), ec.UpdateItemsResponse)
            return sorted({t.net.name for t in fix})
        return self._commit(fn, "agent: 对齐线头")
