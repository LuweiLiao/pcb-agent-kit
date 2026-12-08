#!/bin/sh
# 出制造文件：fab.sh 板子.kicad_pcb 输出目录
# 板子先复制到输出目录（带同名 .kicad_pro/.kicad_dru），不碰原板，也不和正在跑的 api-server 抢锁。
# 出：Gerber（铜、阻焊、丝印、锡膏、板框）、钻孔（Excellon，PTH/NPTH 分开）+ 钻孔图、坐标文件（正反面）、
#     BOM（csv）、IPC-D-356 网表、叠层报告、统计、各铜层 PNG（给人和 agent 逐层看）、DRC 报告。
set -e
SRC=$1; OUT=$2
[ -f "$SRC" ] && [ -n "$OUT" ] || { echo "用法：fab.sh 板子.kicad_pcb 输出目录"; exit 1; }
CLI="${KICAD_CLI:-kicad-cli}"
mkdir -p "$OUT/gerber" "$OUT/drill" "$OUT/assembly" "$OUT/review"
base=$(basename "$SRC" .kicad_pcb); dir=$(dirname "$SRC")
for ext in kicad_pcb kicad_pro kicad_dru; do
    [ -f "$dir/$base.$ext" ] && cp "$dir/$base.$ext" "$OUT/board.$ext"
done
B=$(cygpath -w "$OUT/board.kicad_pcb"); W=$(cygpath -w "$OUT")
LAYERS="F.Cu,In1.Cu,In2.Cu,In3.Cu,In4.Cu,B.Cu,F.Mask,B.Mask,F.Silkscreen,B.Silkscreen,F.Paste,B.Paste,Edge.Cuts"
$CLI pcb export gerbers --layers "$LAYERS" --subtract-soldermask --use-drill-file-origin -o "$W\\gerber" "$B"
$CLI pcb export drill --format excellon --excellon-separate-th --drill-origin plot --generate-map --map-format pdf -o "$W\\drill" "$B"
$CLI pcb export pos --side front --format csv --units mm --use-drill-file-origin -o "$W\\assembly\\pos-top.csv" "$B"
$CLI pcb export pos --side back --format csv --units mm --use-drill-file-origin -o "$W\\assembly\\pos-bottom.csv" "$B"
$CLI pcb export bom -o "$W\\assembly\\bom.csv" "$B" || echo "（BOM 导出失败，看 kicad-cli 版本是否支持 pcb export bom）"
$CLI pcb export ipcd356 -o "$W\\assembly\\netlist.ipc" "$B"
$CLI pcb export stackup -o "$W\\review\\stackup.txt" "$B" || true
$CLI pcb export stats -o "$W\\review\\stats.txt" "$B" || true
for L in F.Cu In1.Cu In2.Cu In3.Cu In4.Cu B.Cu; do
    $CLI pcb export png --layers "$L,Edge.Cuts" -o "$W\\review\\$L.png" "$B" >/dev/null 2>&1 || true
done
$CLI pcb drc --refill-zones --format json --severity-all -o "$W\\review\\drc.json" "$B" || true
ls -R "$OUT" | head -80
