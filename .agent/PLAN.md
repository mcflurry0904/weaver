# PLAN.md - Weaver 全局大脑分阶段实施路线（P1 -> P4）

## 总原则
- **内核丰富、交互收敛**：底层执行内核（仲裁器、调度器、FSM、温控、熔断、标定）保持 100% 确定性安全兜底；界面保留 Ant Design 5 风格，去 AI 味、零聊天抽屉、尽量零滚动条。
- **连根拔起、不留包袱**：不再保留废弃功能的兼容代码或开关；每阶段合入即生效，一次只做一个阶段，签收后进下一阶段。
- **LLM 协议无关可配置**：统一走 `weaver/clients/llm.py`（`openai_compatible` / `anthropic` / `gemini` / `mock`），支持能力声明、角色路由与故障回退。

## P1：控制台整体减法 + 视频流体验优化 + 后端清旧与可配置 LLM 底座（当前阶段）
1. **后端连根清理**：
   - 将 `close_button()` 迁入 `src/weaver/vision/popup.py` 并更新 `macros/review.py`。
   - 删除 `src/weaver/loop/brain.py`、`src/weaver/clients/ark.py`、`src/weaver/vision/fallback.py`。
   - 拔除 `#R5`：`MacroParser`、`RuleParser`、`MacroEngine.parse`、`POST /api/v1/macros/parse`。
   - 拔除 `#H7`：`src/weaver/ops/emergency_purge.py`、`POST .../emergency-purge` 与能力标志。
   - 拔除 `#M6`：`GET .../telemetry-history`、`StateStore.history`、`timeline.history`。
2. **后端新底座**：
   - `config.py` 新增 `LLMConfig`（`providers / models / routing`）及环境变量极简入口。
   - 新增纯 `httpx` 多协议 `src/weaver/clients/llm.py`（4 协议适配、能力自适应、角色路由、预算统计入库）。
   - `storage/store.py` 增量建表：`missions`、`brain_decisions`、`brain_proposals`、`tuning_experiments`、`llm_usage`。
   - 新增 `RunMode` 三档契约（`standby / cruise / autopilot`）与 `POST /api/v1/racks/{rack_id}/mode`（P1 中 `autopilot` 返回 409）。
   - 新增 `GET /api/v1/brain/models`（仅返回脱敏模型目录与能力）。
   - 新增双路 MJPEG 视频流：`GET .../sentry/stream.mjpg` 与 `GET .../slots/{slot_id}/stream.mjpg`（代理上游流，无流时自动回退哨兵缓存帧），保持后台 `sentry_hz` 间隔采样与观测解耦。
   - `loom-workspace/scripts/config.py` 将无头虚拟相机默认帧率提升至 10 FPS（可由 `LOOM_VIRTUAL_CAMERA_FPS` 覆盖），`.env.example` 补充厂商无关 LLM 变量示例。
3. **前端整体减法与视频流体验**：
   - 顶栏：单机柜纯文本、状态去重、唯一命令输入条（`CommandBar`，支持快捷跳转/宏就地一行确认/常用操作）、`队列` Modal 按钮、三段模式切换（`待命 / 巡航 / 托管`）、安全菜单仅保留软暂停。
   - 左侧栏：单行 `全景台面`、删除冗余标题、8 机位压缩为 2 行（无进度条与 `web_mock` 标签）。
   - 中间主舞台：单行机位头、实时 MJPEG 视频流（去除画面左上角遮挡浮标）、右上角 `回看 (N)` 打开抽屉替代常驻时间轴、空闲单行统计、视觉诊断正常折叠/异常展开、电量/温度/控制合并为紧凑 `电源` 行（删除折线图）。
   - 右侧操作栏：压扁载体区、去机器人图标与 AI 文案（`机位指令` / `参与自动 / 仅人工` / `单步 / 半托管 / 全托管`）、移除自然语言文本框与 JSON 弹窗。
   - 全景哨兵：去掉右侧栏与重复魔法布服务列表，3 个图层开关收进顶栏，全宽显示实时 MJPEG 俯视图。
   - 底栏：合并 `链路正常`（异常点名）+ 龙门坐标 + 魔法布服务 + 多机时间泳道。
   - 全局：移除所有成功类 `message.success` toast，清零 `.floating`/`.bubble`/`.bot` 及死 CSS，1600×980 与 1440×900 尽量零滚动条。
4. **验收与双模型实证**：
   - 离线单测 + Playwright E2E + 6 张基准截图落盘至 `artifacts/p1_baseline/`。
   - 同一套 `LLMRouter` 仅改配置分别通过火山方舟（`openai_compatible`）与 Colab T4 开源视觉模型验证（用完即停，零残留）。

## P2：影子大脑（只观测、只记录、零控制写入）
- 事件防抖合并与低频心跳、自然语言 → 顶栏就地一行 Mission 确认、多机泳道决策行（单句理由）。
- 在 `dev` 8 槽栈挂真实模型连续运行 ≥ 2 小时，零控制副作用，抽查签收。

## P3：分级托管闭环（放开控制面执行权 + 按需看图 + 精细让权）
- 开启 `Autopilot`、经 `RackArbiter` 仲裁的只读近拍 `inspect_slot`、单槽人工抢占让权、按需 VLM 代审 `hitl_assisted` 与高风险提案并入队列。

## P4：考场（`loom-arena`）受控闭环调参
- `exam` 模式注入 `arena_url`、调度参数运行时热调与安全区间夹紧回滚、Gateway `options.profile` 透传、受控分段实验。
