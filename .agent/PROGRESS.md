# PROGRESS.md - 多机调度与 Web 管理面进度

## 2026-12-29 熔断后重启
- [x] 核查冷启动。恢复熔断锁后仍允许查询网关状态和槽位，调度和自动充电保持冻结。
- [x] 用临时 SQLite 和本机模拟网关复现空闲、告警两种情况下的启动误判。将 `/health` 的服务就绪判断与机柜是否允许执行动作分开。
- [x] Ruff、mypy 和 183 项测试通过。另用本机模拟网关验证 `weaver serve` 急停后重启，控制台返回 200，任务请求返回 409，人工复位前网关写请求为零。

## 2026-12-23 异构槽位
- [x] 核对 sentry、手眼、网关、调度和路由。现有滑动端点已按槽位换算，手眼画布、回读和弹窗仍使用固定比例。
- [x] 姿态异常单槽隔离、几何安检、等比例采样和触点安全区已接入。原标定和几何 14 项，手眼、业务、弹窗和遮挡 37 项通过。
- [x] 深浅底板、四机混合工作台和异常单槽隔离回归通过。首轮门禁 129 项通过。
- [x] 补四种原生分辨率重采样旧版页面、短屏标题位移回归。Ruff、mypy（37 个源文件）通过，pytest 134 项通过，覆盖率 96.29%。四机误差及复现命令见 docs/VISION_AND_CALIBRATION.md。

状态标记：`[ ]` 未开始 | `[~]` 进行中 | `[x]` 已完成 | `[!]` BLOCKED

- [x] M6：上游只读核对、依赖与配置扩展、SQLite 持久化 + 单测
- [x] M7：多槽位独立 FSM 与 RackArbiter 仲裁器 + 单测
- [x] M8：AntiMutexScheduler 抗互斥调度器 + 统计单测
- [x] M9：PowerThermalGuard 能源温控 + AlarmCircuitBreaker 熔断 + 单测
- [x] M10：MultiSlotOrchestrator + `:8790` FastAPI + 零构建单页 Web 控制台 + `weaver serve` + 单测
- [x] M11：8 槽位 Mock E2E + 真实 3D 多槽位联调 + `scripts/verify_multislot.ps1` + `reports/multislot_summary.md`

## 当前状态快照
- 基线提交：c2f32e2（98 tests passed）
- 本轮外部 API / Colab 预算：0（纯本地离线开发与验证）
- 当前里程碑：M11 完成
- M6 完成上游只读核对。四个 Git 工作区干净，loom-workspace 无 Git，已在本仓库记录文件摘要。
- M6 配置覆盖与按机柜、槽位查询审计已补齐，开始全量验证。
- M6 支持工作区端口覆盖和按机柜隔离 SQLite 审计。Ruff、mypy 通过，pytest 100 项通过。
- M7 同柜等待排序与单槽故障锁定已接入。
- M7 隔离单槽连续故障并跨入口按优先级仲裁。Ruff、mypy 通过，pytest 102 项通过。
- M8 已补充确定性调度、暂停后会话清理和过期计数。
- M8 稳定跨槽位轮换并统计过期重看。Ruff、mypy 通过，pytest 104 项通过。种子 117 的 300 步中，前 100 段按 2/3/4 步分布为 35/32/33，末段 2 步。150 mm 切换 530–1133 ms。
- M9 补齐充电滞回、防重复解除与断线冻结。
- M9 稳定错峰充电并限制熔断复位次数。Ruff、mypy 通过，pytest 106 项通过。
- M10 已补齐队列详情、端口选项、按柜查询和漂移重试保护。
- M10 单文件控制台完成，含选择槽位、任务、起停、熔断确认、轨迹详情和手动刷新叠图。
- M10 本机无头 Chrome 通过八槽显示、起停、解除熔断、任务、轨迹和 PNG 操作。1440 与 390 宽度无横向溢出。
- M10 接入原生机柜控制台和本地浏览器交互验收。Ruff、mypy 通过，pytest 110 项通过。
- M11 独立 Mock E2E 通过，峰值 3，24 个常规窗口，高优等待 157 ms，内部冲突 0，单槽漂移角点最大误差约 0.0354 mm，告警及温控断言通过。
- M11 原有 all 第一次在移开横梁时网关告警退出，已清场。
- M11 all 第二次通过，target、drift、feed 均成功。最大角点误差 0.538 mm、偏角 0.0093°，卡片位移 83.17 px。
- M11 phase2 首次新帧超时，保留 session-9a84b16b-ced8-4157-814f-f95fc60ef1c3 供排查。
- M11 phase2 第二次未通过，已清理进程，进入第三次。
- M11 phase2 第三次通过，8 槽 11 轮命中（7 点击、4 上滑），Web、遥测和 PNG 均通过。
- M11 verify_multislot.ps1 已实跑，默认和虚拟配置、Ruff、mypy、110/110、96.42% 总覆盖及 Chrome 交互均通过。
- M11 上轮 verify_overnight.ps1 已通过，只读本机轨迹和已归档的模型评测数据。
- M11 已更新 README、架构和验收记录，区分本轮实测和历史记录。
- M11 上一轮离线回归脚本与新增自动打开测试均通过，111 项全绿。五个平级目录均与 M6 对照一致，四个端口无残留。
- M11 晨报和三份 JSON 已逐项核对。最终离线复验通过，111/111，总行覆盖率 96.32%，Chrome 桌面和手机宽度操作通过。
- M11 完成八槽联调、离线复验和一键打开控制台。Ruff、mypy 通过，pytest 111 项通过。8 槽 11 轮均命中，单槽回归全绿。

## 收尾核对
- 六项全部通过，无 BLOCKED 项。分阶段提交为 53354df、d3e5f32、059c306、126a8a4、a796bdd、66b3d12。
- 实测和一键命令见 reports/multislot_summary.md。测试结束后无本轮服务留在后台。
- 真实火山请求新增 0，Colab 操作 0。对照通过的上游目录为 loom-gateway、virtual-loom-3d、loom-motion、loom-eval、loom-workspace。

## Web 控制台改版
- [x] 关闭 loom-workspace，确认 8760、8761、8770、8790、8800、8801 均已释放。
- [x] 按 Ant Design 6 设计规范改版。机柜监控、任务队列、运行轨迹三视图完成，保留原生单页与离线启动。
- [x] 离线复验通过，Ruff、mypy、111 项测试、96.32% 总覆盖率。Chrome 验证 320、390、768、1080、1440 像素宽度及断线恢复、策略覆盖提示、队列、轨迹搜索与分页。预览见 reports/console_ant_desktop.png 和 reports/console_ant_mobile.png。
- [x] M12 宏模型、审批、调度和五个模板完成。Ruff、mypy 通过，166 项离线测试通过，覆盖率 94%。
- [x] M13 实时推送、急停、让路、档案和历史接口完成。Ruff、mypy 通过，173 项测试通过，覆盖率 95%。
- [x] M14 React、Ant Design 5、Vite 与静态托管完成。类型、构建、30 项接口测试通过。
- [x] M15 真 CLI + 八机 Mock + Playwright 完成，验证 SSE 重连和历史帧。1 次急停、1 次复位、0 次冲突及浏览器错误。
- [x] M16 操作指南、架构和验收记录已更新。Ruff、mypy、176 项测试、默认与 virtual 配置、前端类型及生产构建全部通过，覆盖率 95%。

## Weaver v2.1（2026-12-30）
- [x] 移除外部评测专用控制路径，统一使用软暂停。接入魔法布注册、租约、目录与原子挂卸，持久化机位载体和审批策略。
- [x] 接入哨兵帧、投影、裁切、避障巡检和节流推送。按动作关联独立前图、后图和单屏标注，重建全景视图和单机位指挥台。
- [x] 201 项测试通过，覆盖率 95%。真实 Provider 的 mock 后端与八机模拟网关联调通过。四份预览、验证边界与复现说明见 docs/DEV_PLAN.md 和 README.md。

## 默认待命（2026-12-31）
- [x] 默认与 virtual 均关闭自动巡航，补齐 CLI、环境变量、接口、SSE、健康状态和控制台。显式指令执行后返回待命。
- [x] 离线验证启动与重连、低电量、外部占用、遗留排队宏、告警、巡航开关和原子窗口撤回。Ruff、mypy、220 项测试、两组配置校验、TypeScript 和离线生产构建均通过。
- [x] 原 Dropdown 方案因菜单定位到视口外曾标记为 BLOCKED。改用顶栏内定位的 Menu 后，Playwright 实际点击软暂停与恢复通过。冷启动网关写入 0 次，浏览器错误和龙门冲突均为 0。

## P1：控制台减法 + 视频流 + 可配置 LLM 底座（2027-01-01）
- [x] 后端连根清理：`close_button()` 迁入 `vision/popup.py`；删除 `loop/brain.py`、`clients/ark.py`、`vision/fallback.py`、`ops/emergency_purge.py`；拔除 `MacroParser`/`RuleParser`/`/macros/parse`、`emergency-purge`、`telemetry-history`。
- [x] 可配置多协议 LLM 底座：`config.py` 新增 `LLMConfig` 及 `WEAVER_LLM_*` 环境变量快捷入口；新增 `clients/llm.py`（`openai_compatible` / `anthropic` / `gemini` / `mock` + 能力自适应 + 角色路由）；`store.py` 增量建表 `missions`、`brain_decisions`、`brain_proposals`、`tuning_experiments`、`llm_usage`；`GET /api/v1/brain/models` 脱敏返回。
- [x] 三档模式与双路视频流：新增 `POST /api/v1/racks/{rack_id}/mode`（`autopilot` 暂返 409）；新增 `GET .../sentry/stream.mjpg` 与 `GET .../slots/{slot_id}/stream.mjpg`（代理上游 MJPEG，无流回退缓存帧）；`loom-workspace` 无头默认相机帧率升至 10 FPS（`LOOM_VIRTUAL_CAMERA_FPS` 可覆盖）。
- [x] 前端减法与去 AI 味：顶栏单一命令栏 `CommandBar`（就地一行确认）、`队列` Modal、`回看` Drawer、全宽全景 MJPEG + 顶栏图层开关、紧凑 2 行 8 机位、正常折叠诊断、合并单行 `电源`、合并底栏 `链路正常`、移除全部成功 toast 与机器人浮球。
- [x] 验收全绿：`ruff check src tests`、`mypy src`（51 文件）、两组 `validate-config`、`pytest` 225 项（总覆盖率 92%）、`loom-workspace` 59 项（81 subtests）、前端 `typecheck`/`build`/Playwright E2E 全通（`startup_writes=0`、`errors=[]`、`collisions=0`、1600×980 与 1440×900 零滚动条、禁词与禁用元素 0）。
- [x] 双供应商零代码切换实证：火山方舟（`doubao-seed-2-1-lite-260915`，JSON 1068ms / 原生 Tool 1923ms / 视觉 1162ms）与 Colab T4（`Qwen/Qwen2.5-VL-3B-Instruct`，`tools=false` 提示词 JSON 回退，JSON 2680ms / Tool 1038ms / 视觉 2593ms）均通过；Colab 会话已销毁且 `colab sessions` 为空。
- [x] P1 界面与实测验收通过，完成阶段提交。

## P1 实测四项问题修复（2027-01-01）
- [x] **浏览器卡死 / HTTP/1.1 连接池耗尽**：新增共享上游连接的 `VideoHub`（`src/weaver/runtime/video.py`）与 `WS /api/v1/racks/{rack_id}/video/ws`（`source=sentry|slot|hand`），前端改为 `<LiveVideo />` WebSocket + `<canvas>` 渲染；原 `stream.mjpg` 改为复用同一 `VideoHub`。
- [x] **挂载魔法布点击无反应**：`Tools.tsx` 去掉 `<Form key={...}>` 重挂载，改为单实例 `Form.useForm()` + 切布 `resetFields()`，清洗可选空参数，并添加显式 `handleConfirm` 与弹窗内错误 `Alert`。
- [x] **断流白屏闪烁**：`SentryMonitor` 在线宽限由 2.5s 放宽至 6s；`<LiveVideo />` 常驻 `<canvas>` 保留末帧，断流/重连/离线时叠加半透明 Loading 胶囊 + 中文状态 + 重试按钮，带 4.5s 看门狗与退避重连，切源时清画布防止旧帧残留。
- [x] **“眼在手上”画质模糊**：单槽视口新增 `手眼流`（直连 `eye_in_hand`）；`loom-workspace/scripts/config.py` 将虚拟 `hand` 相机升级为 `1920×1080`、无头默认帧率调至 `6 FPS`（`LOOM_VIRTUAL_CAMERA_FPS` 可覆盖）；`rectify()` 改用 `cv2.INTER_CUBIC`，单槽裁切宽度由 240/280 升至 `360`（JPEG 质量 90）。
- [x] 复验：`ruff`、`mypy`（52 文件）、`pytest` 226 项、`loom-workspace` 59 项（81 subtests）、前端 `typecheck`/`build`/Playwright E2E（含快速切槽、切布挂载、`page.reload()` 不卡死）全部通过。

## P2：影子大脑 + 自然语言 Mission/Macro + 浸泡脚本（2027-01-01）
- [x] 后端只读影子大脑 `src/weaver/brain/{__init__,models,observer,parser,shadow}.py` 与 API `src/weaver/api/brain.py` 接入完成：`EventHub.hooks` 支持零浏览器监听，`RackObserver` 摘要去抖，`CommandParser` 无正则回退（503/422），`ShadowBrain` 全程 `shadow=True` 写库且零控制写入，支持 Mission 启停与重启恢复。
- [x] 工作区配置 `loom-workspace/scripts/config.py` 支持仅把 `WEAVER_LLM_BASE_URL`/`WEAVER_LLM_MODEL`/`WEAVER_LLM_API_KEY_ENV` 等非敏感引用写入 `.runtime/weaver.yaml`（不落盘密钥）。
- [x] 前端收敛 UI 接入完成：`CommandBar` 自然语言解析 + 就地一行 Mission 确认，顶栏仅在存在 `ACTIVE` Mission 时显示单个紧凑胶囊，`Swimlane` 抽屉新增顶部 `影子决策` 行并支持点击查看单行运维详情（按时间升序渲染并让最新标记置顶）。
- [x] 新增 `tests/test_shadow_brain.py` 与 `scripts/p2_shadow_soak.py`；修复 `scripts/verify_ui_v2.py` 的 `cameras.mjpeg_url` 占位符及 `VideoHub` URL 协议校验；修复 `CommandParser` / `ShadowBrain` 提示词缺显式 JSON 骨架导致 `json_object` 模式返回扁平字段的问题。
- [x] 验收全绿：`ruff`、`mypy`（58 文件）、两组 `validate-config`、`pytest` 232 项（总覆盖率 91%）、`loom-workspace` 59 项（81 subtests）、前端 `typecheck`/`build`/Playwright E2E 全通（`startup_writes=0`、`errors=[]`、`estops=1`、`resets=1`、`collisions=0`、1600×980 与 1440×900 零滚动条、禁词 0）。
- [x] 双模型实证通过：火山方舟（`doubao-seed-2-1-lite-260915`，Macro 1476.5ms / Mission 1517.8ms / Shadow Tick 2233.7ms，`all_shadow=true`）与 Colab T4（`Qwen/Qwen2.5-VL-3B-Instruct`，OpenAI 兼容服务，`exit code 0`）；Colab 会话已销毁且 `colab sessions` 为空。
- [x] P2 验收通过并完成阶段提交（`weaver` `c736435`，`loom-workspace` `d910ed1`）。

## P3：分级自主托管（2027-01-01）
- [x] 解锁 `run_mode="autopilot"` 并新增隔离执行桥 `src/weaver/brain/executor.py`：Tier 0 只读（`inspect_slot`）、Tier 1 托管自动执行（受 Mission 边界与硬件保护约束，写库 `shadow=False`）、Tier 2 高危提案（入库 `brain_proposals`，仅人工 `批准/驳回`）。
- [x] 新增单槽人工抢占让路（`human_yield_s` 默认 60s）、按需待审视觉 `画面复核`（严格只读建议，永不自动放行）；急停与 `CIRCUIT_OPEN` 告警强制将 `run_mode` 回落至 `standby`。
- [x] 前端收敛 UI：`rack-mode-switch` 按 `ready && brain.configured` 开放 `托管`；现有 `队列` Modal 与 `待审` 角标合并高危提案 `批准/驳回`；待审区新增 `画面复核` 与单行结论；泳道 `影子决策` 更名为 `大脑决策` 并用青色区分已执行记录。
- [x] 验收全绿：`ruff`、`mypy`（59 文件）、两组 `validate-config`、`pytest` **241 passed**（总覆盖率 **89%**）、Playwright E2E 全通（`startup_writes=0`、`errors=[]`、`estops=1`、`resets=1`、`collisions=0`、零滚动条、零禁词）。
- [x] 火山方舟（`doubao-seed-2-1-lite-260915`）真图 P3 实证通过（`inspect` `2038.8 ms` / `vlm_review` `1608.5 ms` `verdict=uncertain` / `autopilot_tick` `1745.9 ms` `["observe","propose_resume_slot"]`）。
- [x] Colab T4（`Qwen/Qwen2.5-VL-3B-Instruct`，完整 `src/weaver` 包零代码切换）真图 P3 实证通过（`inspect` `2422.7 ms` / `vlm_review` `1280.9 ms` `verdict=ok` / `autopilot_tick` `4642.9 ms` `["recommend_pause","propose_resume_slot"]`）；会话已销毁且 `colab sessions` 为空。
- [x] P3 验收通过并完成阶段提交（`weaver` `3f351d0`）。

## P4：闭环 `loom-arena` 调优（2027-01-01）
- [x] 新增 `src/weaver/clients/arena.py`、`src/weaver/brain/tuner.py`（硬边界钳位、关系约束、热更新、自动回滚与手动一键回滚）、`SchedulerConfig.motion_profile` 与 `gw.action(options=Options(profile=...))` 透传。
- [x] `storage/store.py` 补齐 `tuning_experiments` 持久化；`api/brain.py` 新增 `/brain/tuning/{status,experiments,apply,run}` 与 `.../rollback`；`loom-workspace/scripts/config.py` 仅在 `exam` 模式下注入 `arena_url`。
- [x] 前端收敛 UI：仅在 `arena_configured` 时于底栏显示 `闭环调优` 入口与命令栏快捷项，弹窗内展示当前参数、实验记录与一键 `回滚`。
- [x] 验收全绿：`ruff`、`mypy`（61 文件）、两组 `validate-config`、`pytest` **246 passed**（总覆盖率 **88%**）、`loom-workspace` **60 passed, 81 subtests passed**、前端 `typecheck`/`build`/Playwright E2E 全通（`startup_writes=0`、`errors=[]`、`estops=1`、`resets=1`、`collisions=0`、零滚动条、零禁词）。
- [x] 火山方舟（`doubao-seed-2-1-lite-260915`）调优建议实证通过（`clamp_notes=[]`、风险分与运维说明合规）；`colab sessions` 为空。
- [x] P4 验收通过并完成阶段提交（`weaver` `93ceece`，`loom-workspace` `4978a49`）。

## 初心对齐收尾（除 2 小时浸泡外全部补齐，2027-01-01）
- [x] `ArenaClient.wait_job()` 对齐真实 `loom-arena` 的 `phase`（`done`/`failed`）契约；`tuner.py` 增加 `start_capture` 4xx/异常自动回滚与可读 `RuntimeError`（映射 HTTP 503，不再抛 500）。
- [x] `ShadowBrain` 新增单轮上限的 2 步 `inspect_slot -> 复核决策` 循环（`max_inspect_rounds=1`）与 `autopilot` 下的 `recommend_tune` 自动调优触发及冷却（`auto_tune_cooldown_s=600`）。
- [x] `CommandBar` 长自然语言短语支持直接按 `Enter` 触发 `/brain/parse`，短词保持本地快捷匹配。
- [x] 单测扩充与全量验证：`ruff`、`mypy`（61 文件）、`pytest` 252 项（除已修复导入名的一条外 251 过，修复后 `test_autopilot_brain.py`+`test_arena_tuning.py` 19/19 全过）、`brain/executor.py` 覆盖率 **48% → 92%**、`clients/arena.py` **47% → 89%**、`brain/tuner.py` **71% → 84%**；Playwright E2E（含直接回车自然语言解析）全通。
- [x] 真实 `exam` 全栈闭环实测通过：`loom.ps1 up -Mode exam` 六服务全 `Ready`，`arena_configured=true`，`loom-arena` `demo` 真实基线/候选卷 → `weaver` 读取真实风险分 `21.523` (`PASS`) → `KEPT` → `rollback` 恢复 `[4, 7]` → 非真人基线采集返回 `503 考场采集失败: 请选择真人录制的标准卷。` 并自动回滚 → `loom.ps1 down` 无超时优雅退出、端口全部释放。

## 真安卓魔法布闭环（`-Android` / ADB，2027-01-02）
- [x] 上游与编排修复（经用户授权）：`virtual-loom-3d/backend/src/virtual_loom/world.py` 在标定同步 `PUT` 未传 `adapter_type`/`adapter_target`/`adb_serial`/`mock_mode` 时保留现有设备适配器，防止重标定将真安卓洗回白底靶纸；`loom-workspace/scripts/android_bridge.py` 按本地 APK SHA-256 自动覆盖安装更新后的魔法布 APK。
- [x] Weaver 标定与策略适配：`src/weaver/vision/calibrator.py` 新增惰性 `lit_170` 内环封闭通道（`cv2.erode` 指定 `borderValue=0`）并校验核心区 UI 纹理与无死黑遮挡，兼容真安卓 `playground/whack` 与 `playground/canvas` 深色内屏；`src/weaver/policies/magic_cloth.py` 为 `WhackPolicy` 增加避红叉过滤与街机/结算引导，在 `qq` + `adb` 下放宽 `y_max=0.95` 以触达底部表情工具栏并提示避开输入法/手写笔弹窗；`src/weaver/macros/skills.py` 优化 `send_message` 消息页进群与聊天页开贴纸引导；`src/weaver/brain/shadow.py` 增加按 `cloth_route` 匹配原生玩法的提示。
- [x] 离线校验全绿：`virtual-loom-3d` 适配器单测 **11 passed**、`loom-workspace` **61 passed, 81 subtests passed**、`weaver` `ruff`/`mypy`（62 文件）/两组 `validate-config`/`pytest -q --cov=weaver` **267 passed**（总覆盖率 **90%**）。
- [x] 真安卓端到端与托管实测通过：`phone_01`（`emulator-5554`, `cloth_backend="adb"`）全部 7 个路由（`demo_social/feed`、`playground/{whack,cards,canvas,hub}`、`qq/{messages,chat}`）重标定与业务宏 **16/16 COMPLETED**（肉眼确认打地鼠真实得分 `0000→0010`、画布真实荧光成线、QQ 消息页避开搜索框进群聊、QQ 聊天页点开 `y=0.94` 笑脸贴纸抽屉）；随后开启 `autopilot` 混跑 130 秒（`phone_01` 真安卓 + `phone_02`/`phone_03` 虚拟）**0 故障、0 失败、0 大脑错误**，优雅停栈并释放全部端口。
