# ACCEPTANCE.md - 多机调度与 Web 管理面验收清单

完成后逐项自检并在 `reports/multislot_summary.md` 中如实汇报：

1. **零回归破坏**：`ruff check src tests`、`mypy src`、全量 `pytest`（原有 98 条 + 本轮新增单测与 8 槽位 Mock E2E）、`weaver validate-config`、`weaver validate-config --preset virtual` 全部退出码 0；核心模块行覆盖率 `>= 85%`。
2. **既有验收保持全绿**：`.\scripts\verify_overnight.ps1` 与 `.\scripts\virtual.ps1 -Headless -Scenario all` 保持通过。
3. **8 槽位 Mock E2E 指标齐全**：明确列出活跃并发峰值、会话突发统计、内部 409 次数（目标 0）、高优抢占验证、单槽漂移隔离结果、电量滞回区间、温控降载恢复、告警复位与熔断结果。
4. **`:8790` API 与 Web 控制台可用**：全部管理接口、路径穿越拦截、叠图 PNG 直出及 `GET /` 单页控制台通过自动化测试（零 Node/前端构建依赖）。
5. **真实 3D 多槽位实测**：`.\scripts\virtual.ps1 -Headless -Scenario phase2` 通过（如实汇报实际拉起的槽位数、执行轮数及 `:8790` 查询结果）。
6. **边界与零消耗红线**：
   - 未修改任何上游仓库（`../loom-gateway`、`../virtual-loom-3d`、`../loom-motion`、`../loom-eval`、`../loom-workspace`）。
   - `src/weaver/` 零读取物理真值、零 `if virtual else hardware`。
   - 本轮未调用任何付费火山 API、未启动任何 Colab 会话、无任何密钥泄露。
