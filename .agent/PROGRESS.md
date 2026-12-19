# PROGRESS.md - 多机调度与 Web 管理面进度

状态标记：`[ ]` 未开始 | `[~]` 进行中 | `[x]` 已完成 | `[!]` BLOCKED

- [x] M6：上游只读核对、依赖与配置扩展、SQLite 持久化 + 单测
- [x] M7：多槽位独立 FSM 与 RackArbiter 仲裁器 + 单测
- [x] M8：AntiMutexScheduler 抗互斥调度器 + 统计单测
- [x] M9：PowerThermalGuard 能源温控 + AlarmCircuitBreaker 熔断 + 单测
- [x] M10：MultiSlotOrchestrator + `:8790` FastAPI + 零构建单页 Web 控制台 + `weaver serve` + 单测
- [ ] M11：8 槽位 Mock E2E + 真实 3D 多槽位联调 + `scripts/verify_multislot.ps1` + `reports/multislot_summary.md`

## 当前状态快照
- 基线提交：c2f32e2（98 tests passed）
- 本轮外部 API / Colab 预算：0（纯本地离线开发与验证）
- 当前里程碑：M10 完成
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
