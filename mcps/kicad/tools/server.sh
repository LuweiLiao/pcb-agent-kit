#!/bin/sh
# 重启无界面 API 服务，等到能回话为止。默认打开 KW_DIR 指定工程。
# 换工程：KW_DIR 工程目录、KW_NAME 板子名、KICAD_API_SOCKET 套接字路径。只杀打开同一块板子的那个服务，别的不动。
cd ${KICAD_WORK_DIR:-.} || exit 1
D=${KW_DIR:-${KW_DIR:-./board}}; N=${KW_NAME:-board}; S=${KICAD_API_SOCKET:-${KICAD_API_SOCKET:-./api.sock}}
BW=$(cygpath -w "$D/$N.kicad_pcb"); SW=$(cygpath -m "$S")
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"name='kicad-cli.exe'\" | Where-Object { \$_.CommandLine -like '*$BW*' } | ForEach-Object { Stop-Process -Id \$_.ProcessId -Force }" >/dev/null 2>&1
sleep 1
rm -f "$D"/~*.lck
(cmd //c "${KICAD_CLI:-kicad-cli} api-server $BW --socket $SW" > "$D/api-server.log" 2>&1 &)
for i in $(seq 1 90); do
    venv/Scripts/python.exe -c "
import sys;sys.path.insert(0,'tools/kapi');sys.path.insert(0,'tools')
import route_api as r
from common.commands import base_commands_pb2 as b
k=r.KiCad('$SW');k.sock.recv_timeout=2000
print(k.call(b.GetVersion(),b.GetVersionResponse).version.full_version, k.board().board_filename)" 2>/dev/null && exit 0
    sleep 2
done
echo "服务没起来，看 $D/api-server.log"; exit 1
