# GOAL.md - Weaver Phase 2 多机调度与 :8790 Web 管理面

在保持现有全部测试（含 Phase 1 与前半夜 98 条测试）100% 通过、零消耗外部 API/Colab 算力的前提下，交付完整的多机调度与本地管理面：

1. **多槽位独立状态机与抗互斥调度**
   - 落地 `SlotStateMachine`（单槽故障/漂移隔离，不拖垮整柜）、`RackArbiter`（按 `rack_id` 独享锁与 `CRITICAL > HIGH > NORMAL` 高优抢占）和 `AntiMutexScheduler`（8 槽位中控活跃子集 2~3 台、会话突发 2~4 步、跨槽位非均匀退避、超时新鲜度门禁）。
2. **能源温控守护与硬件告警熔断**
   - 落地 `PowerThermalGuard`（30% 启充 / 80% 停充滞回 + 错峰并发充电上限、超温 >=42°C 停充休眠 / <=36°C 恢复）和 `AlarmCircuitBreaker`（`hardware.alarm` / `409 RACK_ALARMED` 立即冻结队列 → 最多 2 次受控复位 → 失败则彻底熔断挂起）。
3. **SQLite 持久化与 `:8790` FastAPI + 零构建单页 Web 控制台**
   - 使用 `aiosqlite` 持久化槽位状态、调度事件、电源温控日志、告警记录与 `trace_id` 审计流。
   - 新增 `weaver serve`，提供 `:8790` REST 管理接口 + 调试叠图 PNG 直出 + 零构建原生 HTML/CSS/JS 单页 Web 控制台（`GET /`，离线可用，不引入 Node/React/Vite）。
4. **多槽位离线压测与真实 3D 联调验收**
   - 完成 8 槽位完整 Mock E2E 压测与真实 `virtual-loom-3d` 无头多槽位验收，输出 `reports/multislot_summary.md` 与离线一键复验脚本 `scripts/verify_multislot.ps1`。
