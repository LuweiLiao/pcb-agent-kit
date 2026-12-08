"""项目状态：阶段记录、设计意图、通道规划、警告账本、操作日志。都存在工程目录的 .kicad_agent/ 下，
agent 换了会话、换了人（子 agent）都从这里接着做，不靠对话记忆。

阶段沿用 pcb-design skill 的十阶段模板（templates/project-stages.json）。
用户选的约束方式是“落线但记警告”：写操作照做，检查出的问题记进警告账本；
阶段门要求本阶段范围内没有未处理的警告（改掉，或用户批准的例外）。
"""
import datetime
import json
import os
import shutil

SKILL_TEMPLATE = os.path.expanduser("~/.claude/skills/pcb-design/templates/project-stages.json")

# 每个阶段允许做的写操作。不在这里的写操作照样执行，但记一条 out_of_stage 警告。
STAGE_WRITES = {
    2: {"rules"},
    5: {"plan"},
    6: {"place"},
    7: {"route", "via", "delete", "zone", "place"},   # 布线时回头挪件是宗旨第 5 条，不算越阶段
    8: {"zone", "via", "gnd", "delete", "route", "place"},
    9: {"delete", "route", "via", "place", "zone", "gnd"},   # 整板验证时查出的问题要回头改，挪件、改铺铜都可能用到
}
# 哪些阶段是“布板”阶段：接手已有板子时，1~4 阶段可以标成“沿用”
BOARD_STAGES = [2, 5, 6, 7, 8, 9]


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Project:
    def __init__(self, pcb_path):
        self.pcb = os.path.abspath(pcb_path)
        self.dir = os.path.join(os.path.dirname(self.pcb), ".kicad_agent")
        os.makedirs(self.dir, exist_ok=True)
        self.p_stages = os.path.join(self.dir, "stages.json")
        self.p_intent = os.path.join(self.dir, "intent.json")
        self.p_plan = os.path.join(self.dir, "plan.json")
        self.p_warn = os.path.join(self.dir, "warnings.json")
        self.p_log = os.path.join(self.dir, "log.md")
        self.p_rules = os.path.join(self.dir, "rules.json")
        if not os.path.exists(self.p_stages):
            shutil.copy(SKILL_TEMPLATE, self.p_stages)
            st = self._load(self.p_stages)
            st["project"] = os.path.basename(self.pcb)
            self._save(self.p_stages, st)

    # ---- 读写 ----
    @staticmethod
    def _load(p, default=None):
        if not os.path.exists(p):
            return default
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _save(p, data):
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def stages(self):
        return self._load(self.p_stages)

    def save_stages(self, st):
        self._save(self.p_stages, st)

    def intent(self):
        return self._load(self.p_intent, {})

    def save_intent(self, d):
        self._save(self.p_intent, d)

    def plan(self):
        return self._load(self.p_plan, {"channels": [], "notes": []})

    def save_plan(self, d):
        self._save(self.p_plan, d)

    def rules(self):
        return self._load(self.p_rules, {})

    # ---- 阶段 ----
    def current_stage(self):
        """第一个没确认的布板阶段（接手已有板子时 1~4 视为沿用）"""
        st = self.stages()
        for s in st["stages"]:
            if s["id"] in BOARD_STAGES and s["status"] != "done":
                return s
        return None

    def stage(self, sid):
        for s in self.stages()["stages"]:
            if s["id"] == sid:
                return s
        raise KeyError(sid)

    def set_stage(self, sid, **kw):
        st = self.stages()
        for s in st["stages"]:
            if s["id"] == sid:
                s.update(kw)
        self.save_stages(st)

    def set_check(self, sid, item_prefix, result, value=None, evidence=None):
        st = self.stages()
        for s in st["stages"]:
            if s["id"] == sid:
                for c in s["exit_checks"]:
                    if c["item"].startswith(item_prefix):
                        c.update(result=result, value=value, evidence=evidence)
        self.save_stages(st)

    def write_allowed(self, kind):
        cur = self.current_stage()
        if cur is None:
            return True, None
        ok = kind in STAGE_WRITES.get(cur["id"], set())
        return ok, cur

    # ---- 警告账本 ----
    def warnings(self):
        return self._load(self.p_warn, [])

    def add_warnings(self, items, source):
        """items: [{"kind", "net", "at", "detail", "key"}]；key 相同的未处理警告不重复记"""
        w = self.warnings()
        # 未处理的不重复记；已申请/已批准例外的也不再记（不然每次复查都会冒出来）
        open_keys = {x["key"] for x in w if x["status"] in ("open", "waiver_requested", "waived")}
        cur = self.current_stage()
        added = []
        # 关掉过、但当时已申请例外的：同一问题再出现，恢复成原来那条待批的例外，不另记新警告
        asked = {x["key"]: x for x in w if x["status"] == "gone" and x.get("waiver_reason")}
        for it in items:
            key = it.get("key") or f'{it["kind"]}|{it.get("net", "")}|{it.get("at", "")}'
            if key in open_keys:
                # 同一问题还在：说明和位置按最新一次检查更新（比如加宽了一部分，剩下的段变了）
                for x in w:
                    if x["key"] == key and x["status"] == "open":
                        x.update(detail=it.get("detail", x.get("detail")), at=it.get("at", x.get("at")))
                continue
            if key in asked:
                x = asked.pop(key)
                x.update(status="waiver_requested", how=x.pop("waiver_reason"), detail=it.get("detail", x.get("detail")),
                         reopened=now())
                open_keys.add(key)
                continue
            it = dict(it, key=key, id=len(w) + 1, time=now(), source=source, status="open",
                      stage=cur["id"] if cur else None)
            w.append(it)
            open_keys.add(key)
            added.append(it)
        self._save(self.p_warn, w)
        return added

    def close_warnings(self, still_open_keys, kinds, scope_note, box=None, board_wide=()):
        """重新检查后，把查过的类别里不再出现的警告标为已消失（含待批的例外）。
        board_wide 里的类别是全板查的，不看位置；其余只关 box 里的（box=None 表示全板）。"""
        w = self.warnings()
        n = 0
        inb = lambda at: box is None or (box[0] <= at[0] <= box[1] and box[2] <= at[1] <= box[3])
        for x in w:
            if x["status"] not in ("open", "waiver_requested") or x["key"] in still_open_keys:
                continue
            k = x["kind"]
            hit = (k in board_wide) or ((k in kinds or (k.startswith("rule:") and "rule:*" in kinds)
                                         or (k.startswith("drc:") and "drc:*" in kinds)) and inb(x.get("at", [0, 0])))
            if hit:
                if x["status"] == "waiver_requested":
                    x["waiver_reason"] = x.get("how", "")   # 留着申请例外的理由，问题再出现时接着用
                x.update(status="gone", closed=now(), how=f"复查不再出现（{scope_note}）")
                n += 1
        self._save(self.p_warn, w)
        return n

    def resolve(self, wid, status, how, by):
        w = self.warnings()
        for x in w:
            if x["id"] == wid:
                x.update(status=status, closed=now(), how=how, by=by)
        self._save(self.p_warn, w)

    def open_warnings(self, stage=None):
        return [x for x in self.warnings() if x["status"] in ("open", "waiver_requested")
                and (stage is None or x.get("stage") == stage)]

    # ---- 日志 ----
    def log(self, what, why="", evidence=""):
        with open(self.p_log, "a", encoding="utf-8") as f:
            f.write(f"\n- {now()} {what}")
            if why:
                f.write(f"\n  - 理由：{why}")
            if evidence:
                f.write(f"\n  - 证据：{evidence}")
