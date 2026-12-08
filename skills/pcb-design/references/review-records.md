# 可选记录检查工具 / Optional record checks

只有当前任务已使用这些结构化记录时才调用；日常局部修改可用已有项目记录，不强制转换格式。

两个脚本只检查提供的记录，不访问 EDA、不验证实时性、不识别图片内容，不代替原生 DRC、目视判断或制造检查。退出码 `0` 表示记录满足条件，`1` 表示输入错误，`2` 表示记录不完整或有问题。

运行示例（从仓库根目录）：

```sh
python <pcb-design>/scripts/check_review.py inventory.json review.json --evidence-root review-artifacts
python <pcb-design>/scripts/check_edit_scope.py inventory.json edit-plan.json
```

## 1. 独立对象清单 / Independent inventory

从保存重载后的当前 EDA 数据生成 `inventory.json`。不能把自己已填写的 review 复制成 inventory；否则缺失对象会同时从两边消失。若用户只要求检查未修改的工程，先确认版本而不擅自保存。

```json
{
  "schema_version": 1,
  "project": "example-project",
  "document": "example-pcb",
  "snapshot": "revision-fingerprint",
  "nets": [
    {
      "name": "SIGNAL_A",
      "objects": [
        {
          "id": "track-a",
          "kind": "track",
          "layers": ["Top"],
          "geometry": {"unit": "mil", "start": [100, 100], "end": [200, 100], "width": 6}
        }
      ]
    }
  ]
}
```

上述坐标和宽度只用于解释格式，不是设计默认值。

- `project/document`：精确匹配当前工程；只写本地工作文件，不公开实际身份。
- `snapshot`：对当前对象几何、网络关系、层、规则及有关铜面状态计算的版本指纹，或等价的可靠 EDA 版本标识。所有记录必须匹配。
- `id`：物理对象的唯一 ID。分支无原生 ID 时以网名、层、坐标和连接对象生成稳定合成 ID。
- `kind`：`track`、`arc`、`via`、`pad`、`branch`。圆弧不能被统计成直线，重复 pad number 仍分别有 ID。
- `layers`：使用一致的字符串层名/层号。对 via 列本次需要查看的实际连接层，钻孔跨度另写 geometry；不能把跨度误当所有层都有线接入。
- `geometry`：真实几何与单位；需保留宽度、曲线、孔径、旋转及连接等影响判断的字段，不能只给中心点。
- 没有物理对象的网络仍保留，并提供 `empty_reason`。脚本不会把它计为已经视觉检查通过。

对象摘要计算方法：对整个 object（包括 ID、kind、layers 和 geometry）以 JSON `sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False` 序列化，再对 UTF-8 字节取 SHA-256。实现为 `scripts/record_utils.py` 的 `object_digest()`。

## 2. 逐网记录 / Per-net review

```json
{
  "schema_version": 1,
  "project": "example-project",
  "document": "example-pcb",
  "snapshot": "revision-fingerprint",
  "scope": {"mode": "module", "nets": ["SIGNAL_A"], "deferred": {}},
  "evidence": {},
  "nets": {
    "SIGNAL_A": {
      "status": "not-reviewed",
      "connectivity": {"status": "not-reviewed", "snapshot": "revision-fingerprint", "report": ""},
      "clearance": {"status": "not-reviewed", "snapshot": "revision-fingerprint", "report": ""},
      "checks": []
    }
  }
}
```

这个示例刻意保持未检查，运行应返回 `2`，不能复制即通过。

`scope.mode` 为 `module` 或 `full-board`。全板范围必须列全 inventory 的网络。模块范围检查其涉及网络的完整对象；暂缓网也需列出，`deferred` 写用户原因，并在 nets 中使用 `deferred-by-user`，仍计未完成。

每个 check 的字段为：`id`、`kind`、`object_digest`、`status`、`finding`、`evidence`。状态可为 `not-reviewed`、`visual-invalid`、`needs-fix`、`passed`。`finding` 写具体目视判断，`evidence` 是图像记录 ID 数组。

### 必填：完整路径与逐对象理由

使用本包检查器时，拟判通过的网络需要提供 `routing_analysis`，逐对象 check 必须增加 `routing`。旧记录只填“passed”或已有图像而没有这些内容，脚本仍返回未完成；不能为了兼容旧记录绕过要求。JSON 的 `schema_version` 仍为 1，工程身份与几何摘要规则不变。

`routing_analysis` 包含：

| 字段 | 内容 |
|---|---|
| `snapshot` | 与独立清单一致的当前版本 |
| `purpose` | 网络功能、实际源端/电源取点及目标的作用 |
| `paths` | 完整路径记录数组，包含全部分支、换层去向及直接铜面连接 |

每条 path 包含 `id`、`from`、`to`、`object_ids` 和 `connection_basis`。`from/to` 写实际器件焊盘或明确的边界/铜面接点；`object_ids` 按相接顺序列当前对象 ID，路径集合覆盖本网全部对象，共享主干可以在不同路径重复列。`connection_basis` 说明从端点逐段追踪的接通依据，含分支、实际连接层及铜面证据，不能只写“同网”或“DRC 无错误”。

每个 check 的 `routing` 包含：

| 字段 | 内容 |
|---|---|
| `connections` | 线段两端实际接谁；过孔各实际连接层接谁；焊盘/分支的完整相接对象 |
| `decision` | 直线/圆弧、孔、分支为何采用当前路线或位置；具体障碍或电气依据 |
| `alternatives` | 与直接连接、调整引出/同组器件、盘中孔或短距离换层的比较，以及未采用原因；确实不适用的选项写实际限制 |

`connections` 对所有对象必填，`decision/alternatives` 对 track、arc、via、branch 必填。焊盘的功能和位置依据还在逐器件记录中核对。

脚本检查版本、字段、已知 ID 和路径覆盖集合，**不验证所填对象真的按该顺序连接，不证明理由正确，也不识别图片内容**。真实连接和图像由审核者逐根核对；不得自动复制统一理由或批量填通过。某路径未理清时留为未检查并报告，不为满足字段编造文字。

每个 evidence 的字段为：

| 字段 | 内容 |
|---|---|
| `file` | 相对 evidence-root 的 PNG/JPEG 文件路径，不允许跳出该目录 |
| `sha256` | 实际文件字节的 SHA-256；只证明文件一致，不证明画面正确 |
| `snapshot` | 图像对应的当前版本指纹 |
| `net` / `layer` | 本图实际高亮网与可辨认图层 |
| `kind` | `native-net-highlight` 或 `native-net-selection` |
| `inspected` | 确实看过图且核对有效时才填 true |
| `finding` | 确认当前网、层、位置和高亮有效的依据 |
| `visible_objects` | 本图确实能够辨认的对象 ID 列表，不填整网所有 ID 冒充覆盖 |

每对象所有需要查看的层均须有有效证据。普通单层图、3D、对比图可单独保留，用于模块/装配检查；它们不替代脚本要求的逐网原生图。

connectivity/clearance 的 report 是报告引用，脚本只检查它非空并与记录版本一致，**不会解析报告、保证报告存在或证明结果真实**。图像 inspected/visible_objects 与路径及选择理由同样是审核者声明，脚本不能自动辨认真伪。不得把这些字段程序化全填 true/passed。

## 3. 局部删除计划 / Scoped deletion plan

与 inventory 具有相同的 `schema_version/project/document/snapshot`，再提供：

```json
{
  "scope": {
    "nets": ["SIGNAL_A"],
    "editable_ids": ["track-a"],
    "protected_ids": [],
    "cross_boundary_ids": []
  },
  "delete": [
    {"id": "track-a", "net": "SIGNAL_A", "object_digest": "computed-object-sha256", "reason": "Replace the inspected local detour"}
  ]
}
```

这里仅展示计划专属字段，不能作为完整可运行文件；`computed-object-sha256` 必须换成实际摘要。

范围内网络的每个对象必须归入 editable 或 protected，两集合不相交。跨模块对象须显式归为 cross_boundary，删除它时提供 `reconnect`：

```json
{
  "plan": "Keep the listed boundary endpoint and reconnect the new local route to it",
  "preserved_boundary_points": [{"x": 200, "y": 100, "layer": "Top"}]
}
```

脚本只验证声明、ID、摘要和记录完整性，不能自己识别模块边界、验证重接几何或确认已获写入授权。需人工/几何检查先准确分类；把所有对象错误地声明 editable 并不能获得安全保证。写入仍使用当前可用且适合任务的 EDA 接口。

## 4. 其他检查记录

逐器件记录按 [布局](placement.md) 说明角色、依据、位置与路径；重复通道按 [电路用途](circuit-types.md) 记录功能对应和必要差异。当前脚本未自动检查这些表，也不覆盖空白区域、全板外观或装配本体。

## English summary

The inventory must come from current, independent EDA readback. Review records match its project, document, snapshot, object IDs, complete object digests, and relevant layers. Each successful object record references a native highlighted image whose file and hash exist under the evidence directory, plus an explicit reviewer inspection statement. A full-board scope cannot omit any net, and deferred nets are never counted as complete.

Deletion plans classify every object on scoped nets as editable or protected. Cross-boundary deletions require declared preserved endpoints and a reconnection plan. The checker validates declarations; it does not infer geometric boundaries, prove reconnection, authorize changes, or execute them.

Image-content judgments and connectivity/clearance claims are supplied by the reviewer. The scripts check record consistency only. See the keys and examples above; none of the example dimensions is a design rule.
