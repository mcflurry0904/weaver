# PLAN.md - 多机调度与 Web 管理面分阶段路线（M6 -> M11）

## M6：上游只读核对、依赖扩展与 SQLite 持久化
1. 只读核对 `../loom-gateway`（电源/遥测/复位接口及 WS 事件格式）与 `../virtual-loom-3d`（多槽位启动与混配方式）。若上游未实现电源控制路由，在 `GatewayClient` 中实现能力探测与 `404/405/501` 优雅降级，严禁修改上游。
2. 在 `pyproject.toml` 增补 `aiosqlite`、`fastapi`、`uvicorn`；扩展配置（支持 `WEAVER_API_PORT`、`LOOM_GATEWAY_URL` 等环境变量优先覆盖，兼容平级 `../loom-workspace`）。
3. 实现 `src/weaver/storage/store.py`（SQLite 异步持久化）及完整单测。

## M7：多槽位独立 FSM 与机柜仲裁器
1. 实现 `src/weaver/scheduler/fsm.py`（状态：`IDLE / ACTIVE_SESSION / COOLDOWN / CALIBRATION_DRIFT / THERMAL_THROTTLE / PAUSED / FAULTED`），确保单槽漂移重标定或故障完全隔离。
2. 实现 `src/weaver/scheduler/arbiter.py`（按 `rack_id` 独享异步锁，杜绝内部并发撞 `409 RACK_BUSY`，支持 `CRITICAL > HIGH > NORMAL` 优先级抢占）。
3. 编写 `tests/test_slot_fsm_and_arbiter.py` 验证隔离性与抢占顺序。

## M8：抗全局互斥调度器（AntiMutexScheduler）
1. 实现 `src/weaver/scheduler/anti_mutex.py`：
   - 活跃子集控并发（默认 8 槽位中保持 2~3 台活跃并轮换）。
   - 会话突发优先（单机连续 2~4 步自然操作，打破 1->2->...->8 接力棒波形）。
   - 跨槽位非均匀退避（高于纯空移下界，支持固定 `seed` 复现）。
   - 新鲜度门禁（排队超过 `max_intent_age_ms=2000ms` 丢弃旧坐标并强制重新观察）。
2. 编写 `tests/test_anti_mutex_scheduler.py`，用确定性种子输出并断言统计指标。

## M9：能源温控守护与告警熔断器
1. 实现 `src/weaver/ops/power_thermal.py`（30%–80% 滞回充电、同柜最大并发充电数限制、>=42°C 停充休眠 / <=36°C 恢复）与 `src/weaver/ops/circuit_breaker.py`（`hardware.alarm` / `409 RACK_ALARMED` 立即冻结 → 有限次 `POST .../reset` 受控复位 → 连续失败进入 `CIRCUIT_OPEN` 熔断）。
2. 补齐 WS 遥测消费与断线重连，编写 `tests/test_power_thermal_and_breaker.py` 覆盖全分支。

## M10：多机编排运行时、`:8790` FastAPI、单页 Web 控制台与 CLI
1. 实现 `src/weaver/runtime/orchestrator.py`，串联 WS 监听、Tier 0 哨兵、调度器、仲裁器、执行闭环与运维守护。
2. 实现 `src/weaver/api/app.py`（默认 `127.0.0.1:8790`）：
   - REST 接口：`/health`、`/api/v1/racks`、`/api/v1/racks/{rack_id}`、`/slots`、`pause/resume`（机柜与单槽）、`reset-breaker`、`/tasks` 任务注入、`/api/v1/traces`、`/api/v1/slots/{slot_id}/latest-overlay.png` 与 `/api/v1/traces/{trace_id}/artifacts/{filename}`（严格防路径穿越）。
   - 零构建 Web 控制台（`GET /`）：单文件纯原生 HTML/CSS/JS（不依赖外网 CDN），支持展示机柜熔断态与队列、8 槽位卡片（状态/电量/温度/最近 trace）、启停按钮、注入测试任务、解除熔断、刷新查看最新视觉叠图。
3. 扩展 `src/weaver/cli.py` 新增 `weaver serve`，编写 `tests/test_admin_api.py`（覆盖全部 API、安全路径校验与 Web 页面返回）。

## M11：8 槽位 E2E 验收、真实 3D 联调与晨报收口
1. 编写并跑通 `tests/test_phase2_multi_slot_e2e_mock.py`：8 槽位混跑 `target_grid` 与 `feed_scroll`，单次连续运行覆盖零内部 409、高优抢占、单槽漂移自愈隔离、30%~80% 错峰充放电、超温休眠恢复、告警复位与彻底熔断、`:8790` API 与叠图拉取。
2. 新增 `scripts/acceptance_phase2.py` 与 `scripts/virtual.ps1 -Headless -Scenario phase2`（测试脚本与业务代码严格隔离，避免冲突占用已运行的本地端口），实跑真实 `virtual-loom-3d` + `loom-gateway` 多槽位联调并记录实测数据。
3. 编写离线一键复验脚本 `scripts/verify_multislot.ps1`，更新 `README.md`、`docs/ARCHITECTURE.md`、`docs/DEV_PLAN.md`，输出 `reports/multislot_summary.md` 并最终提交。
