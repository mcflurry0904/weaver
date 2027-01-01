# ACCEPTANCE.md - P3 验收清单（分级自主托管 + 高危提案 + 人工抢占让路 + 按需视觉复核）

核心不变量：
- **三级权限边界**：
  - Tier 0（只读）：`observe`、`noop`、`warn`、`inspect_slot`，零写入。
  - Tier 1（托管自动执行）：`recommend_macro`、`recommend_charge`、`recommend_pause`、`recommend_recalibrate`，仅在 `run_mode == "autopilot"`、未暂停/未熔断、且目标槽未处于人工抢占让路窗口内时执行，受 Mission 槽位/载体边界及 `PowerThermalGuard` 约束，写库 `shadow=False`。
  - Tier 2（高危提案）：`mount_cloth`、`unmount_cloth`、`stop_mission`、`resume_slot`，**永不自动执行**，一律入库 `brain_proposals(status="PENDING")` 并汇入现有 `队列` Modal 供人工 `批准/驳回`。急停与熔断复位始终仅允许人工操作。
- **人工抢占让路**：人工对某槽位执行控制（手控任务/宏/电源/暂停/恢复/档案/挂卸布）后，大脑在 `human_yield_s`（默认 60s）内自动让出该槽控制权，不影响其他槽位。
- **按需视觉复核**：`画面复核` 仅在待审态由人工点击触发，返回单行建议结论，**绝不自动放行**。
- **UI 收敛与去 AI 味**：不新增面板/抽屉/聊天框，零置信度百分比/推理链/成功 toast，`1600×980` 与 `1440×900` 零滚动条。

完成后逐项核对：
1. `ruff check src tests`、`mypy src`（strict）、两组 `validate-config` 全绿。
2. `pytest -q --cov=weaver` 全绿（含新增 `tests/test_autopilot_brain.py`）。
3. `loom-workspace` `pytest -q scripts/test_workspace.py` 全绿。
4. 前端 `typecheck` + `build` + `scripts/verify_ui_v2.py` 全绿（含托管切换、Tier 1 执行、Tier 2 提案入队与批准/驳回、`画面复核`、`大脑决策` 泳道、急停回落 `待命`、零滚动条、零禁词）。
5. `artifacts/p3_baseline/` 截图经视觉核对。
6. 双模型（火山方舟 + Colab T4 `Qwen/Qwen2.5-VL-3B-Instruct`）真图 `inspect_slot`、HITL `画面复核` 与托管决策 JSON 实证通过；Colab 会话销毁且 `colab sessions` 为空。
