# 单槽闭环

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
