#!/bin/sh
# 一条命令验收：存盘 → 规矩检查 → DRC，两样都和基线比，只列新出现的问题。
#   tools/check.sh [rulecheck 的参数，如 --box x0,x1,y0,y1 --nets REGEX]
#   tools/check.sh --set-base      把这次的结果设成新的基线（确认没问题之后）
# 换工程：KW_DIR 工程目录、KW_NAME 板子名、KW_TMP 临时目录、KW_DRC_REFILL=1 DRC 前在副本上重铺铜；默认当前工程
cd ${KICAD_WORK_DIR:-.} || exit 1
PY="/c/Program Files/KiCad/10.0/bin/python.exe"
D=${KW_DIR:-${KW_DIR:-./board}}; NAME=${KW_NAME:-board}; T=${KW_TMP:-${KW_TMP:-./drc_tmp}}
B=$T/base; N=$T/now
mkdir -p $B $N
if [ "$1" = "--set-base" ]; then
    cp $N/now.json $B/base.json && cp $N/rc.json $B/rc.json && echo "基线已更新" && exit 0
    exit 1
fi
PYTHONIOENCODING=utf-8 venv/Scripts/python.exe tools/flowui.py check "验收：存盘、规矩检查、DRC" >/dev/null 2>&1
sh tools/snap.sh >/dev/null || { echo "存盘失败"; exit 1; }
"$PY" tools/rulecheck.py $T/cur.kicad_pcb --rules $D/rules.json -o $N/rc.json \
    $( [ -f $B/rc.json ] && echo "--base $B/rc.json" ) "$@" 2>&1 | grep -v "leak"
cp $D/$NAME.kicad_pcb $N/now.kicad_pcb && cp $D/$NAME.kicad_pro $N/now.kicad_pro
[ -f $D/$NAME.kicad_dru ] && cp $D/$NAME.kicad_dru $N/now.kicad_dru
rm -f $N/now.json
for i in 1 2 3; do
    cmd //c "${KICAD_CLI:-kicad-cli} pcb drc $( [ -n "$KW_DRC_REFILL" ] && echo --refill-zones ) --format json -o $(cygpath -w $N/now.json) $(cygpath -w $N/now.kicad_pcb)" >/dev/null 2>&1
    [ -s $N/now.json ] && break
    sleep 3
done
[ -s $N/now.json ] || { echo "DRC 没跑出来"; exit 1; }
echo "---- DRC ----"
"$PY" tools/drcsum.py $N/now.json $( [ -f $B/base.json ] && echo $B/base.json ) 2>&1 | grep -v "leak"
echo "---- 进度 ----"
"$PY" tools/flow.py status 2>&1 | grep -v "leak"
PYTHONIOENCODING=utf-8 venv/Scripts/python.exe tools/flowui.py sync 2>/dev/null | head -1
