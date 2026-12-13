# Altium Designer：脚本接口下的做法和坑

只在当前项目用 Altium Designer、并通过脚本 / MCP 接口（如 eda-agent）后台操作时读。命令名以当前接口的实际 schema 为准；下面写的是做法和已经验证过的坑，不是命令清单。通用原则见 [EDA 工具使用](eda-tools.md)。

## 实例和文档身份

- 一台电脑上可能开着几个 Altium，各自连着不同的工程和接口通道（如 `altium` vs `altium-core` 独立 `EDA_AGENT_WORKSPACE` 与 `pointer.txt`）。每次开工都执行三重验身：**工作区路径 → PID/HWND → 活动文档完整路径**；PID 重启就变，不能沿用。
- **防多实例文件锁冲突与抢前台**：`X2.EXE -R` 会随机转交已有进程；改脚本必须另拷新目录（AD 不重编译已打开的同名 `.PrjScr`），入口校验 `attach_target.txt` PID 自卫，并通过独立无自动恢复的后台守护进程（或 Win32 UIA 后台菜单）挂载，**绝不抢用户前台焦点**。写板前遍历所有 `X2.EXE` 窗口标题查重，防止另一实例因“自动恢复上次工程”静默占锁导致保存时爆 `Cannot Write to Read-Only File`。
- **共享锁纪律**：多模块共享同一 AD 实例时，互斥锁严禁带超时强拆他人锁（Lease Theft 会引发双写竞态）；持锁窗口压缩为“激活文档 → 写一小步 → 回读+单层截图 → 仅保存目标单文档（严禁 `Save All`）→ 恢复全彩 fit → 立刻放锁”。
- 操作前把目标文档设为活动文档并读回核对文件名；做完切回用户原来的活动文档。PCB 库文件在前台时，板级查询会报"没有活动 PCB"，要先切回板子。
- **隔离桌面（`WinSta0\exebox`）边界**：受隔离会话无法直接附着用户可见桌面的 AD 时，起独立后台 `X2.EXE` 守护进程自动加载 `StartMCPServer`，写完存盘立刻退出释放文件锁，用户在自己前台 AD 点 Reload 即可。

## 用户在 AD 里手改与物理备份

- 用户会在两次写入之间手改。每次写之前先读回 AD 当前状态，和自己上次的回读比，找出用户改了什么，把这些改动冻结进自己的方案，再只写差异部分（增量写）。
- **绝不轻信 `dry_run='true'`**（部分批量自由图元接口未真正拦截真板修改）：每次批量写入前必先 `pcb_save_copy_as` 做物理备份；不给只读查网表传 `force_recompile=true`（可能无条件触发 `SaveAllDirty` 刷盘原件）。

## 崩溃避坑与免人工自愈

- **AD 26.1.1 崩溃禁区**：向 Footprint 广播 `PCBM_BoardRegisteration`、边遍历板迭代器边改 `Comp.NameOn`、`lib_delete_footprint_primitives` 删焊盘/丝印细框、查询不支持的 RTTI 属性（如 `ePort.Width`）会直接崩溃或挂死脚本引擎；须使用已屏蔽崩溃广播的热修脚本（如已打补丁的 AD26 热修脚本），清除阻容压焊盘细框改为在 `PcbDoc` 板上删除而非改库。
- **免人工恢复序列**：脚本挂起、`-REditScript:Stop` 失效且 `relaunch` 报 `Another script executing now` 时，先经 Win32 关闭 `TScriptForm` 状态窗 → 发 `-REditScript:Stop` → 再 `--force` 重挂。
- **建库改用 `olefile` 离线二进制工具**：`lib_copy_component` 存在静默丢光引脚（`copy_pins=0`）的 Bug，AD26 也缺少部分 `GetPCBLibraryByPath` 接口；跨库拷符号改用 `olefile` 搬运 `Data`/`PinTextData` 流并重映射目标库 `FontID` 表，精修焊盘坐标/改编号在关库后原地改流（流长不变），仅用安全的 `lib_set_pad_properties` 改尺寸。多库合并比对时用物理几何指纹（忽略 AD26 打开存盘自动改写的阻焊模式字节、规则缓存和字体噪声）过滤假差异。

## 增量写入的固定顺序

1. 删会失效的泪滴（涉及要删的线、孔、焊盘的那些）。
2. 挪器件、删线 / 弧 / 孔（每条用精确过滤条件，命中数必须是 1）。
3. 改焊盘网络、放新器件。
4. 加线 / 弧 / 孔（批量自由图元）。
5. 删空网、重铺铜。
6. 回读逐条核对；整板逐网比连通；最后重加泪滴。

## 放器件、焊盘网络与假连通陷阱

- 新器件用"同步放置"：带原理图 UniqueId 和每个焊盘的网络一起放。不带 UniqueId，下次 ECO 会把它当成多余件删掉。PCB 里的 `SourceUniqueId` = `\` + 原理图 UniqueId。
- **亚 mil 精密定位禁整 mil 截断**：`pcb_move_components` 与 `pcb_import_placement` 会按整数 mil（0.0254 mm）截断坐标，破坏 0201 0.16 mm 精密间距；精密摆件统一用支持浮点数的 `obj_modify` / `obj_batch_modify` 写入，并用 `obj_query` 回读真实小数焊盘坐标（含旋转后外沿及 UDFN/QFN 自定义 `eRegionObject` 铜皮）。
- **给原本没有网络的焊盘设网，存盘后会丢**（只在内存里）。要删掉器件，带焊盘网络重新放。原本有网的焊盘改网能存住。
- **严禁采信 `eConnectionObject == 0` / `pcb_get_unrouted_nets == 0` 作为连通证明**：AD 内存连通缓存经常过期（哪怕传 `reanalyze=true` 也可能对完全断路的网报 0 飞线）；改焊盘网络后必须 **存盘 → 关闭 → 重开** 重建连接表，真实连通一律用读回图元的**几何拓扑单岛 + 真单层图**核验。
- 底面器件转角镜像：AD 底层变换为先 Y 轴镜像再旋转（0° 和 180° 焊盘会对调），按“原转角 + 变化量”写入后必回读全部焊盘绝对坐标（误差 `<0.002 mm`）。
- 网络还连着焊盘时删不掉：先把焊盘改到别的网，再删。
- **迁移后无网 `FREE Region` 真短路与封装内自定义 `Regions6` 焊盘连通**：① 自定义异形焊盘（如 UDFN/LDO 扩展铜区）迁移改网名后容易丢失网络归属变成 `net=""` 的自由铜区（离线检查器常漏检），必须将铜区绑定真实网名或换标准封装并重做 `Update Free Primitives`；② 部分传感器/电源封装用极微小的逻辑焊盘（如 `Ø0.06 mm`）叠加封装内同网 `Regions6` 铜区组成异形焊盘，离线连通审计必须同步计入 `compregions` 自定义焊盘铜区与过孔环交集，否则会误报该脚悬空断路。
- **封装库更新不自动同步板内缓存与高度变体镜像陷阱**：修改 PCB 封装库中连接器或芯片的焊盘编号/镜像后，历史 `.PcbDoc` 板内仍缓存旧焊盘定义（原生 DRC 只查走线对缓存焊盘，报 `0` 违例！），且克隆不同高度变体封装（如 `3.0 mm` 与 `4.0 mm` 板对板座子）时极易漏同步镜像修正或漏移丝印 Pin-1 圆点；发板前必须离线比对全板缓存焊盘坐标与最新封装库零漂移，并在原地零偏移（`0.000 mm`）同步更新后跑跨板三维焊盘逐针配对（`C-B2B-05`）。
- **8 层及以上 `TV6_Layer` 漏枚举 `MidLayer5..30` 陷阱**：Altium 旧版 `TV6_Layer` 字节层枚举在低序号连续段仅覆盖 `TopLayer`、`MidLayer1..4` 与 `BottomLayer`，而 **`MidLayer5`（第 6 层）及更高内层位于扩展 `TV7_Layer` 层 ID**！自动化桥接脚本若仅遍历 `TV6` 经典信号层枚举，在 8 层板上会静默漏掉 `MidLayer5/6`——拆旧线留下几十处孤立 `NetAntennae` 残段、读障碍漏掉这两层原有走线引发 `ShortCircuit` 盲交，且批量铺铜漏铺这两层上的内电层多边形。操作 `≥8` 层板时必须使用支持 `TV7_Layer` 全栈层的读写/拆线接口，写回后比对各铜层读回图元数并调用原生 `Tools -> Polygon Pours -> Repour All` + `Batch DRC` 兜底核验。

## 铺铜、规则框与真单层截图

- **批量改多边形**：发 `P` 行后面必须跟完整 `s` 外框顶点行，只发 `P` 行会把下一行当顶点写坏外形并弹 `List index out of bounds` 挂死接口。
- **ECO 后铺铜搁置（Shelved）**：大规模 ECO 后 AD 会将历史多边形置为搁置状态（原网名藏在 `RESTORENET`），普通 `pcb_repour_polygons` 不会恢复；须先调 `obj_run_process("PCB:ShelvePolygons", "")` 解除搁置再重灌。
- **防 `Repour All` GND 吞噬同层正电源条带**：按默认顺序灌铜时整板 GND 会吞掉同层窄电源铜带；且 8 层一次全铺易 300s 超时或漏掉内层（`MidLayer5/6`）。标准工序：**先删整板 GND 多边形 → 重灌所有正电源铜带 → 建/恢复 GND 多边形 → 仅 `Repour Selected` 分层重灌 GND**（内层遗漏的按轮廓单块重铺并回读面积）。
- **规则框（Room vs `InRegionAbsolute`）与跨层误伤**：每次 ECO 默认勾选 `Remove Rooms` 会删掉 `U1_BGA` 等手工 Room；BGA 局部细线宽规则改用不依赖 Room 的 **`InRegionAbsolute(...)`**，并显式限定信号层，防止全层作用域误伤 `L6-PWR` 或 `BOT` 粗电源线！
- **BGA `0.1 µm` 量化擦边**：`0.65 mm` 球距打 `0.30 mm` 孔走 `0.10 mm` 线时，理论余量 `0.1250 mm` 经 mil 定点量化变成 `4.917 < 4.921 mil` 爆百条 DRC；框内改用 `0.090~0.095 mm` 穿双孔通道，出框边界切段扩回 `≥0.100 mm`。
- **真单层原生截图与高亮替代**：仅调 `pcb_set_layer_visibility` 不会触发画布重绘（拍出假单层图）；须保存 `pcb_get_layer_display` → 仅留目标铜层 + `MultiLayer` → 调 `obj_run_process("PCB:SetCurrentLayer", "LayerName=NextSignal")` 强制重绘 → 拍完恢复全彩 `fit`；单层模式下 `obj_highlight_net` 截图无像素变化，改用 `obj_select`（白色高亮）拍完立刻 `obj_deselect_all` + `obj_clear_highlights`。
- **区分网络颜色覆盖与真 DRC**：继承自模板的 `OVERRIDECOLORFORDRAW=TRUE` 会在单层渲染出青色/品红棋盘格（易误以为满屏碰撞）；同时新增器件默认 `NAMEON=TRUE` 60 mil 位号会伸出板外，需核对隐藏并缩小。
- **泪滴记忆陷阱与拆旧线后的单孔孤立旧泪滴清理**：AD 泪滴对话框会记住上次的“仅选择对象（Selected Objects）”，后台执行前须用 `app_set_dialog_control` 显式切回“所有对象（All）”。局部 ECO 按索引拆除旧走线后，原先关联在该线段与保留过孔交界处的旧泪滴 `Region` 会变成仅接单颗孔环的尖角残片，且局部删改带铺铜的网络时必须严格区分母 `Polygons6` 定义与派生填充 `Regions6`（禁止按旧派生填充下标误删母铺铜对象），应在写回重铺前专项清退单孔孤立旧泪滴并重建全板泪滴（`AP-41`）。

## 原理图和 ERC

- 真不接的脚放 No ERC 标记，位置是引脚热点（引脚末端），放在引脚根部会报"浮空的 No ERC"。
- 跨页电源端口方向冲突：子页端口和上层图纸入口两边一起改成 Unspecified，只改一边会多一条警告。
- 同页网络标签和端口同名不一定相连（看工程的网络识别方式），本地连接用标签对标签；新建支路远离过宽的 Port 矩形热区，防止导线落入端口范围被静默短接。
- 引脚长度保持一致（如高密 BGA 统一 `300 mil` + 统一宽端口），避免 200 mil 短引脚引出大量文字压线叠字；批量隐藏左下角 `(0,0)` 堆叠的 `Supplier Part` 参数。
- 脚本删除对象后编译结果会过期，**保存 → 关闭 `SchDoc` → 重新 `OpenObject` → 编译**才可信。
- 读 8 层叠层下半部介质若 `pcb_get_layer_stackup` 返回 `none/0`，直接用 `olefile` 离线解析 `.PcbDoc` `Board6` 流核实。
- 收尾时把原理图和 PCB 逐脚对照，见[收尾签核](verification.md#多板项目收尾签核)。

## 数值和单位

- 写线宽时直接写数字（单位跟接口约定，常见是 mil）；带单位的字符串可能写不进去。
- 板规则的最小线宽如果是 8 mil，写 0.203 mm（7.99 mil）会报违规，按规则单位写整数。

## 会弹窗的操作

- 导出 PDF 之类的输出可能弹出预览窗口；不用这类命令，弹了就用窗口消息关掉，不抢前台。
- ECO 等必须走对话框的流程，用后台按钮消息完成，并读回结果。

## 挪工程目录、拆仓库

- 先在 AD 里关闭工程（确认没有未保存文档），再挪目录。
- 挪不动时查占用：文件句柄（Windows Restart Manager）、进程当前目录；用户开着的 CAD 软件只能等用户关。目录被监视句柄占住时，可以逐个文件搬（`robocopy /E /MOVE`）。
- 挪完改工程里的库相对路径，从新位置打开、编译、跑 ERC，结果和挪之前一致、库从新位置加载后再提交。
