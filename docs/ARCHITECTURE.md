# Weaver 架构

## Phase 2 机柜运行时

一个 `serve` 实例绑定一个 rack_id。FastAPI lifespan 打开 SQLite、恢复人工暂停与熔断标记，启动 WS、能源、复位、调度四个协程。任一后台协程意外退出会停止派发并在健康检查中标记 fatal。连接中断锁住执行窗口，重连后重新核对机柜状态与槽位清单。运行中更换整套槽位需要重启服务。

### 资源与时序

1. 独立 FSM 维护暂停、过热、漂移、故障、冷却期限和计数。温度恢复只解除热保护。调度器按最近服务轮次和随机平局选择补位，候选充足时维持 2 至 3 个活跃会话。每次会话默认连续 2 至 4 步，然后冷却轮换。
2. 同 rack_id 共用进程内 asyncio.Lock，单个原子窗口执行一次观察、决策、动作和验证，或一次标定。CRITICAL 冻结业务队列并独占同一把锁。HIGH 的管理任务、哨兵差分与纠偏任务在当前窗口结束后优先于 NORMAL，同优先级按入队顺序。高优单次任务不扩充常规活跃集合。
3. 切换槽位等待至少 `max(switch_floor_ms, 1000 × 槽中心距离 / rapid_mm_s) + 1` 毫秒，再加可复现三角分布抖动。等待期间队头变化会重新评估目标。这个距离是槽中心之间的估算值。真实运动仍由网关规划。
4. 队列中仅有任务类型、策略、槽号、入队时间与 trace。派发时超过 max_intent_age_ms 的请求记为 expired。每次授权均重新取景决策，发出前使用 max_age_ms 与 max_intent_age_ms 的较小值检查图像。网关忙仍按 Phase 1 有界重拍。
5. 业务期间共享 Tier 0 差分基线，跳过遮挡，其他槽位的变化可生成去重 HIGH 请求。若测得漂移，释放当前窗口后单独排队测量、校验并 PATCH。成功后再申请一次新的业务观察，失败则冷却后重试标定，连续失败默认 3 次隔离为 FAULTED。纠偏后的业务重试若再次漂移，直接隔离该槽，其他槽位继续执行。

### 网关与守护

接口前缀为 `/api/v1/racks/{rack_id}`。GET /power 的 slots 以槽号为键，值含 charging、battery_pct、temp_c、fan_rpm。PATCH /power/{slot_id} 发送 `{"charging":true}` 或 false，返回 trace_id、slot_id 和平铺读数。WS 的 power.telemetry 在 payload.slots 提供同构映射。启动先读 REST，WS 静默时每 poll_s 秒回读。404、405、501 禁用不支持的电源操作，继续消费可用遥测。

电量不高于 30% 加入需求集合，达到 80% 移出。同柜默认同时充电最多两台。已启充的槽位保留名额，空位按候充电量从低到高分配，先停再开，每次回包后重新计算。部分遥测只更新上报的字段。达到 42°C 时停充且禁止该槽运动，降到 36°C 后重新评估。电源通道独立于机械臂，熔断期间停止控制写入。

hardware.alarm 携带 source、reason、estop_triggered。action.rejected 携带 code、reason。当前网关通过 GET /status 提供运行状态，无 rack.status 推送。POST /estop 接受 reason，POST /reset 接受 home。两者返回 trace_id、rack_id、driver、state、gantry_mm、z_is_down、active_trace_id、last_alarm。WS 硬件告警或 REST RACK_ALARMED 锁存后暂停动作，按指数退避执行有限次 home=false 复位。只有状态空闲、压头抬起且复位期间没有新告警才能解锁。用尽次数或重启发现未完成的恢复时保持 CIRCUIT_OPEN。

### 存储和管理边界

SQLite WAL 的 racks、slots 保存最新快照，events 按 trace_id 索引调度、网关事件、运动、视觉、充电和复位记录。视觉事件从每轮 JSONL 汇入，原时间戳保留。纠偏 dispatch 的 parent_trace_id 和 retry.queued 的 retry_trace_id 串联多轮操作。队列仅在内存中存在，重启不重放历史动作。

管理面和控制台共用同一 FastAPI 进程。`GET /` 返回随包发布的 `api/console.html`，页面只请求同源接口，不保存动作坐标。Ant Design 6 的样式变量和所用图标内嵌在单页中，原生控件负责交互。机柜状态返回 `slot_policies` 和 `charging_limit`，界面用它们标注默认策略与同柜充电上限。轨迹列表的 `latest_event` 来自同一机柜和筛选范围内入库序号最大的事件，避免迟到的事件时间戳干扰排序。服务设置内容安全策略并拒绝跨源浏览器写入。查询轨迹和图片先限定当前机柜，再查 SQLite 登记和文件路径。这些检查无法替代身份认证，默认只监听回环地址。

`weaver serve --open` 在绑定成功后按实际监听地址打开浏览器。显式 `--port` 覆盖 `WEAVER_API_PORT`，环境变量覆盖 YAML。`LOOM_GATEWAY_URL` 可覆盖上游网关地址。独立 3D 验收脚本仅在本次会话内指定回环地址和固定端口，若发现端口占用就退出。

| 方法 | 本机路径 | 用途 |
| --- | --- | --- |
| GET | / | 单文件 Web 控制台 |
| GET | /health、/api/v1/racks、/api/v1/racks/{rack_id} | 健康、机柜连接、活跃集合、队列与熔断 |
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
