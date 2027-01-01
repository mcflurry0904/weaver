# Weaver 验收记录

## 静默待命验收（2026-12-31）

- Ruff、mypy、220 项 pytest、默认和 virtual 配置校验、TypeScript、离线 Vite 构建全部通过。启动参数覆盖优先级、旧任务重启挂起、外部占用、低电量、WS 重连、巡航撤回和急停均有离线回归。
- 真实 `weaver serve` 与本地八机模拟网关、mock 后端的魔法布服务联调。冷启动网关写请求 0 次，八槽都显示待命。Playwright 验证手控、全局巡航启停、动态宏待审放行、回到待命、急停复位、软暂停恢复和 SSE 重连。浏览器错误和龙门冲突均为 0。启动截图见 `artifacts/standby.png`，控制台联调日志见 `artifacts/standby_ui.log`。未接入实体机柜或付费模型。

## Weaver v2.1 验收（2026-12-30）

- 后端通过 Ruff、mypy、默认和 virtual 配置校验。201 项测试通过，行覆盖率 95%。八槽并发回归首次运行超时，单独复测和整套复测都保持原 25 秒时限。Windows 复测仅对测试进程请求正常执行速度，限制 OpenCV 和 BLAS 的线程数。
- 前端通过 TypeScript 与离线 Vite 构建，产物由 FastAPI 托管。Playwright 在 1600×980 验证八槽投影、横梁遮挡、避障巡检、裁切、策略持久化、分镜、队列、急停和复位、泳道与 SSE 重连。预览在 `artifacts/ui_v2_1_preview/`。
- 真实 magic-cloth Provider 使用 mock 后端，上报四块布匹并续租。phone_01 挂载 playground，选 whack、seed 42、theme pool。下发 play_whack，单步确认后读取同一 trace 的两张 360×800 图，计数从 05 增至 06。挂卸均返回 200。最后一轮收尾时 Provider 报告一次连接重试，最终注销成功，注册表为空。浏览器错误和龙门冲突均为零。画面与动作来自八机模拟网关，本轮未接入 ADB 或实体设备。

## Weaver v2 验收（2026-12-29）

| 里程碑 | 核对范围 | 门禁 |
| --- | --- | --- |
| M12 | SQLite 增量建表、五个技能、审批与新鲜度、重启保护 | Ruff、mypy、166 项测试 |
| M13 | ASGI、SSE、占锁急停和去噪 | Ruff、mypy、173 项测试 |
| M14 | React 18、Ant Design 5、Vite 和静态入口 | typecheck、build、30 项管理接口测试 |
| M15 | 真 CLI、本地 HTTP/WS、八机模拟画面、Playwright | 1440×900，浏览器错误 0，急停和复位各 1，龙门冲突 0 |
| M16 | 旧库迁移、并发复位与急停、延迟的 WS 告警、操作说明 | Ruff、mypy、176 项测试、两组配置校验、TypeScript 和生产构建全部通过 |

本轮 Python 行覆盖率 95%。宏引擎 97%，审批 95%，编排器 95%，仲裁器 100%，v2 API 98%，事件通道 100%，存储 92%，标定 87%。Windows 后台节能限速时，部分依赖真实时钟的测试曾超时。复验仅对本次测试进程请求正常执行速度，并限制数值库线程数。原有测试、时钟和安全时限均未调整。

## Wave 2 本轮复验（2026-12-20）

从 c2f32e2 的 98 项测试开始。每个里程碑均执行 Ruff、mypy 和全量 pytest。

| 里程碑 | 本次核对和补充 | 累计通过 |
| --- | --- | ---: |
| M6 | 工作区端口和网关覆盖，按机柜隔离审计查询 | 100 |
| M7 | 同柜多入口共用锁，单槽连续失败后隔离 | 102 |
| M8 | 固定种子复现、会话中断与 2000 ms 过期边界 | 104 |
| M9 | 部分遥测、错峰充电、断线冻结和复位上限 | 106 |
| M10 | 原生控制台、队列详情、跨柜和路径检查、漂移重试 | 110 |
| M11 | 八槽连续运行、真实 3D 回归、实际监听后打开控制台 | 111 |

用 `.\scripts\verify_multislot.ps1` 离线复验，运行条件和分开启动 3D 的命令见 [README](../README.md)。本轮 3D 读入 matrix_8，在验收目录生成临时配置，俯视 2 fps、手眼 4 fps，画面分辨率不变。8 槽共 11 轮验证通过。详见[晨报和数据](../reports/multislot_summary.md)。

## Phase 2 多槽调度与运维（早期记录）

| Milestone | 验收内容 | 累计测试 |
| --- | --- | ---: |
| 6 | 只读核对上游、扩展配置、SQLite 并发写入和重启恢复 | 53 |
| 7 | 独立 FSM、按机柜互斥、冻结和优先级抢占 | 56 |
| 8 | 可复现会话轮换、非均匀退避、过期任务重新观察 | 58 |
| 9 | 充电滞回、配额、温控、协议降级、WS 重连、受控复位和持久熔断 | 64 |
| 10 | 运行时、FastAPI、管理命令、PNG 白名单及路径防护 | 72 |
| 11 | 8 槽连续 Mock、REST 告警、守护降级、后台异常、真实 matrix_8 与 Phase 1 回归 | 77 |

### 离线复现

```powershell
pytest -q -s tests/test_phase2_multi_slot_e2e_mock.py tests/test_anti_mutex_scheduler.py
```

固定种子下 300 步产生 101 个会话块，150 mm 槽距的等待值为 530 至 1133 ms，均高于 500 ms 机械下界。连续 Mock 使用本机 HTTP/WS、合成 JPEG、真实 Runner 及进程内 ASGI 管理面。为缩短测试单独配置了更小的切换等待参数。

一次实测中 24 个常规窗口的同槽连续步数为 4、2、3、2、3、4、2、3、1，最后一段在采样结束时截断。活跃峰值 3，内部 409 为 0。首个 HIGH 从入队到 dispatch 为 157 ms，包含当前动作剩余时间和跨槽等待。phone_01 注入 (+6, −4) mm、5° 后自动 PATCH 一次并重试命中，8 槽均完成业务。电量 12%、20%、30% 按低电量优先分配两个名额，80% 停充并让位。42°C 停充隔离、36°C 恢复。断开 WS 后重连，第一次告警一次复位恢复，第二次连续两次失败后保持 CIRCUIT_OPEN，拒绝任务，人工带复位解除。

### 真实 3D 栈

```powershell
.\scripts\virtual.ps1 -Headless -Scenario all
.\scripts\virtual.ps1 -Headless -Scenario phase2
```

第二条命令通过 `virtual-loom serve --preset matrix_8` 启动上游自带的 4×2 布局。外部夹具通过 /ws/stage 的 mock_mode_change 混配两种画面。真实 HTTP 管理面监听 127.0.0.1:8790。最终记录见 `artifacts/session-b6364ab5-61e4-4013-9d7a-6e67d3b98144/phase2.json`。调度器在 phone_07 连续轻触 4 次，切换到 phone_03 再执行 1 次。向其他 6 槽注入 HIGH，等待 2453 至 23204 ms，全部重新观察并通过验证。合计 7 次轻触、4 次上滑，8 台均有电量读数。逐轮核对 trace 和最新叠图，下载的 11 张对比 PNG、独立 weaver.db 及日志保存在同一 session。每次执行产生新目录。告警与温控边界值在 Mock 注入。

最终 SQLite 快检通过，41 次底层动作均有完成记录，另有 44 次快照、11 条电源遥测和 2 次停充。Phase 1 回归报告位于 `artifacts/session-112c1b90-e928-44f9-bab0-0b570307de78/acceptance.json`。本轮 77 项测试全绿，总行覆盖率 97%，调度、仲裁、FSM、存储和熔断 100%，温控与运行时 95%，管理 API 99%。

## Phase 1 验收记录

每个阶段依次执行 `ruff check src tests`、`mypy src` 和 `pytest -v`，通过后再进入下一阶段。

| 阶段 | 已验收内容 | 首次通过时累计测试 |
| --- | --- | ---: |
| 0 | 配置寻路、数据契约、两份配置与 CLI 校验 | 8 |
| 1 | HTTP / WS、事件信封、错误分类、相机时间戳和占位帧 | 14 |
| 2 | 透视拉正、坐标往返、差分与遮挡基准 | 17 |
| 3 | 靶纸、信息流、局部命中、滚动及部分视野投影 | 20 |
| 4 | 固定参考、1 至 4 槽启动、四角重算、PATCH、畸形与遮挡拦截 | 28 |
| 5 | 本机 HTTP / WS 闭环、漂移恢复、忙重试、告警、CLI、追踪与叠图 | 38 |

后续回归增加旧版浅色圆环、横梁投影与独立采样、发送前帧龄超限。按 README 的命令复验覆盖率。核心视觉与闭环各模块行覆盖率目标至少 85%。

## 真实 3D 栈复验（2026-12-19）

使用本地已构建的 Three.js、Chrome 无头渲染、虚拟 GRBL 和网关 virtual 预设，默认 rack_01 / phone_01。以下命令从 Weaver 根目录运行，每次独立启动并释放服务。

```powershell
.\scripts\virtual.ps1 -Headless -Scenario target
.\scripts\virtual.ps1 -Headless -Scenario drift
.\scripts\virtual.ps1 -Headless -Scenario feed
```

一次启动复现全部场景可用 `.\scripts\virtual.ps1 -Headless -Scenario all`。独立验收的结果如下。

| 场景 | 实测 | 本地 trace（位于 artifacts 下） |
| --- | --- | --- |
| target | 80 ms，计数区变化 41 像素，命中 | tr_953633a5b878ddea9ec35b41 |
| drift 基线 | 拖动前命中 | tr_ce2470d68e0dae0321076834 |
| drift 恢复 | 自动 PATCH 一次，HTTP 200，重新捕获后点击命中，计数区变化 30 像素 | tr_96a425e66237876147e7bae9 |
| feed | 识别四行标题，从 (648, 1560) 上滑至 (648, 840)，三行共同上移 75.67 个画布像素，验证通过 | tr_8b2c5e4bd6f16ea2ab485134 |

各 trace 保存 events.jsonl、俯视叠图、动作前后图及 verification.png。虚拟端的 taps 仅统计抬笔，命中还要校验靶环稳定性和网关报告的落点。标题呈周期排列，报告值是两帧之间的可见相位差。固定 420 ms 可能不满足带随机扰动的分段速度约束，滑动时长由运动规划器选定。

外部夹具通过 /ws/stage 的 slot_pose_dragged 将手机从 (56, 100) mm、0° 拖至 (62, 96) mm、5°，确认网关原标定不变。脚本在 Weaver 启动前用 export-phones-yaml 保存注入后的物理角点，结束后读回该副本和网关角点。因为网关更新时会整槽 PUT，回写后的模拟位姿单独记录，不参与误差计算。真值文件和验收报告位于 `artifacts/session-7d9126be-3a82-4a72-907a-303a557f1eb3/`。

初测上下边框内缩使最大角点误差达 1.7794 mm。加入原始轮廓安检、刚体最小二乘拟合和残差检查后，按 TL/TR/BR/BL 顺序的欧氏误差为 0.5308、0.5381、0.5180、0.5105 mm，最大值 **0.5381 mm**。顶边方向误差 **0.0093°**。本次俯视检查在业务点击前触发，纠偏后一次命中。先点击失败再纠偏重试的分支由 Mock E2E 覆盖。

离线验收使用 48 项测试，包括不等宽边框、抗锯齿、JPEG、台面纹理、遮挡、两种计数布局和靶外误触。Ruff 和严格 mypy 通过，行覆盖率 96%，闭环 95%，标定 94%。这些数据仅针对本次虚拟场景和合成回归，不代表真机精度。
