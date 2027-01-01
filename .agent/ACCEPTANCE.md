# ACCEPTANCE.md - P1 验收清单（减法基准 + 视频流 + 可配置 LLM 底座）

完成后逐项核对并在报告中如实给出结果与截图链接：

1. **静态与离线单测全绿**：
   - `ruff check src tests` 退出码 0。
   - `mypy src`（strict）退出码 0。
   - `pytest -v --cov=weaver --cov-report=term-missing` 全部通过，核心模块行覆盖率 `>= 85%`。
   - `weaver validate-config` 与 `weaver validate-config --preset virtual` 退出码 0。
   - `loom-workspace` 的 `pytest scripts/test_workspace.py` 退出码 0。
2. **废弃功能连根拔起**：
   - `src/weaver/loop/brain.py`、`src/weaver/clients/ark.py`、`src/weaver/vision/fallback.py`、`src/weaver/ops/emergency_purge.py` 已删除。
   - `MacroParser` / `RuleParser` / `POST /api/v1/macros/parse`、`POST .../emergency-purge`、`GET .../telemetry-history`、`StateStore.history`、`timeline.history` 无残留引用。
   - `close_button()` 已迁入 `src/weaver/vision/popup.py`。
3. **可配置 LLM 底座与审计表**：
   - `weaver/clients/llm.py` 支持 `openai_compatible`、`anthropic`、`gemini`、`mock` 四种协议、能力自适应（`tools=false` 提示词 JSON 回退、`vision=false` 跳过/报错）、角色路由与故障回退、预算入库 `llm_usage`。
   - `GET /api/v1/brain/models` 返回安全脱敏清单，绝不包含任何 API Key。
   - `weaver.db` 增量建表：`missions`、`brain_decisions`、`brain_proposals`、`tuning_experiments`、`llm_usage`。
4. **双路实时视频流与采样解耦**：
   - `GET /api/v1/racks/{rack_id}/sentry/stream.mjpg` 与 `GET /api/v1/racks/{rack_id}/slots/{slot_id}/stream.mjpg` 可用，上游无 MJPEG 时自动回退缓存帧。
   - 后台 `sentry_hz` 间隔采样与观测逻辑保持解耦不变。
5. **前端减法、零滚动条与去 AI 味门禁（Playwright E2E）**：
   - `npm --prefix frontend run typecheck`、`npm --prefix frontend run build`、`npm --prefix frontend run test:e2e` 全绿。
   - `1600×980` 和 `1440×900` 下 `documentElement`、`.radar`、`.slots`、`main`、`.tools` 无滚动条。
   - 可见文案零禁用词（`\b(AI|Agent|HITL)\b|✨|置信度`），无 `.bot` / `.floating` 元素，无成功类 `.ant-message-success` toast。
   - 6 张 P1 基准截图落盘至 `artifacts/p1_baseline/` 并经自检与用户签收。
6. **双供应商零代码切换实证**：
   - 同一套 `weaver.clients.llm.LLMRouter` 仅靠修改配置，分别通过：
     - 火山方舟（`openai_compatible`，`VOLCENGINE_API_KEY`）结构化文本 + 工具调用 + 看图。
     - Colab T4 开源视觉模型（`Qwen2.5-VL-3B-Instruct`，OpenAI 兼容服务）验证，完成后 `colab stop` 且 `colab sessions` 为空。
   - 无任何密钥泄露。
