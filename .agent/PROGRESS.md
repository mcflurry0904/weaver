# PROGRESS.md - 多机调度与 Web 管理面进度

## 2026-12-23 异构槽位
- [x] 核对 sentry、手眼、网关、调度和路由。现有滑动端点已按槽位换算，手眼画布、回读和弹窗仍使用固定比例。
- [x] 姿态异常单槽隔离、几何安检、等比例采样和触点安全区已接入。原标定和几何 14 项，手眼、业务、弹窗和遮挡 37 项通过。
- [x] 深浅底板、四机混合工作台和异常单槽隔离回归通过。首轮门禁 129 项通过。
- [x] 补四种原生分辨率重采样旧版页面、短屏标题位移回归。Ruff、mypy（37 个源文件）通过，pytest 134 项通过，覆盖率 96.29%。四机误差及复现命令见 docs/VISION_AND_CALIBRATION.md。

状态标记：`[ ]` 未开始 | `[~]` 进行中 | `[x]` 已完成 | `[!]` BLOCKED

- [x] M6：上游只读核对、依赖与配置扩展、SQLite 持久化 + 单测
- [x] M7：多槽位独立 FSM 与 RackArbiter 仲裁器 + 单测
- [x] M8：AntiMutexScheduler 抗互斥调度器 + 统计单测
- [x] M9：PowerThermalGuard 能源温控 + AlarmCircuitBreaker 熔断 + 单测
- [x] M10：MultiSlotOrchestrator + `:8790` FastAPI + 零构建单页 Web 控制台 + `weaver serve` + 单测
- [x] M11：8 槽位 Mock E2E + 真实 3D 多槽位联调 + `scripts/verify_multislot.ps1` + `reports/multislot_summary.md`

## 当前状态快照
- 基线提交：c2f32e2（98 tests passed）
- 本轮外部 API / Colab 预算：0（纯本地离线开发与验证）
- 当前里程碑：M11 完成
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
- M11 独立 Mock E2E 通过，峰值 3，24 个常规窗口，高优等待 157 ms，内部冲突 0，单槽漂移角点最大误差约 0.0354 mm，告警及温控断言通过。
- M11 原有 all 第一次在移开横梁时网关告警退出，已清场。
- M11 all 第二次通过，target、drift、feed 均成功。最大角点误差 0.538 mm、偏角 0.0093°，卡片位移 83.17 px。
- M11 phase2 首次新帧超时，保留 session-9a84b16b-ced8-4157-814f-f95fc60ef1c3 供排查。
- M11 phase2 第二次未通过，已清理进程，进入第三次。
- M11 phase2 第三次通过，8 槽 11 轮命中（7 点击、4 上滑），Web、遥测和 PNG 均通过。
- M11 verify_multislot.ps1 已实跑，默认和虚拟配置、Ruff、mypy、110/110、96.42% 总覆盖及 Chrome 交互均通过。
- M11 上轮 verify_overnight.ps1 已通过，只读本机轨迹和已归档的模型评测数据。
- M11 已更新 README、架构和验收记录，区分本轮实测和历史记录。
- M11 上一轮离线回归脚本与新增自动打开测试均通过，111 项全绿。五个平级目录均与 M6 对照一致，四个端口无残留。
- M11 晨报和三份 JSON 已逐项核对。最终离线复验通过，111/111，总行覆盖率 96.32%，Chrome 桌面和手机宽度操作通过。
- M11 完成八槽联调、离线复验和一键打开控制台。Ruff、mypy 通过，pytest 111 项通过。8 槽 11 轮均命中，单槽回归全绿。

## 收尾核对
- 六项全部通过，无 BLOCKED 项。分阶段提交为 53354df、d3e5f32、059c306、126a8a4、a796bdd、66b3d12。
- 实测和一键命令见 reports/multislot_summary.md。测试结束后无本轮服务留在后台。
- 真实火山请求新增 0，Colab 操作 0。对照通过的上游目录为 loom-gateway、virtual-loom-3d、loom-motion、loom-eval、loom-workspace。

## Web 控制台改版
- [x] 关闭 loom-workspace，确认 8760、8761、8770、8790、8800、8801 均已释放。
- [x] 按 Ant Design 6 设计规范改版。机柜监控、任务队列、运行轨迹三视图完成，保留原生单页与离线启动。
- [x] 离线复验通过，Ruff、mypy、111 项测试、96.32% 总覆盖率。Chrome 验证 320、390、768、1080、1440 像素宽度及断线恢复、策略覆盖提示、队列、轨迹搜索与分页。预览见 reports/console_ant_desktop.png 和 reports/console_ant_mobile.png。
- [x] M12 宏模型、审批、调度和五个模板完成。Ruff、mypy 通过，166 项离线测试通过，覆盖率 94%。
- [x] M13 实时推送、急停、让路、档案和历史接口完成。Ruff、mypy 通过，173 项测试通过，覆盖率 95%。
- [x] M14 React、Ant Design 5、Vite 与静态托管完成。类型、构建、30 项接口测试通过。
- [x] M15 真 CLI + 八机 Mock + Playwright 完成，验证 SSE 重连和历史帧。1 次急停、1 次复位、0 次冲突及浏览器错误。
- [x] M16 操作指南、架构和验收记录已更新。Ruff、mypy、176 项测试、默认与 virtual 配置、前端类型及生产构建全部通过，覆盖率 95%。
