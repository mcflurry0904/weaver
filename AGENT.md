# Weaver 工程约定

- 范围为 Phase 1 单槽视觉闭环、Phase 2 多槽调度与运维。上游只读，生产代码禁止依赖上游源码路径、模拟器内部状态或驱动类型分支。
- 所有控制走网关 REST，订阅同机架 WS，仅读网关公告的相机 snapshot_url。全程关联 trace_id。
- 横梁遮挡不参与差分或标定。手眼拍摄必须先悬停、消抖、取严格更新的非占位帧。忙时有界退避并重看，告警立即停止。仅 serve 可按熔断器预算受控复位。
- 仅由图像推导四角，按 TL/TR/BR/BL 提交完整标定，先验证几何与行程。纠偏后最多一次业务重试。
- Python 3.11+，修改后运行 ruff check src tests、mypy src、pytest -v。测试仅用合成帧及本机模拟服务，核心模块行覆盖率至少 85%。

# Weaver 通宵无人值守开发规范

## 1. 运行环境与工具
- 操作系统与终端：Windows 原生 PowerShell（不要切换或依赖 WSL）。
- 远程算力：直接使用本地已认证的 `colab` CLI。首次调用前必须先运行 `colab --help` 及相关子命令确认准确语法。
- 环境变量与模型调用约定：
  - `HF_TOKEN_FOR_CODEX`：HuggingFace 读取模型权重用。
  - `VOLCENGINE_API_KEY`：火山引擎统一 API Key（直连官方模型 ID，无需自定义 `ep-xxx` 接入点）。
  - 接口地址：`https://ark.cn-beijing.volces.com/api/v3`（优先测试 `/chat/completions`，若不兼容则使用 `/responses`）。
  - 允许使用的模型 ID 白名单（禁止私自换成 Seedream/Seedance/Seed3D 等生成类模型，禁止开启 `web_search` 工具）：
    - Lite 档（默认，确认可用）：`doubao-seed-2-1-lite-260915`（支持 `VOLCENGINE_LITE_MODEL` 覆盖）
    - Pro 档（复杂决策与恢复）：`doubao-seed-2-1-pro-260915`（支持 `VOLCENGINE_PRO_MODEL` 覆盖）
  - 降级规则：若 M0 探活发现 Pro 模型不可用或未开通，记录到 `.agent/DECISIONS.md`，随后 Lite 与 Pro 角色均统一降级使用 `doubao-seed-2-1-lite-260915` 继续执行，不要阻塞任务。

## 2. 铁律与安全护栏
1. **严禁泄露密钥**：任何日志、Markdown、JSON、提交记录、终端输出中，绝对禁止打印或写入 `HF_TOKEN_FOR_CODEX`、`VOLCENGINE_API_KEY` 的真实值。传给 Colab 的 Token 仅通过临时环境变量注入，严禁写进持久化脚本或上传到仓库。
2. **严禁越界修改**：只允许修改当前 `weaver` 仓库内的文件。不要修改上游 `loom-gateway` 和 `virtual-loom-3d` 的源码。
3. **Colab 算力保护**：
   - 同时最多只开 1 个 Colab 实例。
   - 任何 Colab 远程执行脚本都必须做好异常清理，任务结束、报错或超时（单次不超过 25 分钟，总云端耗时不超过 90 分钟）后，**必须立即释放/关闭 Colab 实例**，并用 `colab status` 确认无残留会话。
4. **火山 API 预算上限**：
   - 所有单元测试必须使用 Mock，不消耗真实额度。
   - 端到端集成测试总计真实 API 调用次数**不得超过 60 次**，并在代码中加硬计数器拦截超额调用。
5. **防死循环机制**：
   - 同一个错误或同一子步骤连续尝试 3 次仍未解决时，立刻停止死磕。
   - 把报错信息、已尝试方案、失败原因写入 `.agent/DECISIONS.md`，在 `.agent/PROGRESS.md` 中将该项标为 `BLOCKED`，然后直接跳过并执行下一个不依赖它的任务。
6. **Git 习惯与代码风格**：
   - 每完成一个里程碑（M0~M5）并跑过对应测试后，立即做一次小颗粒度 `git commit`，提交信息清晰直白。
   - 所有代码注释、文档、报告全部用平实好懂的中文大白话写，拒绝空洞黑话和堆砌形容词。

## 3. 持久化工作流
- 每次开始新里程碑前，先读 `.agent/PROGRESS.md` 和 `.agent/DECISIONS.md`。
- 每完成一步，立刻更新 `.agent/PROGRESS.md`；每做一个技术取舍或踩到一个坑，立刻记入 `.agent/DECISIONS.md`。