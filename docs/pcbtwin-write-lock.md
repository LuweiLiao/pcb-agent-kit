# PCBTwin Web 多 Agent 轮流布线

同一块板的全部方案共用一把写锁。多个 Agent 可同时看图、计算和检查。一次取锁只修改一根线、一对差分线或一小组相关连接。拿到锁后再读取实际方案，提交后读回、检查并释放。等用户答复、查资料或做长期仿真时请先释放锁。

## 推荐用法

使用包含这次改动的服务端和命令行。在源码目录中可用 `python -m pcbtwin` 代替 `pcbtwin`。先在一个终端启动服务。已有服务用 `pt lock status` 检查，旧服务返回 404 时需在方便的时候切换到新版。不要给同一板目录再起一个服务。

```powershell
$env:PT_BOARD = (Resolve-Path 'D:\boards\demo').Path
python -m pcbtwin serve $env:PT_BOARD --port 8796
```

各 Agent 在自己的进程里设置同一个板目录，分别取锁。以下示例只读，用于确认连接和排队。

```powershell
$env:PT_BOARD = (Resolve-Path 'D:\boards\demo').Path
python -m pcbtwin pt lock status
python -m pcbtwin pt lock run worker-A --wait 120 --ttl 60 -- python -m pcbtwin pt ls work
```

把单独的 `--` 后面的命令换成自己的操作脚本即可。脚本在拿到锁后才启动，自动继承 `PT_BOARD` 和 `PT_LOCK_TOKEN`。脚本中的 `pt` 写命令会自动带上令牌。脚本应先读当前方案，按实际位置更新折点，逐次检查写入结果，最后再退出。用直接的 HTTP 调用时，脚本要自行设置请求头。不要把脚本放到后台后让父命令提前退出。

- 排队按到达顺序。命令行默认最多等 120 秒，`--wait 0` 表示忙时立即返回。有效范围是 0 到 590 秒。
- `--ttl` 默认 120 秒，有效范围是 1 到 600 秒。`lock run` 每隔有效期的三分之一续期。命令退出时释放锁并转交退出码。续期失败时会终止直接启动的子进程。包装进程崩溃后，最后一次续期到期即可接手。
- 网页右侧显示持锁人、剩余秒数和排队人数。持锁和排队期间网页禁用“另存为”。网页派单和写锁是两套独立机制，`pt wait` 仍只允许一个等待者。
- 兼容原有单次增量操作。无人持锁且无人排队时，单条增删、改折点及复制请求可以直接执行。连续多次操作需要用 `lock run` 包住整个过程，或者手动取锁。不要把同一个令牌分给多个 Agent。

## 需要跨命令持锁时

手动模式适合同一终端内的多次调用。不同工具调用如果会新建进程，改用上面的 `lock run`。不要把令牌写到共享文件、网页或日志里。

```powershell
$grant = python -m pcbtwin pt lock acquire worker-B --wait 120 --ttl 120 | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$grant.token) { throw '未获得写锁' }
$env:PT_LOCK_TOKEN = $grant.token
try {
    python -m pcbtwin pt ls work
    if ($LASTEXITCODE -ne 0) { throw '读方案失败' }
    # 在这里检查最新几何，再执行 pt tr、via、region 等命令。
    # 每次检查退出码。长操作要在到期前执行 python -m pcbtwin pt lock renew。
} finally {
    python -m pcbtwin pt lock release
    Remove-Item Env:PT_LOCK_TOKEN
}
```

## HTTP 接口

| 方法与路径 | 行为 |
|---|---|
| GET /api/lock | 返回 owner、queued、remaining，单位为秒。空闲时 owner 为 null |
| POST /api/lock/acquire | JSON 示例 `{"owner":"worker-A","ttl":120,"wait":30}`。HTTP 默认不等，排队请求的客户端超时需大于 wait |
| POST /api/lock/renew | 按原有效期续期 |
| POST /api/lock/release | 释放，唤醒下一位等待者 |

取锁成功会返回 `token`。续期、释放以及持锁期间的所有方案写入都要传 `X-PCBTwin-Lock` 请求头。该机制覆盖 `/api/route`、`/api/scenario/<name>/design/...` 和方案复制。请求方的名字仅用于显示。

整份替换必须持锁，并先 GET `/api/route?sc=work` 或 `/api/scenario/work/design`，保留响应头 `ETag`（含双引号）。基于此次读取的内容编辑，PUT `/api/route?sc=work` 或 POST `/api/scenario/work/design/replace` 时同时发送 `If-Match` 和锁令牌。增量操作也可带 `If-Match`。

| HTTP 状态 | 处理 |
|---|---|
| 423 | 已有持锁人、正在排队或等待超时。通过 acquire 排队，勿直接重发旧写入 |
| 409 | 令牌错误、已失效或重复取锁。停止写入，确认状态后重新取锁、读板 |
| 428 | 缺少令牌或整份替换所需的 If-Match |
| 412 | 方案已变化。重新读取并核对实际改动，勿只更新版本号 |

## 保护范围

服务把 `board.json` 当作底板，增量保存在 `scenarios/<name>.json`。直接改文件、离线重建脚本、独立 HTML 以及原生 EDA 操作都不经过 Web 锁。锁只控制写入顺序，已保存的改动在失败时仍会保留。接手者需核对当前铜面和未完成的操作。它不会自动裁决走线冲突，也不替代连通性、间距和制造检查。
