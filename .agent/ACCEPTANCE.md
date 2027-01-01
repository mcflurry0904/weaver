# ACCEPTANCE.md - P2 验收清单（影子大脑 + 自然语言 Mission/Macro + 2 小时浸泡验证）

核心不变量：
- **零控制写入**：`ShadowBrain` 只观察、只建议、只记录 `brain_decisions(shadow=1)`，不持有 `RackArbiter`、`GatewayClient`、`MacroEngine.enqueue/decide`、`cloths/proxy` 或 `set_auto_cruise` 句柄。
- **收敛、去 AI 味 UI**：不新增面板/抽屉/聊天框，不显示置信度百分比、推理链或成功 toast，在 `1600×980` 与 `1440×900` 下零滚动条。

完成后逐项核对并在报告中如实给出结果与截图链接：

1. **静态与离线单测全绿**：
   - `ruff check src tests` 退出码 0。
   - `mypy src`（strict）退出码 0。
   - `pytest -q --cov=weaver --cov-report=term-missing` 全部通过（含新增 `tests/test_shadow_brain.py`）。
   - `loom-workspace` 的 `pytest -q scripts/test_workspace.py` 退出码 0。
2. **影子大脑核心不变量**：
   - `EventHub` 支持后台 `hooks`，零浏览器连接时也能收到事件。
   - `RackObserver` 摘要哈希对细微抖动（±1% 电量、±0.3°C、ms 时间戳）稳定，状态未变时跳过 LLM 调用。
   - `CommandParser` 通过 `llm.complete("router", ...)` 解析自然语言为 `macro` 或 `mission`，无正则回退；未配置 LLM 返回 `503`；目录不可用技能返回 `422`。
   - `ShadowBrain` 全程 `shadow=True` 写库、零控制写入、LLM 异常优雅降级、支持 Mission 启停与重启恢复。
   - `clean_ops_text()` 过滤第一人称/AI/✨/置信度/多余换行，运维日志语气收敛。
3. **API 契约齐全**：
   - `GET /api/v1/racks/{rack_id}/brain/status`
   - `POST /api/v1/racks/{rack_id}/brain/parse`（200 / 422 / 503）
   - `POST /api/v1/racks/{rack_id}/brain/tick`
   - `GET /api/v1/racks/{rack_id}/brain/decisions?limit=100&seconds=300`
   - `GET /api/v1/racks/{rack_id}/missions`
   - `POST /api/v1/racks/{rack_id}/missions`（201）
   - `POST /api/v1/racks/{rack_id}/missions/{mission_id}/stop`
4. **前端收敛 UI 与 Playwright E2E**：
   - `CommandBar` 支持自然语言解析，`macro` 走原有一行确认，`mission` 走就地一行可编辑确认（无弹窗）。
   - 顶栏仅在存在 `ACTIVE` Mission 时显示单个紧凑胶囊（含倒计时、悬停详情、内联 `×` 停止）。
   - 底部 `Swimlane` 抽屉仅新增顶部一行 `影子决策`，点击时间点标记显示单行运维详情。
   - `npm --prefix frontend run typecheck`、`npm --prefix frontend run build`、`npm --prefix frontend run test:e2e` 全绿。
   - `1600×980` 与 `1440×900` 零滚动条、零禁用词（`\b(AI|Agent|HITL)\b|✨|置信度|让我`）、零控制写入、零错误。
   - 截图落盘 `artifacts/p2_baseline/` 并经人工视觉核对。
5. **双模型影子大脑实证**：
   - 同一套 `CommandParser` + `ShadowBrain` 零代码切换，分别通过：
     - 火山方舟（`openai_compatible`）。
     - Colab T4（`Qwen/Qwen2.5-VL-3B-Instruct`），结束后无条件 `colab stop` 且 `colab sessions` 为空。
   - 无任何密钥泄露。
6. **2 小时浸泡脚本就绪**：
   - `scripts/p2_shadow_soak.py` 支持可配置 `--minutes`（默认 120）与 `--start-mission`，输出 `artifacts/p2_shadow_report.md`，审计零控制写入与零禁用词。
