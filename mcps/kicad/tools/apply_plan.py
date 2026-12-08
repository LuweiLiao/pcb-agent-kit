"""把孪生 plan 写进 KiCad 副本（不碰 AD、不碰孪生）。
用 KiCad 自带 Python：
  "C:/Program Files/KiCad/10.0/bin/python.exe" apply_plan.py board.kicad_pcb plan_moves.json plan_copper.json board_plan.kicad_pcb

1. 挪件：x_mm/y_mm（孪生坐标 = AD 原点为 0，y 向上）。
   转角：KiCad 转角 = AD 转角（146 件原位核过，差 0）。但网页导出的 ad_rot 对底面件用了“原转角 − 变化量”，
   真实应为“原转角 + 变化量”（写回会话 wb.py 第 75 行同样修正过；这里 19 个转过角的底面件逐个试过）。
2. 删掉全部非 GND 的线和孔，换成 plan 的（plan 导出不含 GND）。
3. PWR1（In1.Cu）在 AD 里是负片平面、网络 GND（Board6 PLANE1NETNAME=GND），导入时丢了：补整板 GND 铺铜。
4. 规则按用户尺寸：间距 0.127、信号 6 mil、孔 0.4/0.3。
"""
import json, sys
import pcbnew

src, moves_f, copper_f, out = sys.argv[1:5]
b = pcbnew.LoadBoard(src)
ds = b.GetDesignSettings()
org = ds.GetAuxOrigin()
MIL = 0.0254

def nm_from_mm(x, y):
    return pcbnew.VECTOR2I(int(round(org.x + x * 1e6)), int(round(org.y - y * 1e6)))

def nm_from_admil(x, y):
    return nm_from_mm((x - 4000) * MIL, (y - 2000) * MIL)

AD2KI = {"TopLayer": pcbnew.F_Cu, "MidLayer1": pcbnew.In2_Cu, "MidLayer2": pcbnew.In3_Cu,
         "MidLayer3": pcbnew.In1_Cu, "MidLayer4": pcbnew.In4_Cu, "BottomLayer": pcbnew.B_Cu}

# 1. 挪件
moves = json.load(open(moves_f, encoding="utf-8"))["moves"]
moved = rot_fixed = 0
for e in moves:
    f = b.FindFootprintByReference(e["ref"])
    side = "BOT" if f.IsFlipped() else "TOP"
    assert side == e["side"], (e["ref"], side, e["side"])
    rot0 = float(e["from_ad"][2])
    rot = e["ad_rot"]
    if side == "BOT" and abs((rot - rot0) % 360) > 1e-6:
        rot = (2 * rot0 - rot) % 360
        rot_fixed += 1
    p = nm_from_mm(e["x_mm"], e["y_mm"])
    if (p - f.GetPosition()).EuclideanNorm() > 50 or abs((f.GetOrientationDegrees() - rot) % 360) > 1e-6:
        moved += 1
    f.SetPosition(p)
    f.SetOrientationDegrees(rot)

# 2. 换铜
old = [t for t in b.GetTracks() if t.GetNetname() != "GND"]
for t in old:
    b.Remove(t)
c = json.load(open(copper_f, encoding="utf-8"))
nets = {}
def net(name):
    if name not in nets:
        n = b.FindNet(name)
        assert n is not None, name
        nets[name] = n
    return nets[name]

for t in c["tracks"]:
    tr = pcbnew.PCB_TRACK(b)
    tr.SetStart(nm_from_admil(t["x1"], t["y1"]))
    tr.SetEnd(nm_from_admil(t["x2"], t["y2"]))
    tr.SetWidth(int(round(t["width"] * MIL * 1e6)))
    tr.SetLayer(AD2KI[t["layer"]])
    tr.SetNet(net(t["net_name"]))
    b.Add(tr)
for v in c["vias"]:
    via = pcbnew.PCB_VIA(b)
    via.SetPosition(nm_from_admil(v["x"], v["y"]))
    via.SetViaType(pcbnew.VIATYPE_THROUGH)
    via.SetLayerPair(pcbnew.F_Cu, pcbnew.B_Cu)
    via.SetWidth(int(round(v["size"] * MIL * 1e6)))
    via.SetDrill(int(round(v["hole_size"] * MIL * 1e6)))
    via.SetNet(net(v["net"]))
    b.Add(via)

# 3. PWR1 GND 平面：取板框外形（SHAPE_POLY_SET.Append 不收整条链，逐点复制）
outline = pcbnew.SHAPE_POLY_SET()
assert b.GetBoardPolygonOutlines(outline, True)
z = pcbnew.ZONE(b)
z.SetLayer(pcbnew.In1_Cu)
z.SetNet(net("GND"))
z.SetZoneName("PWR1 GND plane (AD 负片平面)")
ol = outline.Outline(0)
z.Outline().NewOutline()
for i in range(ol.PointCount()):
    z.Outline().Append(ol.CPoint(i).x, ol.CPoint(i).y)
z.SetLocalClearance(int(0.2e6))
z.SetMinThickness(int(0.127e6))
z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
z.SetAssignedPriority(0)
b.Add(z)

# 4. 规则
nc = ds.m_NetSettings.GetDefaultNetclass()
nc.SetClearance(int(0.127e6)); nc.SetTrackWidth(int(6 * MIL * 1e6))
nc.SetViaDiameter(int(0.4e6)); nc.SetViaDrill(int(0.3e6))
ds.m_MinClearance = int(0.127e6)
ds.m_TrackMinWidth = int(0.1e6)
ds.m_ViasMinSize = int(0.4e6)
ds.m_MinThroughDrill = int(0.25e6)
ds.m_ViasMinAnnularWidth = int(0.05e6)
ds.m_HoleClearance = int(0.127e6)
ds.m_CopperEdgeClearance = int(0.2e6)

pcbnew.ZONE_FILLER(b).Fill(b.Zones())
b.BuildConnectivity()
pcbnew.SaveBoard(out, b)
print(f"挪件 {len(moves)} 条，实际变动 {moved}，底面转角修正 {rot_fixed}；删旧铜 {len(old)}；"
      f"新线 {len(c['tracks'])}，新孔 {len(c['vias'])}；铺铜 {len(b.Zones())}；"
      f"未连接 {b.GetConnectivity().GetUnconnectedCount(False)} → {out}")
