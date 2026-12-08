#!/bin/sh
# 把服务里的板子存盘，再降成 10.0 格式到 $KW_TMP/cur.kicad_pcb，给官方 python 的分析脚本用
# 换工程：KW_DIR 工程目录、KW_NAME 板子名（不带扩展名）、KW_TMP 临时目录；默认当前工程
cd ${KICAD_WORK_DIR:-.} || exit 1
D=${KW_DIR:-${KW_DIR:-./board}}; N=${KW_NAME:-board}; T=${KW_TMP:-${KW_TMP:-./drc_tmp}}
mkdir -p "$T"
PYTHONIOENCODING=utf-8 venv/Scripts/python.exe tools/kcmd.py save >/dev/null || exit 1
rm -f "$T/cur.kicad_pcb"
cmd //c "${KICAD_CLI:-kicad-cli} pcb downgrade --target 10.0 -o $(cygpath -w "$T/cur.kicad_pcb") $(cygpath -w "$D/$N.kicad_pcb")" 2>&1 | grep -v Fontconfig
