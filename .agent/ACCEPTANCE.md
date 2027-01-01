# ACCEPTANCE.md - P4 验收清单（闭环 `loom-arena` 调优 + `options.profile` 透传）

核心不变量：
- **仅在 `exam` 模式注入 `arena_url`**：`loom-workspace/scripts/config.py` 只在 `mode == "exam"` 且启用 `loom-arena` 时将 `arena_url` 写入 `.runtime/weaver.yaml`；未配置时调优接口返 `503`，前端底栏不显示入口。
- **硬边界钳位与自动回滚**：所有热调优 `SchedulerConfig` 参数必须经过 `TUNABLE_BOUNDS` 钳位与关系校验（`burst_min <= burst_max`、`cooldown_ms <= cooldown_max_ms`、`intra_burst_min_ms <= intra_burst_max_ms`）；风险分（`total_score`）变差、`verdict == "HIGH_RISK"` 或超过 `max_arena_score` 时必须自动回滚（`ROLLED_BACK`）。
- **UI 收敛与去 AI 味**：底栏仅在 `arena_configured` 时显示单个 `闭环调优` 入口按钮，弹窗内展示当前参数、实验记录（基线分/候选分/Δ/状态）与一键 `回滚`；零禁词（`\b(AI|Agent|HITL|Eval)\b|loom-arena|✨|置信度|让我`）、`1600×980` 与 `1440×900` 零滚动条。

完成后逐项核对：
1. `ruff check src tests scripts/p2_shadow_soak.py`、`mypy src`（strict）、两组 `validate-config` 全绿。
2. `pytest -q --cov=weaver` 全绿（含新增 `tests/test_arena_tuning.py`）。
3. `loom-workspace` `pytest -q scripts/test_workspace.py` 全绿（含 `exam` 注入 `arena_url`、`dev` 不注入断言）。
4. 前端 `typecheck` + `build` + `scripts/verify_ui_v2.py` 全绿（含 `闭环调优` 弹窗、实验 `KEPT`、一键 `回滚`、`01_tuning_modal.png` 视觉核对）。
5. 火山方舟（`doubao-seed-2-1-lite-260915`）真模型调优建议 `propose_patch()` -> 钳位校验通过；`colab sessions` 保持为空。
