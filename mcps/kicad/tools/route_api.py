"""
调改过的 KiCad 的 RouteTracks 接口：agent 定起点、途经点、打孔换层和终点，
PNS 布线器补 45° 折线、按规则取线宽孔径、查间距。

坐标用孪生那套：AD 原点（KiCad 的钻孔/辅助原点）、mm、y 向上。

先起无界面服务（用编译好的 kicad-cli）：
  kicad-cli api-server board/board_route.kicad_pcb --socket ${KICAD_API_SOCKET:-./api.sock}
再跑：
  venv/Scripts/python tools/route_api.py routes.json --dry-run
  venv/Scripts/python tools/route_api.py routes.json --save board/board_routed.kicad_pcb

routes.json：
{
  "mode": "mark",                      # mark（默认，严格按途经点，只报碰撞）/ walk / shove
  "allow_violations": false,
  "routes": [
    {
      "start": "U2.22",                # 焊盘 "位号.脚号"，或 [x, y]，或 {"pad": "U2.22", "at": [x, y]}
      "layer": "F.Cu",                 # 可省：贴片焊盘取其所在层，通孔默认 F.Cu
      "width": 0.1524,                 # 可省：按规则
      "via": [0.4, 0.3],               # 可省：按规则，[外径, 孔径]
      "waypoints": [
        [10.0, 5.0],
        {"at": [12.0, 5.0], "via": "In2.Cu"},        # 在这里打孔，之后走 In2.Cu
        {"at": [15.0, 8.0], "posture": "diagonal"}   # 这一段先走斜线；"straight" 先走横竖
      ],
      "end": "U19.6"                   # 可省：省了就停在最后一个途经点
    }
  ]
}
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "kapi"))

import pynng  # noqa: E402
from google.protobuf.empty_pb2 import Empty  # noqa: E402

from common import envelope_pb2  # noqa: E402
from common.commands import editor_commands_pb2 as ec  # noqa: E402
from common.types import base_types_pb2 as bt  # noqa: E402
from board import board_commands_pb2 as bc  # noqa: E402
from board import board_types_pb2 as btypes  # noqa: E402

# 连哪个 KiCad：默认是 tools/server.sh 起的无界面服务；KICAD_API_SOCKET=gui 连打开的 KiCad 图形界面
# （要在 偏好设置 → 插件 里打开 API 服务），也可以直接给 socket 路径
HEADLESS_SOCKET = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api.sock")
GUI_SOCKET = os.path.join(os.environ.get("TEMP", "/tmp"), "kicad", "api.sock")
_env = os.environ.get("KICAD_API_SOCKET", "")
DEFAULT_SOCKET = GUI_SOCKET if _env == "gui" else (_env or HEADLESS_SOCKET)


class KiCad:
    def __init__(self, socket_path, client_name="agent-route"):
        self.sock = pynng.Req0(dial="ipc://" + socket_path, send_timeout=10000, recv_timeout=600000)
        self.client_name = client_name

    def call(self, msg, reply_type):
        req = envelope_pb2.ApiRequest()
        req.header.client_name = self.client_name
        req.message.Pack(msg)
        self.sock.send(req.SerializeToString())
        rsp = envelope_pb2.ApiResponse()
        rsp.ParseFromString(self.sock.recv())
        if rsp.status.status != envelope_pb2.AS_OK:
            raise RuntimeError("%s: %s %s" % (type(msg).__name__,
                                              envelope_pb2.ApiStatusCode.Name(rsp.status.status),
                                              rsp.status.error_message))
        out = reply_type()
        rsp.message.Unpack(out)
        return out

    def board(self):
        docs = self.call(ec.GetOpenDocuments(type=bt.DOCTYPE_PCB), ec.GetOpenDocumentsResponse)
        if not docs.documents:
            raise RuntimeError("服务里没有打开的板子")
        return docs.documents[0]


class Coords:
    """孪生 mm（y 向上）和 KiCad nm（y 向下）互换"""

    def __init__(self, origin):
        self.ox, self.oy = origin.x_nm, origin.y_nm

    def to_ki(self, xy, out):
        out.x_nm = int(round(self.ox + xy[0] * 1e6))
        out.y_nm = int(round(self.oy - xy[1] * 1e6))

    def to_twin(self, v):
        return (round((v.x_nm - self.ox) / 1e6, 4), round(-(v.y_nm - self.oy) / 1e6, 4))


def layer_enum(name):
    return btypes.BoardLayer.Value("BL_" + name.replace(".", "_"))


def layer_name(value):
    return btypes.BoardLayer.Name(value)[3:].replace("_", ".")


def set_anchor(anchor, spec, cv):
    if isinstance(spec, str):
        spec = {"pad": spec}
    if isinstance(spec, list):
        spec = {"at": spec}
    if "pad" in spec:
        ref, num = spec["pad"].split(".", 1)
        anchor.pad.reference, anchor.pad.number = ref, num
    if "item" in spec:
        anchor.item.value = spec["item"]
    if "at" in spec:
        cv.to_ki(spec["at"], anchor.position)


POSTURE = {"auto": bc.RP_AUTO, "straight": bc.RP_STRAIGHT_FIRST, "diagonal": bc.RP_DIAGONAL_FIRST}
MODE = {"mark": bc.RTM_MARK_OBSTACLES, "walk": bc.RTM_WALKAROUND, "shove": bc.RTM_SHOVE}


def build_request(plan, doc, cv, dry_run):
    req = bc.RouteTracks()
    req.board.CopyFrom(doc)
    req.mode = MODE[plan.get("mode", "mark")]
    req.dry_run = dry_run
    req.allow_violations = plan.get("allow_violations", False)
    req.stop_on_failure = plan.get("stop_on_failure", False)
    for r in plan["routes"]:
        spec = req.routes.add()
        set_anchor(spec.start, r["start"], cv)
        if "layer" in r:
            spec.layer = layer_enum(r["layer"])
        if "width" in r:
            spec.width.value_nm = int(round(r["width"] * 1e6))
        if "via" in r:
            spec.via_diameter.value_nm = int(round(r["via"][0] * 1e6))
            spec.via_drill.value_nm = int(round(r["via"][1] * 1e6))
        if r.get("diff_pair"):
            # 差分对：start 是任一根的焊盘，途经点是两根中线上的点，end 是对端任一根的焊盘
            spec.diff_pair = True
            if "gap" in r:
                spec.diff_pair_gap.value_nm = int(round(r["gap"] * 1e6))
        for w in r.get("waypoints", []):
            if isinstance(w, list):
                w = {"at": w}
            wp = spec.waypoints.add()
            cv.to_ki(w["at"], wp.position)
            if "via" in w:
                wp.via_to_layer = layer_enum(w["via"])
            wp.posture = POSTURE[w.get("posture", "auto")]
        if "end" in r:
            set_anchor(spec.end, r["end"], cv)
            spec.end_posture = POSTURE[r.get("end_posture", "auto")]
    return req


def report(plan, rsp, cv):
    out = []
    for r, res in zip(plan["routes"], rsp.results):
        item = {
            "start": r["start"], "end": r.get("end"),
            "status": bc.RouteStatus.Name(res.status)[4:],
            "net": res.net,
            "length_mm": round(res.length.value_nm / 1e6, 3),
            "waypoints_reached": res.waypoints_reached,
            "segments": [[layer_name(s.layer), cv.to_twin(s.start), cv.to_twin(s.end),
                          round(s.width.value_nm / 1e6, 4)] for s in res.segments],
            "vias": [[cv.to_twin(v.position), layer_name(v.start_layer), layer_name(v.end_layer),
                      round(v.diameter.value_nm / 1e6, 3), round(v.drill.value_nm / 1e6, 3)]
                     for v in res.vias],
        }
        if res.failure_reason:
            item["failure"] = res.failure_reason
        if res.violations:
            item["violations"] = [{
                "kind": v.item_kind, "net": v.item_net, "footprint": v.footprint,
                "layer": layer_name(v.layer), "at": cv.to_twin(v.position),
                "actual_mm": round(v.actual.value_nm / 1e6, 4),
                "required_mm": round(v.required.value_nm / 1e6, 4)} for v in res.violations]
        item["created"] = len(res.created_items)
        item["removed"] = len(res.removed_items)
        item["modified"] = len(res.modified_items)
        out.append(item)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("plan")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--save", help="布完另存为这个 .kicad_pcb（不覆盖原板）")
    ap.add_argument("--socket", default=DEFAULT_SOCKET)
    ap.add_argument("-o", "--out", help="结果 JSON 写到这里，默认打印")
    a = ap.parse_args()

    with open(a.plan, encoding="utf-8") as f:
        plan = json.load(f)

    k = KiCad(a.socket)
    doc = k.board()
    origin = k.call(bc.GetBoardOrigin(board=doc, type=bc.BOT_DRILL), bt.Vector2)
    cv = Coords(origin)

    rsp = k.call(build_request(plan, doc, cv, a.dry_run), bc.RouteTracksResponse)
    result = report(plan, rsp, cv)

    if a.save and not a.dry_run:
        k.call(ec.SaveCopyOfDocument(document=doc, path=os.path.abspath(a.save),
                                     options=ec.SaveOptions(overwrite=True)), Empty)

    text = json.dumps(result, ensure_ascii=False, indent=1)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
