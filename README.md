# Weaver · Loom 机柜全局大脑与视觉操控台

Weaver 通过 `loom-gateway` 下发动作与标定，通过网关公告的相机 URL 获取实时画面，并在确定性安全内核之上提供可配置的全局大脑、分层托管与闭环考场调优能力。一个 `weaver serve` 进程管理一个机柜的全部已注册槽位，默认监听 [127.0.0.1:8790](http://127.0.0.1:8790/)（无登录认证，仅限可信本机）。

> **开发者与接手 Agent 请先阅读 [AGENTS.md](AGENTS.md)。**

## 核心能力（P1–P4 已完成）

- **三档运行模式**（`POST /api/v1/racks/{rack_id}/mode`）：
  - `standby`（待命，默认）：零自动控制写入，仅观测、接遥测、响应显式手控/宏与全景巡检。
  - `cruise`（巡航）：启用确定性多槽抗互斥调度、电源滞回与温控守护、告警受控复位。
  - `autopilot`（托管）：在安全内核之上启用大脑决策循环（Tier 0 观测、Tier 1 安全动作、Tier 2 进队列审批）、按需近拍 `inspect_slot -> re-decide`、单槽人工抢占让权与冷却触发调优。急停或硬件告警强制回落 `standby`。
- **可配置、厂商无关的 LLM 底座**（`src/weaver/clients/llm.py`）：支持 `openai_compatible`、`anthropic`、`gemini`、`mock` 四种协议与角色路由（`router` / `planner` / `vision`），用量落盘 `llm_usage` 表。
- **收敛的 Ant Design 5 控制台**：
  - 顶栏唯一命令输入条（`CommandBar`）：短关键词触发快捷操作，自然语言长句直接回车解析为 Mission 或宏并就地一行确认。
  - 顶栏 `队列` 弹窗：统一管理显式宏队列与高风险大脑提案（批准/驳回）。
  - 实时视频流：优先走 `WS /api/v1/racks/{rack_id}/video/ws`，自动回退 MJPEG（`/sentry/stream.mjpg` 与 `/slots/{slot_id}/stream.mjpg`），观测采样与画面播放解耦。
  - 单机位按需 `画面复核`、多机泳道 `大脑决策` 行、`闭环调优` 弹窗（配合 `loom-arena` 执行参数热调、对比与自动回滚）。
- **确定性安全内核**：`RackArbiter`、`AntiMutexScheduler`、`SlotStateMachine`、`PowerThermalGuard`、`AlarmCircuitBreaker` 与独立视觉校验始终兜底；LLM 绝不直接下发像素点击。

## 安装与离线验收

在仓库根目录执行（Windows PowerShell，Python 3.11+）：

```powershell
uv venv --python 3.12
.\.venv\Scripts\Activate.ps1
uv pip install -e ".[dev]"

.\.venv\Scripts\ruff.exe check src tests scripts/p2_shadow_soak.py
.\.venv\Scripts\mypy.exe src
.\.venv\Scripts\weaver.exe validate-config --config config\weaver.yaml
.\.venv\Scripts\weaver.exe validate-config --preset virtual
.\.venv\Scripts\pytest.exe -q --cov=weaver
```

所有单元测试仅使用合成图像与本机 Mock 服务，不消耗外部 API 额度或硬件。Windows 上请统一使用 `--cov=weaver`，不要传入子包覆盖率路径。

## 启动控制台

### 构建与运行前端

```powershell
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

- 生产托管：`.\.venv\Scripts\weaver.exe serve --open`（FastAPI 直接托管 `frontend/dist/`）。
- 开发热更新：`.\.venv\Scripts\python.exe scripts\dev_ui.py`（默认打开 Vite 地址，同源代理到 `8790`）。
- 强制待命或自启动巡航：`weaver serve --standby` / `weaver serve --autostart`。优先级依次为 CLI 开关、`WEAVER_AUTOSTART`、`config/weaver.yaml` 的 `scheduler.autostart`。

### 配置可配置 LLM

可通过 `config/weaver.yaml` 的 `llm:` 段配置多协议与角色路由，或使用进程环境变量快捷注入（密钥绝不写入仓库文件）：

```powershell
$env:WEAVER_LLM_PROTOCOL = "openai_compatible"
$env:WEAVER_LLM_BASE_URL = "https://your-provider.example/v1"
$env:WEAVER_LLM_MODEL = "your-model-id"
$env:WEAVER_LLM_API_KEY_ENV = "WEAVER_LLM_API_KEY"
$env:WEAVER_LLM_API_KEY = "<仅留在进程环境变量>"
```

### 常用脚本

```powershell
# Playwright 端到端 UI 与真实进程验收（startup_writes=0, errors=[], collisions=0）
.\.venv\Scripts\python.exe scripts\verify_ui_v2.py

# P2 影子大脑浸泡脚本（只观测记录，零控制副作用）
.\.venv\Scripts\python.exe scripts\p2_shadow_soak.py --help
```

## 常用 API 速查

| 用途 | 方法与路径（相对 `/api/v1`） |
| --- | --- |
| 切换运行模式 | `POST /racks/{rack_id}/mode` (`{"mode":"standby"\|"cruise"\|"autopilot"}`) |
| 查看已配置模型（脱敏） | `GET /brain/models` |
| 大脑状态 / 手动触发 / 决策日志 | `GET /racks/{rack_id}/brain/status`、`POST .../brain/tick`、`GET .../brain/decisions` |
| 自然语言解析 / Mission 管理 | `POST .../brain/parse`、`GET/POST .../missions`、`POST .../missions/{id}/stop` |
| 高风险提案审批 | `GET .../brain/proposals`、`POST .../brain/proposals/{id}/approve\|reject` |
| 近拍分析 / 按需画面复核 | `POST .../brain/slots/{slot_id}/inspect`、`POST .../brain/macros/{run_id}/review` |
| 闭环调优（需 `arena_url`） | `GET .../brain/tuning/status\|experiments`、`POST .../brain/tuning/apply\|run`、`POST .../brain/tuning/experiments/{id}/rollback` |
| 实时视频流 | `WS .../video/ws`、`GET .../sentry/stream.mjpg`、`GET .../slots/{slot_id}/stream.mjpg` |

完整接口说明与架构边界见 [架构文档](docs/ARCHITECTURE.md)。

## 接入魔法布（`magic-cloth`）

在 `magic-cloth` 仓库启动 Provider 后，它会自动向 `/api/v1/cloths/providers/register` 注册目录并续租：

```powershell
python -B -m service serve --port 8795 --weaver-url http://127.0.0.1:8790
```

在单机位右侧操作区点击「挂载魔法布」即可选择在线布匹、路由与参数。挂载或卸载回执不明时机位会自动暂停，确认现场画面后再恢复。

## 暂停、急停与排障

- **软暂停**：顶栏安全菜单「软暂停（全部调度）」或 `POST /api/v1/racks/{rack_id}/pause`，不改变当前运行模式开关，恢复后继续。
- **急停与熔断**：急停立即冻结机柜并锁定，绝不自动复位。排险后调用 `POST .../reset-breaker` 或控制台「复位熔断」。
- **考场调优（`loom-arena`）**：在 `loom-workspace` 中使用 `.\loom.ps1 up -Mode exam -Detached` 会自动向 Weaver 注入 `arena_url`。`loom-arena` 的 `total_score` 为风险分（越低越好），`mode="capture"` 要求基线卷为真人录制。

更多细节见：
- [AGENTS.md](AGENTS.md)（Agent 交接规范与铁律）
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)（完整架构与接口）
- [docs/VISION_AND_CALIBRATION.md](docs/VISION_AND_CALIBRATION.md)（视觉标定算法）
- [docs/DEV_PLAN.md](docs/DEV_PLAN.md)（历史验收记录）
