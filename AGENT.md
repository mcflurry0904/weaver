# Weaver 工程约定

权威的 Agent 交接指南、当前 P1–P4 架构速览、安全/UI 红线与必跑验证命令请统一阅读 [AGENTS.md](AGENTS.md)。

## 精简摘要

- **范围**：P1–P4 及 P4 后理念对齐已全部完成。上游与同级仓 `loom-gateway`、`virtual-loom-3d`、`magic-cloth`、`loom-arena`、`loom-cog` 默认只读，生产代码禁止依赖外部仓库源码路径或模拟器内部状态。
- **控制与视觉**：所有控制走网关 REST，订阅同机架 WS，仅读网关公告的相机 URL，全程关联 `trace_id`。横梁遮挡不参与差分或标定，悬停消抖后取严格更新的非占位帧。
- **LLM 与安全**：LLM 通过 `src/weaver/clients/llm.py` 多协议配置（不绑定单一厂商或模型）；单测一律 Mock，绝不泄露或落盘任何真实 API Key。
- **环境与校验**：Windows 原生 PowerShell，使用 `.\.venv\Scripts\*` 运行 `ruff check src tests scripts/p2_shadow_soak.py`、`mypy src`、`pytest -q --cov=weaver` 与 `scripts\verify_ui_v2.py`。
