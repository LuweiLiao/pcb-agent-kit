"""修 AD 导入的 region 焊盘：AD 里 UDFN 这类封装的引脚铜是 region，导入后变成
“没脚号的自定义焊盘（真实铜）+ 有脚号的 0.06 mm 小占位焊盘”。KiCad 不认同一封装里
两个焊盘重叠为连通，所以永远留一根飞线，按脚号找焊盘也找到占位那个。

做法：没脚号的自定义焊盘，如果包住同网的一个有脚号小焊盘，就继承那个脚号，删掉小焊盘。
用 KiCad 自带 python（板子须为 10.0 格式，自编版保存的先 kicad-cli pcb downgrade）：
  fix_udfn.py in.kicad_pcb out.kicad_pcb [--dry-run]
"""
import sys
import pcbnew

src, out = sys.argv[1], sys.argv[2]
dry = "--dry-run" in sys.argv
b = pcbnew.LoadBoard(src)
fixed = []
todo = []  # 先收集再改：边遍历边删焊盘会让 SWIG 的迭代器失效
for fp in list(b.GetFootprints()):
    pads = [p for p in fp.Pads()]
    cu = lambda p: list(p.GetLayerSet().CuStack())[0]  # 底面件 GetPrincipalLayer 仍返回 F.Cu，不能用
    regions = [p for p in pads if p.GetNumber() == "" and p.GetShape(cu(p)) == pcbnew.PAD_SHAPE_CUSTOM]
    if not regions:
        continue
    for rp in regions:
        L = cu(rp)
        poly = rp.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE)
        hits = [p for p in pads if p is not rp and p.GetNumber() != "" and p.GetNetname() == rp.GetNetname()
                and p.IsOnLayer(L) and poly.Collide(p.GetPosition(), int(0.05e6))  # 小焊盘常落在铜边上
                and max(p.GetSize(L).x, p.GetSize(L).y) < 0.2e6]
        if len(hits) != 1:
            print(f"跳过 {fp.GetReference()} 无脚号焊盘 {rp.GetNetname()}：命中 {len(hits)} 个小焊盘")
            continue
        small = hits[0]
        fixed.append((fp.GetReference(), small.GetNumber(), rp.GetNetname()))
        todo.append((fp, rp, small))
if not dry:
    for fp, rp, small in todo:
        rp.SetNumber(small.GetNumber())
        fp.Remove(small)
for f in fixed:
    print("修", *f)
print(f"共 {len(fixed)} 个引脚，涉及 {len(set(f[0] for f in fixed))} 颗器件")
if not dry:
    b.BuildConnectivity()
    pcbnew.SaveBoard(out, b)
    print("未连接", b.GetConnectivity().GetUnconnectedCount(False), "→", out)
