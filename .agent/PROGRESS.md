# PROGRESS.md - 实时进度追踪

状态标记：`[ ]` 未开始 | `[~]` 进行中 | `[x]` 已完成 | `[!]` BLOCKED

- [x] M0：基线检查、Colab CLI 语法确认与火山引擎联通测试
- [x] M1：生成 60+ 张带干扰的屏幕评测数据集与评测脚本
- [x] M2：Colab GPU 多方案评测、拉回报告并销毁云端实例
- [x] M3：Weaver `VisionLocator` 接口、本地基线与适配器落地
- [x] M4：火山引擎分层客户端 + `Observe/Decide/Act/Verify/Recover` 状态机 + Mock 单测
- [ ] M5：Trace 落盘与离线评分工具 + 3 个端到端剧本验收 + `reports/overnight_summary.md`

## 当前状态快照
- 当前里程碑：M4 已完成
- 累计真实火山 API 调用次数：2 / 60
- 当前活跃 Colab 会话：无
- 最近一次 Commit：M4（见 git log）
- M0 基线 77/77 通过。已核对 colab 主帮助和 8 个子命令，两个密钥均有配置。
- M0 两档 HTTP 200，JSON 校验通过。status、sessions 均为空。Ruff、mypy 通过。
- M1 生成 artifacts/vision 下 72 帧和 labels.json，五类单项及混合各 12 帧。反投影、真值 IoU、图像尺寸均通过。
- M2 已完成本地双基线，准备独立命名的 T4 会话。
- M2 第一次尝试 weaver-b0301edc。创建前双查为空，清理在 finally 中执行。
- M2 首次 T4 成功，结果和抽样图已取回，stop 后 status 和 sessions 均确认无活跃会话。
- M3 两个适配器、统一接口已实现，3 项单测通过，包含越界、漏检、超时和异常。
- M3 全量 80/80 通过，Ruff、mypy 通过，两套实现各 72 帧与本机归档框逐帧一致。
- M4 客户端完成，按角色路由，真实请求统一使用 M0 的 SQLite 预算。
- M4 状态机已接入网关和四角标定，正用本机模拟服务验证恢复与停机。
- M4 首批 11 项 Mock 通过，客户端 99%、状态机 95% 行覆盖。已补充计划不符、忙时落点偏移、拒绝恢复的用例。
- M4 修复忙时重看，Ruff、mypy 通过，全量 94/94，行覆盖 97%，大脑 93%。
