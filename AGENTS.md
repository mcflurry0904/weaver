# Weaver Agent 交接指南

本仓库（`weaver`）是 Loom 生态的全局调度大脑、视觉闭环执行引擎与 Web 操控台。P1–P4 及 P4 后理念对齐收口已全部完成，接手前请先通读本文件和 [.agent/PROGRESS.md](.agent/PROGRESS.md)。

## 1. 架构速览（P1–P4 已交付）

- **确定性安全内核**（永不绕过）：
  - `src/weaver/scheduler/`：`arbiter.py`（`RackArbiter` 按柜原子锁与优先级抢占）、`anti_mutex.py`（`AntiMutexScheduler` 多槽抗互斥调度）、`fsm.py`（`SlotStateMachine` 单槽独立隔离）。
  - `src/weaver/ops/`：`power_thermal.py`（`PowerThermalGuard` 充电滞回与温控）、`circuit_breaker.py`（`AlarmCircuitBreaker` 告警熔断与受控复位）。
  - `src/weaver/vision/`：屏幕投影、四角标定、漂移/横梁遮挡检测、`popup.py`。
  - `src/weaver/macros/`：内置技能注册表、审批流与 `MacroEngine`。
  - `src/weaver/policies/`：`base.py`、`magic_cloth.py`、`web_mock_feed.py`、`web_mock_target.py`（各机位执行策略）。
  - `src/weaver/loop/runner.py`：单槽视觉闭环执行，透传 `Options(profile=...)`。
- **可配置 LLM 与全局大脑层**：
  - `src/weaver/clients/llm.py`：纯 `httpx` 多协议 `LLMRouter`，支持 `openai_compatible` / `anthropic` / `gemini` / `mock`，不绑定任何单一厂商或模型；按角色（`router` / `planner` / `vision`）路由并记录 `llm_usage`。
  - `src/weaver/clients/arena.py`：`loom-arena` 客户端（`total_score` 为风险分、越低越好；读取 `Desk.snapshot()` 的 `phase` 字段）。
  - `src/weaver/brain/`：`models.py`、`observer.py`、`parser.py`（自然语言 Mission/宏解析）、`shadow.py`（影子决策 + 有界两步 `inspect_slot -> re-decide` + `recommend_tune` 冷却触发）、`executor.py`（Tier 0/1/2 执行边界、人工抢占让权、按需 VLM 复核）、`tuner.py`（硬边界夹紧、考场闭环调优与失败/回归自动回滚）。
  - `src/weaver/cloths/`：`models.py`、`proxy.py`、`registry.py`、`switch.py`（魔法布 Provider 注册表与切布事务）。
  - `src/weaver/storage/`：`store.py`（SQLite 持久化）、`timeline.py`。
- **Web API、实时视频与事件层**：
  - `src/weaver/api/`：`app.py`（主应用与机柜/槽位基础接口，`console.html` 为 `frontend/dist` 未构建时的兜底提示页）、`v2.py`（宏队列/SSE/时间线/泳道）、`brain.py`（大脑状态、解析、Mission、提案审批、近拍、复核与闭环调优）、`cloths.py`（魔法布注册/心跳/挂载）、`sentry.py`（哨兵图像与视频流路由）。
  - `src/weaver/runtime/`：`orchestrator.py`（`MultiSlotOrchestrator`）、`sentry.py`、`video.py`（`VideoHub` + `WS /api/v1/racks/{rack_id}/video/ws`，MJPEG 兜底 `/sentry/stream.mjpg` 与 `/slots/{slot_id}/stream.mjpg`）、`events.py`（`EventHub` + SSE `GET /api/v1/events/stream`，含 `close()` 优雅退出钩子）。
- **前端操控台**：
  - `frontend/src/`：React 18 + TypeScript + Vite 6 + Ant Design 5，构建产物 `frontend/dist/` 由 FastAPI 直接托管。

## 2. 核心安全与 UI 硬约束

1. **安全边界**：
   - LLM/大脑**绝不直接下发像素点击**，绝不绕过仲裁锁、温控或熔断。
   - 三档运行模式：`standby`（待命，默认）/ `cruise`（确定性巡航）/ `autopilot`（分级托管）。
   - 单槽人工操作自动触发让权（`human_yield_s`）；急停或硬件告警强制回落 `standby`。
   - 考场调优（`tuner.py`）参数必须在硬边界内夹紧，采集异常或风险分退化自动回滚。
2. **已连根拔除（禁止重新引入）**：
   - `emergency-purge` / `UnarmedPurgeHook`
   - `POST /api/v1/macros/parse`、`RuleParser`、`MacroParser`
   - `GET .../telemetry-history`、`StateStore.history`
   - `src/weaver/clients/ark.py`、`src/weaver/loop/brain.py`、`src/weaver/vision/fallback.py`
3. **UI 收敛红线**：
   - 保持 Ant Design 5 风格，不引入悬浮聊天气泡或 AI 装饰性图标。
   - `1600×980` 与 `1440×900` 尽量零滚动条。
   - 禁用 AI 味文案（正则：`\b(AI|Agent|HITL|Eval)\b|✨|置信度|让我|loom-arena|评测让路`）。
   - 禁止 `.bot`、`.floating`、`.ant-message-success`。

## 3. 必跑验证命令（Windows `.venv\Scripts\*`）

```powershell
.\.venv\Scripts\ruff.exe check src tests scripts/p2_shadow_soak.py
.\.venv\Scripts\mypy.exe src
.\.venv\Scripts\weaver.exe validate-config --config config\weaver.yaml
.\.venv\Scripts\weaver.exe validate-config --preset virtual
.\.venv\Scripts\pytest.exe -q --cov=weaver
npm --prefix frontend run typecheck
npm --prefix frontend run build
.\.venv\Scripts\python.exe scripts\verify_ui_v2.py
```

- 端到端 UI 验收（`scripts/verify_ui_v2.py`）必须满足：`startup_writes=0`、`errors=[]`、`collisions=0`。
- 若只修改后端逻辑，至少跑完 `ruff`、`mypy`、`pytest -q --cov=weaver`。

## 4. 已知踩坑与工程铁律

- **不要传子包覆盖率**：Windows 下 `pytest --cov=weaver.brain.executor` 会触发 OpenCV/numpy 重复加载崩溃，覆盖率参数统一写 `--cov=weaver`。
- **无 `pytest-timeout`**：环境未安装该插件，不要传 `--timeout`。
- **上游与同级仓只读**：不要从 `weaver` 任务中修改 `loom-gateway`、`virtual-loom-3d`、`magic-cloth`、`loom-arena`、`loom-cog` 源码。
- **严禁泄露密钥**：任何日志、文档、代码或提交中绝不能出现真实 API Key（`VOLCENGINE_API_KEY`、`WEAVER_LLM_API_KEY`、`HF_TOKEN_FOR_CODEX` 等）。单测一律使用 Mock，不消耗真实额度。
- **Colab 算力保护**：如确需远程 GPU 实证，同时最多 1 个实例，结束/报错后必须 `colab stop` 并用 `colab sessions` 确认零残留。
- **`loom-arena` 约定**：`total_score` 为风险分（越低越好）；`Desk.snapshot()` 使用 `phase` 字段（`preparing`/`running`/`grading`/`done`/`failed`）；`mode="capture"` 需要真人录制的基线卷（`recorded_human`）。
- **文档与提交习惯**：用平实中文注释与提交信息；每次里程碑更新 `.agent/PROGRESS.md` 并做小颗粒度提交。
