# Weaver 架构

## 当前控制路径（P1–P4）

```text
Provider → 注册与心跳 → 在线目录 → 载体选择
浏览器 → FastAPI → 按机位挂载或卸载 → Provider
浏览器 (CommandBar) → POST /brain/parse → LLMRouter → Mission / 宏确认 → SQLite
全局大脑 (ShadowBrain / BrainExecutor / ArenaTuner) → Tier 0/1/2 分层授权
  ├─ Tier 0（只读观测）→ 高空哨兵 / 近拍 inspect_slot / 按需画面复核 review_macro_step
  ├─ Tier 1（安全执行）→ start/stop_macro、recalibrate、set_slot_control_mode、recommend_tune（带冷却）
  └─ Tier 2（高风险审批）→ brain_proposals → 顶栏「队列」弹窗人工批准/驳回
                                      ↓
               AntiMutexScheduler → RackArbiter → 观察 → 审批或执行 → 视觉验收
                                         ↓
                              Gateway REST / 公告相机 (options.profile 透传)
浏览器 ← WS /video/ws (MJPEG 兜底) ← VideoHub ← 上游相机流
浏览器 ← EventSource ← EventHub (含 close() 优雅退出) ← 编排器 ← Gateway WS
人工急停 → 冻结与锁定 + 强制回落 standby → Gateway /estop（不等龙门锁）
```

### 大脑、可配置 LLM 与分层托管

- **多协议 LLM 底座（`src/weaver/clients/llm.py`）**：纯 `httpx` 实现 `LLMRouter`，支持 `openai_compatible`、`anthropic`、`gemini`、`mock` 四种协议；按角色（`router` / `planner` / `vision`）路由与回退，记录调用耗时/token 至 SQLite `llm_usage` 表。绝不绑定单一厂商或模型。
- **三档运行模式（`POST /api/v1/racks/{rack_id}/mode`）**：
  - `standby`（默认）：零自动控制写入。
  - `cruise`：确定性多槽抗互斥调度、电源温控守护、告警受控复位。
  - `autopilot`：开启大脑自主闭环，仍受确定性安全内核、单槽人工抢占让权（`human_yield_s`）与急停/告警强制回落 `standby` 约束。
- **大脑模块（`src/weaver/brain/`）**：
  - `models.py`：`MissionSpec`、`BrainDecision`、`DecisionKind`（含 `recommend_tune`）、`BrainProposal`、`VisionReview`。
  - `observer.py`：聚合机柜状态快照供低频心跳与事件防抖后决策使用。
  - `parser.py`：将自然语言指令解析为结构化 `MissionSpec` 或宏预览（旧 `MacroParser`/`RuleParser`/`POST /macros/parse` 已连根拔除）。
  - `shadow.py`：`ShadowBrain` 统一管理影子决策、有界两步 `inspect_slot -> re-decide` 循环（`max_inspect_rounds=1`）以及 `autopilot` 下的 `recommend_tune` 冷却触发（`auto_tune_cooldown_s=600.0`）。
  - `executor.py`：`BrainExecutor` 执行 Tier 0/1 动作与按需 `review_macro_step` / `inspect_slot`，并强制执行安全边界与人工让权检查。
  - `tuner.py`：`ArenaTuner` + `src/weaver/clients/arena.py` 对接 `loom-arena`（`total_score` 为**风险分、越低越好**；轮询 `Desk.snapshot().phase`），对调度参数做硬区间夹紧、基线/候选对比与采集异常/风险分退化自动回滚。
- **SQLite 增量表**：在原有 `racks`/`slots`/`events`/`macro_*`/`hitl_decisions` 基础上新增 `missions`、`brain_decisions`、`brain_proposals`、`tuning_experiments`、`llm_usage`。
- **已连根拔除的旧接口与模块**：`POST /api/v1/macros/parse`、`GET S/telemetry-history`、`POST R/emergency-purge`、`UnarmedPurgeHook`、`src/weaver/clients/ark.py`、`src/weaver/loop/brain.py`、`src/weaver/vision/fallback.py`。

### 宏、审批与恢复

注册表在 `macros/skills.py`。技能声明目标类型、卡带、Pydantic 参数模型及有序步骤生成函数。新增技能用 `registry.register` 注册。目录的 `parameters` 为参数 JSON Schema，下发时校验。自然语言解析统一走 `POST /api/v1/racks/{rack_id}/brain/parse`（由可配置 `LLMRouter` 驱动）。

| 技能 | 档案与参数 | 执行和验收 |
| --- | --- | --- |
| target_burst | web_mock / target_grid，count 1–50 | 逐次识别靶心，检查实际落点和抬笔后的计数变化 |
| feed_browse_engage | web_mock / feed_scroll，count 1–50，engage 默认 true | 每屏检查卡片位移，可选点按可见卡片并检查像素响应。页面未变化时无法确认互动成功 |
| recalibrate_slot | web_mock，全卡带 | 哨兵测量四角，校验几何并在授权后 PATCH，回读核对 |

布匹目录独立于内置注册表。`play_whack` 的 rounds 走逐次视觉点按，`swipe_cards` 的 count 走卡片上滑，`browse_feed` 还会请求卡片互动。动作次数限制为 1 至 50。识别器要求画面符合相应的靶环、计数或卡片条件。未找到可操作目标时中止或要求重算，不以挂载成功代替视觉验收。未装配视觉策略的技能保留声明并返回 `unavailable_reason`，下发返回 422。

`QUEUED → RUNNING → AWAITING_APPROVAL` 完成一次预览。相机避障、移动到悬停点和消抖是取景前提。此时不会点按、滑动或写入标定。等待期间释放仲裁锁，阻止该槽的背景巡航，其他机位可用。审批携带预览 trace_id 可拒绝过期请求。放行经过 `APPROVED → RUNNING`，重新观察和比对意图。重算回到 QUEUED，驳回为 REJECTED，取消为 CANCELLED。每步通过验收才递增 completed。最后一步结束为 COMPLETED。无法安全完成时为 FAILED。动态切换仅影响后续决策，不自动通过已挂起的请求。

- `step_by_step` 是机位默认。每个业务动作和宏内重标定均需确认。
- `hitl_assisted` 正常步骤自动执行。标定和卡片互动为风险点。异常弹窗、缺少目标、卡片不足、明显偏心或失败后重算会触发人工审阅。无安全意图时只允许重算或中止。
- `autonomous` 每步仍走调度器的会话预算、切换抖动、冷却及新鲜度检查。未通过安全判断时终止。漂移会插入独立标定步骤，纠偏后最多重试一次业务。

SQLite 启动用 IF NOT EXISTS 补充 macro_runs、macro_goals、macro_steps、hitl_decisions。主记录含完整 JSON，触发器在同一语句中同步目标、序号和审批记录。旧 slots 快照缺少字段时按默认值补齐。队列顺序按机柜持久化，同槽先到先服务。重启恢复排队和待审，APPROVED 重新转入待审，RUNNING 记为结果未知的 FAILED。旧库中没有挂载回执的魔法布档案回到只接受显式操作的默认档案。旧模拟任务恢复为 FAILED。

### 接口速查（P1–P4）

下表路径相对 `/api/v1`。R 表示 `/racks/{rack_id}`，S 表示 `R/slots/{slot_id}`，M 表示 `/macros/{run_id}`。

| 方法和路径 | 数据或行为 |
| --- | --- |
| GET /brain/models | 返回已配置的脱敏模型目录、协议类型与能力声明（不含任何密钥） |
| POST R/mode | `{"mode":"standby"\|"cruise"\|"autopilot"}`，切换机柜三档运行模式 |
| GET R/brain/status | 大脑运行状态、让权计时、冷却时间与当前 Mission |
| POST R/brain/parse | `{"text":"..."}`，经 `LLMRouter` 将自然语言解析为 Mission 或宏确认预览 |
| POST R/brain/tick | 手动触发一次大脑决策评估（支持 `force`、`trigger`） |
| GET R/brain/decisions | 查询最近决策日志（支持 `limit`、`seconds`） |
| GET/POST R/missions、POST R/missions/{id}/stop | 查询、创建、停止全局 Mission |
| GET R/brain/proposals、POST R/brain/proposals/{id}/approve\|reject | 查询、批准、驳回 Tier 2 高风险提案（并入顶栏「队列」弹窗） |
| POST R/brain/slots/{slot_id}/inspect | 经 `RackArbiter` 仲裁的只读近拍与视觉分析 |
| POST R/brain/macros/{run_id}/review | 对待审宏步骤执行按需 VLM 画面复核（建议性，不自动放行） |
| GET R/brain/tuning/status、GET R/brain/tuning/experiments | 调优状态（是否注入 `arena_url`）与历史实验记录 |
| POST R/brain/tuning/apply、POST R/brain/tuning/run | 硬边界内热调参数，或通过 `loom-arena` 发起基线/候选对比实验（失败/回归自动回滚） |
| POST R/brain/tuning/experiments/{exp_id}/rollback | 手动回滚指定调优实验前的参数快照 |
| WS R/video/ws | 实时视频流 WebSocket 多路复用通道（前端优先使用） |
| GET R/sentry/stream.mjpg、GET S/stream.mjpg | 俯视哨兵与单机位手眼 MJPEG 流（代理上游流，无流时回退缓存帧） |
| GET /macros/catalog | 可选 target_kind、cartridge_id、provider_id。查询指定在线布匹时合并其技能声明 |
| POST S/macros | `{"skill":"target_burst","params":{"count":3},"execution_mode":"step_by_step"}`，202 返回宏 |
| GET R/macros，GET M | 活动队列可选 slot_id。明细含全部步骤和审批。来源 macro_manual、scheduler_auto、manual_debug |
| POST M/approve、M/replan、M/reject、M/cancel | 可附 `{"trace_id":"当前预览的 trace_id"}` |
| PATCH M/mode，POST R/macros/reorder | 分别传 execution_mode、包含全部未结束显式宏 ID 的 run_ids 数组 |
| PATCH S/profile | display_label、control_mode（patrol 或 macro）、default_execution_mode。也可更新普通档案的 target_kind 和 cartridge_id。魔法布只通过挂载接口切换 |
| GET S/timeline，GET R/swimlane | 分镜支持 limit，泳道支持 seconds（含 `大脑决策` 行），默认 300 秒 |
| POST R/estop | `{"confirmed":true,"reason":"操作员手动急停"}`，仅转发 reason，强制回落 standby，通信或回执异常返回 502 并保持锁定 |
| POST R/pause、R/resume | 持久化机柜软暂停或恢复。暂停时禁止新动作、宏放行和巡检，仍接收遥测 |
| POST R/auto-cruise | 请求体为 `{"enabled":true}` 或 `{"enabled":false}`（与 `POST R/mode` 协同），返回机柜快照。未就绪时开启返回 409，关闭始终允许 |

### 魔法布 Provider v1

服务注册表按进程维护。机位挂载结果和执行策略写入 SQLite。注册表重启后，Provider 在下一次心跳看到 404 即可恢复目录。管理面仅应向可信网络开放。

| 方法和路径 | 数据或行为 |
| --- | --- |
| POST /cloths/providers/register | 使用下方 JSON 注册或替换同 ID 的完整目录，返回 provider_id、expires_at_ms |
| POST /cloths/providers/{provider_id}/heartbeat | 空请求体，按 ttl_sec 续期，返回新的 Unix 毫秒过期时间。未知或已过期时返回 404 |
| DELETE /cloths/providers/{provider_id} | 立即移除服务及其目录 |
| GET /cloths/providers | 返回注册信息、online、expires_at_ms。超时立即标离线，保留 60 秒便于排查 |
| GET /cloths/catalog | 仅展开在线服务的 cloths，附 provider_id、provider_name、slot_bindings 和 online |
| POST S/mount-cloth | 请求包含 provider_id、cloth_id，可指定 route、seed 和 params。忙时返回 409 |
| DELETE S/mount-cloth | 尽力卸载，恢复默认 web_mock 和背景巡航策略。未收到有效回执时记录 cloth.unmount.unconfirmed 并暂停该机位 |

```json
{
  "provider_id": "bench",
  "name": "训练台",
  "base_url": "http://127.0.0.1:8795",
  "ttl_sec": 30,
  "slot_bindings": ["phone_01"],
  "cloths": [{
    "cloth_id": "training",
    "label": "动态目标",
    "routes": ["home", "dot"],
    "default_route": "dot",
    "params_schema": {"type": "object", "properties": {}, "additionalProperties": false},
    "skills": [{
      "skill": "play_whack",
      "label": "追光连击",
      "parameters": {"type": "object", "properties": {"rounds": {"type": "integer", "minimum": 1}}, "required": ["rounds"], "additionalProperties": false}
    }]
  }]
}
```

- `description` 可省略，`internal` 默认 false。slot_bindings 只列出显式绑定，其他槽位能否使用取决于 Provider 的默认后端。挂载参数是字符串字典，技能参数遵循各自 JSON Schema。验证时禁用外部引用下载。
- 对应槽位有在途操作、待执行手控、未结束显式宏或正在切换时拒绝更换载体。等待外部回执期间隔离该槽，不占用龙门。全景巡检与挂载互斥。外发只用 `POST {base_url}/api/v1/slots/{slot_id}/mount` 和同路径的 `/unmount`。挂载体去掉 provider_id，route 默认 null，由服务选默认入口，seed 默认 42，params 默认空对象。卸载请求无正文。
- 挂载回执必须确认 mounted、slot_id、cloth_id、route、seed 与 params，协议另含 deep_link、backend、mounted_at_ms。后者不进入决策。校验成功才写入 `target_kind=magic_cloth`、`cloth_provider_id`、`cartridge_id`、`cloth_route`、`cloth_seed`、`cloth_params`，并切换到 macro。挂卸都会更新 carrier_changed_ms、清理过期视觉基线并发布 slot.updated。服务掉线不自动卸载。
- 挂载回执不明时保留原档案，暂停机位并返回 502。卸载未确认时也会暂停机位，核对实际画面后再恢复。明确的参数拒绝不会改变原有档案或暂停状态。
- `patrol` 使 web_mock 机位在开启全局自动巡航且没有显式宏时参与轮换。`macro` 关闭该槽的后台自动任务，保留显式宏与手控。PATCH profile 的审批策略会同步该槽所有活动宏，不代替待审步骤的放行。

### 高空哨兵

| 方法和路径 | 数据或行为 |
| --- | --- |
| GET R/sentry/state | online、frame_id、ts_ms、width、height、fps、gantry_mm、gantry_px、beam、slots |
| GET R/sentry/frame.jpg | 最近有效俯视 JPEG，禁止缓存，X-Loom-Frame-Id 标识画面。无帧返回 404 |
| POST R/sentry/sweep | HIGH 优先级取得同柜原子窗口。检查空闲和抬笔后移至 park_mm，消抖并用更新的无遮挡图同时重测全槽、重置差分基线，返回状态与 trace_id |
| GET S/sentry-crop.jpg | 依该槽投影四角透视拉正，输出宽 240 像素的 JPEG。无可信投影返回 404 |

空闲和软暂停时后台补采，动作期间复用哨兵与标定帧。相机客户端丢弃占位、过期和重复帧。最近四帧保存在内存，两种 JPEG 路径均可带 `?frame_id=...` 锁定与图层相同的一帧。横梁带 `beam.quad_mm` 从 beam_projection、龙门位置和安全余量求得，工作台单应矩阵的逆矩阵将遮挡带和机位物理四角投回 `quad_px`。各槽包含 slot_id、state、occluded、diff_score、changed、delta_mm、yaw_deg 和 drift。遮挡不参与测量与差分，尚无读数时为 null。映射缺失时四角为空。巡检仅刷新观测，更新网关标定仍须单独申请标定动作。

### 分镜与实时视口

每个动作按同一个 trace_id 关联独立的 before、after 和 preview PNG。双拼 verification 仅用于诊断。重试重新取景会清除上次尝试的后图引用。单步预览与放行有不同 trace_id，共用 step_id，预览不补造后图。实时前后对比选取当前载体最近一条有完整前后帧的分镜，单槽缩略图使用相同的哨兵映射。

### 浏览器与事件

`GET /api/v1/events/stream` 可带 rack_id、slot_id。EventSource 按事件名订阅，数据包含 type、rack_id、slot_id、ts_ms、payload。建立及重连时先发送 snapshot（rack、slots、macros、sentry），再推送 rack.updated、slot.updated、slot.telemetry、gantry.updated、macro.updated、hitl.pending、hitl.resolved、trace.step、alarm.triggered、cloth.catalog.updated、sentry.updated。按机位订阅仍接收机柜级安全事件。每 15 秒空闲发送心跳注释。订阅队列上限 64，满时丢弃遥测、位置或哨兵更新，关键事件放不下时断开，由重连快照恢复。响应关闭缓存和代理缓冲。

浏览器以 SSE 更新状态，分镜只在切槽、重连、审批或动作变化时查询，注册、注销或租约过期时重读目录。哨兵按 sentry_hz 节流，仅推送元数据，巡检完成主动推送一次。龙门 XY 来自 status.gantry_mm 或 action.completed 的 final_gantry_mm。Z 只显示 z_is_down，网关不提供连续 Z 高度。静态文件由 FastAPI 的 /assets 和 / 托管。Vite 开发代理保留 Host 和 Origin，避免绕过同源写检查。

## Phase 2 机柜运行时

一个 `serve` 实例绑定一个 rack_id。FastAPI lifespan 打开 SQLite、恢复人工暂停与熔断标记，启动 WS、能源、复位、调度、哨兵和租约清理协程。任一后台协程意外退出会停止派发并在健康检查中标记 fatal。连接中断锁住执行窗口，重连后重新核对机柜状态与槽位清单。运行中更换整套槽位需要重启服务。

### 启动与控制优先级

启动按 `--standby` 或 `--autostart`、`WEAVER_AUTOSTART`、`scheduler.autostart` 依次决定巡航开关，默认关闭。运行中更改只保存在当前进程，网关重连不会重置。待命启动时，上次未开始的 QUEUED 宏转为 AWAITING_APPROVAL，清空意图，等待人工重算。明确开启自启动时继续原有队列恢复行为。

| 状态 | 自动派单 | 显式宏、手控和全景巡检 |
| --- | --- | --- |
| 急停、熔断、断线或全局软暂停 | 阻断 | 阻断 |
| 就绪且自动巡航关闭 | 不选槽，不触发哨兵抢占、自动纠偏或重试 | 按指令执行，审批和机位保护继续生效 |
| 就绪且自动巡航开启 | 只选择允许巡航的机位 | 共用同柜原子窗口，显式宏保留对应机位 |

`/health`、机柜详情、SSE 的 `snapshot.rack` 和 `rack.updated` 同步提供 `ready`、`paused`、`auto_cruise_enabled` 和 `standby`。只有就绪、巡航关闭且没有执行中、排队或待审工作时，`standby` 才为真。软暂停不会改变巡航开关。停止巡航撤回所有未获准的后台工作，保留手控和显式宏，允许在途原子动作完成。当前窗口内仍逐次核对急停和暂停。返回待命后清理快路径取景缓存，下次指令重新观察。

### 资源与时序

1. 独立 FSM 维护暂停、过热、漂移、故障、冷却期限和计数。温度恢复只解除热保护。调度器按最近服务轮次和随机平局选择补位，候选充足时默认维持 2 个活跃会话。每次会话默认连续 4 至 7 步，然后冷却轮换。
2. 同 rack_id 共用进程内 asyncio.Lock，单个原子窗口执行一次观察、决策、动作和验证，或一次标定。CRITICAL 冻结业务队列并独占同一把锁。HIGH 的管理任务、哨兵差分与纠偏任务在当前窗口结束后优先于 NORMAL，同优先级按入队顺序。高优单次任务不扩充常规活跃集合。
3. 切换槽位等待 switch_floor_ms 加 1 ms 和非均匀抖动，同槽突发采用有界对数正态间隔。队头变化会重新评估目标。真实运动由网关规划。
4. 队列中仅有任务类型、策略、槽号、入队时间与 trace。派发时超过 max_intent_age_ms 的请求记为 expired。每次授权均重新取景决策，发出前使用 max_age_ms 与 max_intent_age_ms 的较小值检查图像。网关忙仍按 Phase 1 有界重拍。
5. 业务期间共享 Tier 0 差分基线，跳过遮挡，其他槽位的变化可生成去重 HIGH 请求。若测得漂移，释放当前窗口后单独排队测量、校验并 PATCH。成功后再申请一次新的业务观察，失败则冷却后重试标定，连续失败默认 3 次隔离为 FAULTED。纠偏后的业务重试若再次漂移，直接隔离该槽，其他槽位继续执行。

### 网关与守护

接口前缀为 `/api/v1/racks/{rack_id}`。GET /power 的 slots 以槽号为键，值含 charging、battery_pct、temp_c、fan_rpm。PATCH /power/{slot_id} 发送 `{"charging":true}` 或 false，返回 trace_id、slot_id 和平铺读数。WS 的 power.telemetry 在 payload.slots 提供同构映射。启动先读 REST，WS 静默时每 poll_s 秒回读。404、405、501 禁用不支持的电源操作，继续消费可用遥测。

所有模式均接收电源遥测，达到 42°C 时禁止该槽运动，降到 36°C 后重新评估。部分遥测只更新上报的字段。关闭巡航时只监听电源，启停充电由设备或外部控制方负责。开启巡航时，电量不高于 30% 加入需求集合，达到 80% 移出，高温停充。同柜默认同时充电最多两台。已启充的槽位保留名额，空位按候充电量从低到高分配，先停再开，每次回包后重新计算。此时软暂停仍可停充，禁止启充。熔断期间停止控制写入。

hardware.alarm 携带 source、reason、estop_triggered。action.rejected 携带 code、reason。当前网关通过 GET /status 提供运行状态，无 rack.status 推送。POST /estop 接受 reason，POST /reset 接受 home。两者返回 trace_id、rack_id、driver、state、gantry_mm、z_is_down、active_trace_id、last_alarm。人工急停立即锁定并持久化，不自动复位。其他 WS 硬件告警或 REST RACK_ALARMED 锁存后暂停动作。开启自动巡航时按指数退避执行有限次 home=false 复位，软暂停保留此能力，复位成功也不会解除软暂停。只有状态空闲、压头抬起且复位期间没有新告警才能解锁。待命、用尽次数或重启发现未完成的恢复时保持 CIRCUIT_OPEN。

### 存储和管理边界

SQLite WAL 的 racks、slots 保存最新快照，events 按 trace_id 索引调度、网关事件、运动、视觉、充电和复位记录。视觉事件从每轮 JSONL 汇入，原时间戳保留。纠偏 dispatch 的 parent_trace_id 和 retry.queued 的 retry_trace_id 串联多轮操作。底层 Work 队列仅在内存中存在，重启不重放历史动作。

管理面和控制台共用同一 FastAPI 进程。未构建时 api/console.html 提供降级提示。轨迹列表的 `latest_event` 来自同一机柜和筛选范围内入库序号最大的事件，避免迟到的事件时间戳干扰排序。服务设置内容安全策略并拒绝跨源浏览器写入。查询轨迹和图片先限定当前机柜，再查 SQLite 登记和文件路径。这些检查无法替代身份认证，默认只监听回环地址。

`weaver serve --open` 在绑定成功后按实际监听地址打开浏览器。显式 `--port` 覆盖 `WEAVER_API_PORT`，环境变量覆盖 YAML。`LOOM_GATEWAY_URL` 可覆盖上游网关地址。独立 3D 验收脚本仅在本次会话内指定回环地址和固定端口，若发现端口占用就退出。

| 方法 | 本机路径 | 用途 |
| --- | --- | --- |
| GET | / | Vite 构建的 Web 控制台 |
| GET | /health | 数据库可用、网关已连接且无后台致命错误时，`healthy` 为真。熔断锁定时仍可打开控制台，`breaker` 为 `OPEN` |
| GET | /api/v1/racks、/api/v1/racks/{rack_id} | 机柜连接、活跃集合、队列与熔断。锁定时 `breaker` 为 `CIRCUIT_OPEN`，`ready` 为假 |
| GET | /api/v1/racks/{rack_id}/slots、其下的 /{slot_id} | FSM、失败计数、电量温度和最近 trace |
| POST | 机柜或单槽路径下的 /pause、/resume | 人工暂停与恢复 |
| POST | 机柜路径下的 /reset-breaker | 人工解除，可选 reset 布尔值 |
| POST | 单槽路径下的 /tasks | run_once 或 recalibrate，可选 policy，202 返回 trace_id |
| GET | /api/v1/traces、/api/v1/traces/{trace_id} | 摘要与事件，列表 limit 为 1 至 500 |
| GET | /api/v1/slots/{slot_id}/latest-overlay.png、/api/v1/traces/{trace_id}/artifacts/{filename} | 只允许已登记的 PNG，检查 trace 格式、文件名与解析后的完整路径 |

## Phase 1 单槽闭环

Phase 1 只处理一个 rack 的一个业务槽位。哨兵可以观察多个槽位。没有跨槽排班、电源温控、云模型调用或前端。Tier 2 仅提供 VLMProvider 和 NullProvider。

## 控制和图像边界

所有 REST 路径相对于 /api/v1/racks/{rack_id}。请求携带 X-Loom-Trace-Id，成功响应是带 trace_id 的平铺对象，失败响应为 error 下的 code、message、trace_id、details。

| 接口 | 载荷或结果 |
| --- | --- |
| GET status | rack_id、driver、state、gantry_mm、z_is_down、active_trace_id、last_alarm |
| GET slots | slots 数组，含 slot_id、model_name、screen_resolution、safe_margin_mm、calibration_points |
| PATCH slots/{slot_id} | 顶层浅合并，提交完整 calibration_points，响应 slot。网关重建运动控制器。 |
| GET cameras | cameras 数组，cam_id、role、resolution、snapshot_url、mjpeg_url。按 overhead_sentry 和 eye_in_hand 选路。 |
| POST actions | intent 和 options。返回 status=completed、dry_run、timing、execution、plan_snapshot、gcode_lines。确认未压下，悬停核对 final_gantry_mm。 |
| POST estop / reset | 分别接受 reason / home，返回机架状态。仅开放客户端方法，闭环不会自行 reset。 |

intent.type 为 move 时使用 target_mm。tap 使用 phone_id、pixel_xy，可带 bbox_px 和 dwell_ms。swipe 使用 phone_id、start_px、end_px，可带 duration_ms。options 支持 profile、seed、dry_run、include_plan。

WS /ws/v1/racks/{rack_id}/events 的信封含 event_id、rack_id、trace_id、ts_ms、type、payload。监视器在第一个控制请求前完成握手，订阅贯穿连续运行。任何来源的 hardware.alarm、REST 告警或事件连接丢失都锁存停止状态。等待动作、取帧或退避期间收到告警会中断本地任务。已经由网关接收的指令由上游控制器负责急停，取消 HTTP 等待无法撤销指令。

## 顺序和竞态

1. 读取槽位和相机描述。按需移开横梁，采集俯视图，建立或复用固定台面映射。几何超限时先安全纠偏。
2. SentryWatcher 在业务期间独立取帧差分。ScreenAnalyzer 悬停消抖，TaskPolicy.observe 拉正，decide 生成动作。发出前复查槽位和帧龄。
3. 只重试明确的 RACK_BUSY 和未下发的过时观察。指数退避后重新悬停、拍照、定位，标定重试也会重新测量。超时导致执行结果不确定时不重放。网关没有槽位版本条件写入，现场应保持单写者。
4. 校验单独悬停拍照。验证动作遇忙只重拍。连续点击失败或俯视测得漂移时，重新取图、安检、PATCH 并核对回包。最多再做一次业务动作，恢复失败即退出。
5. 每轮独立 trace_id，JSONL 关联原始帧号、动作意图、差分、漂移、更新、命中及告警。具体算法见 [视觉标定](VISION_AND_CALIBRATION.md)。
