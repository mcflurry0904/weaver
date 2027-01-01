# GOAL.md - Weaver 当前项目目标与状态

## 已达成目标（P1–P4 + 对齐收口）

Weaver 已在确定性安全内核（仲裁器、抗互斥调度器、FSM、电源温控、告警熔断、视觉标定与审批流）之上，完成全局大脑与收敛控制台的四个阶段改造：

1. **P1（已完成）**：控制台整体减法、React 18 + Ant Design 5 + Vite 6 前端收敛（零 AI 味、零成功 toast、尽量零滚动条）、`VideoHub` + `WS /video/ws` 实时视频流、连根拔除旧遗留代码（`ark.py`、`brain.py`、`fallback.py`、`emergency_purge.py`、`MacroParser`/`RuleParser`、`telemetry-history`）、上线纯 `httpx` 多协议 `clients/llm.py`。
2. **P2（已完成）**：影子大脑（只观测记录、零控制写入）、自然语言 Mission 解析与顶栏就地确认、多机泳道 `大脑决策` 行、`EventHub` + Uvicorn 优雅退出修复。
3. **P3（已完成）**：开启 `autopilot` 分级托管（Tier 0/1/2 隔离）、高风险提案审批并入队列弹窗、单槽人工抢占让权、按需 `画面复核`、急停/告警强制回落 `standby`（已通过火山方舟与 Colab T4 双提供商真图实证）。
4. **P4 与对齐收口（已完成）**：`clients/arena.py` 与 `brain/tuner.py` 闭环考场调优、Gateway `options.profile` 透传、硬边界自动夹紧与采集异常/风险分退化自动回滚、有界两步 `inspect_slot -> re-decide`、托管 `recommend_tune` 冷却触发、命令条长句回车直解析、全栈 `exam` 真栈验证通过。

## 后续可选演进项（非阻塞）

- 在真实 8 槽 `dev` 环境运行 ≥ 2 小时影子浸泡（`scripts/p2_shadow_soak.py`）并人工抽查决策质量。
- 实体机柜硬件与更多 `magic-cloth` 视觉策略接入。
