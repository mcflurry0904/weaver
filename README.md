# Weaver

Weaver 通过 `loom-gateway` 下发动作与标定，读取网关公告的相机流，在一个进程里管理一台机柜的所有机位。默认监听 [127.0.0.1:8790](http://127.0.0.1:8790/)（无登录认证，仅限可信本机使用）。

> 开发者或接手 Agent 请先阅读 [AGENTS.md](AGENTS.md)。

## 日常启动

前提：已按下方「安装与离线验收」建好 `.venv` 并构建好 `frontend/dist/`，且 `loom-gateway` 已就绪。

| 我想干嘛 | 运行命令 |
| --- | --- |
| 启动服务并打开控制台（默认待命，不自动动臂） | `.\.venv\Scripts\weaver.exe serve --open` |
| 强制待命启动，等手动或接口指令 | `.\.venv\Scripts\weaver.exe serve --standby` |
| 开机直接进入巡航调度 | `.\.venv\Scripts\weaver.exe serve --autostart` |
| 改用指定端口（默认 `8790`） | `.\.venv\Scripts\weaver.exe serve --port 8790` |
| 前端开发热更新（同时拉起 Vite 与后端） | `.\.venv\Scripts\python.exe scripts\dev_ui.py` |

自启动优先级：`--autostart` / `--standby` > 环境变量 `WEAVER_AUTOSTART` > `config/weaver.yaml` 中的 `scheduler.autostart`。

## 工作模式与控制台功能

- **三档运行模式**（`POST /api/v1/racks/{rack_id}/mode`）：
  - `standby`（待命，默认）：零自动控制写入，只观测、收遥测、响应显式手控/宏与全景巡检。
  - `cruise`（巡航）：开启确定性多槽抗互斥调度、电源滞回与温控守护、告警受控复位。
  - `autopilot`（托管）：在安全内核之上启用大脑决策循环（Tier 0 观测、Tier 1 安全动作、Tier 2 进队列审批）、按需近拍 `inspect_slot -> re-decide`、单槽人工抢占让权与冷却触发调优。急停或硬件告警时强制回落到 `standby`。
- **安全内核兜底**：`RackArbiter`、`AntiMutexScheduler`、`SlotStateMachine`、`PowerThermalGuard`、`AlarmCircuitBreaker` 与独立视觉校验始终生效；LLM 绝不直接下发像素点击。
- **Web 控制台**（Ant Design 5，前端源码在 `frontend/`）：
  - 顶栏命令输入条（`CommandBar`）：短关键词触发快捷操作，自然语言指令回车解析为 Mission 或宏并就地确认。
  - 顶栏「队列」弹窗：统一查看显式宏队列与高风险提案（批准 / 驳回）。
  - 实时画面：优先走 `WS /api/v1/racks/{rack_id}/video/ws`，不可用时回退 MJPEG（`/sentry/stream.mjpg` 与 `/slots/{slot_id}/stream.mjpg`），采样观测与画面播放互不阻塞。
  - 单机位支持按需「画面复核」，多机泳道展示决策记录，接通 `loom-arena` 后可使用「闭环调优」弹窗做参数热调、对比与自动回滚。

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

所有单元测试只使用合成图像和本机 Mock 服务，不消耗外部 API 额度或硬件。Windows 下请统一传 `--cov=weaver`，不要传子包路径。

### 构建前端

```powershell
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

构建产物输出到 `frontend/dist/`，由 `weaver serve` 直接托管。

### 常用校验脚本

```powershell
# Playwright 端到端 UI 与真实进程验收（要求 startup_writes=0, errors=[], collisions=0）
.\.venv\Scripts\python.exe scripts\verify_ui_v2.py

# P2 影子大脑浸泡脚本（只观测记录，零控制副作用）
.\.venv\Scripts\python.exe scripts\p2_shadow_soak.py --help
```

## 配置 LLM（`LLMRouter`）

`src/weaver/clients/llm.py` 支持 `openai_compatible`、`anthropic`、`gemini`、`mock` 四种协议与 `router` / `planner` / `vision` 角色路由，调用记录写入 SQLite `llm_usage` 表。

可在 `config/weaver.yaml` 的 `llm:` 段填写（`api_key_env` 只写环境变量名），或直接用进程环境变量注入（密钥绝不写入仓库文件）：

```powershell
$env:WEAVER_LLM_PROTOCOL = "openai_compatible"
$env:WEAVER_LLM_BASE_URL = "https://your-provider.example/v1"
$env:WEAVER_LLM_MODEL = "your-model-id"
$env:WEAVER_LLM_API_KEY_ENV = "WEAVER_LLM_API_KEY"
$env:WEAVER_LLM_API_KEY = "<仅留在进程环境变量>"
```

注意：`config/weaver.yaml` 中若已配置 `llm.providers`，则会优先使用 YAML 中的配置；未配置 `llm.providers` 时才读取 `WEAVER_LLM_*` 环境变量。

## 常用 API 速查

以下路径均相对 `/api/v1`：

| 用途 | 方法与路径 |
| --- | --- |
| 切换运行模式 | `POST /racks/{rack_id}/mode`（`{"mode":"standby"\|"cruise"\|"autopilot"}`） |
| 软暂停 / 恢复 / 复位熔断 | `POST /racks/{rack_id}/pause`、`POST .../resume`、`POST .../reset-breaker` |
| 急停 | `POST /racks/{rack_id}/estop`（`{"confirmed":true,"reason":"..."}`） |
| 查看已配置模型（脱敏） | `GET /brain/models` |
| 大脑状态 / 手动触发 / 决策日志 | `GET /racks/{rack_id}/brain/status`、`POST .../brain/tick`、`GET .../brain/decisions` |
| 自然语言解析 / Mission 管理 | `POST .../brain/parse`、`GET/POST .../missions`、`POST .../missions/{id}/stop` |
| 高风险提案审批 | `GET .../brain/proposals`、`POST .../brain/proposals/{id}/approve\|reject` |
| 近拍分析 / 按需画面复核 | `POST .../brain/slots/{slot_id}/inspect`、`POST .../brain/macros/{run_id}/review` |
| 闭环调优（需配置 `arena_url`） | `GET .../brain/tuning/status\|experiments`、`POST .../brain/tuning/apply\|run`、`POST .../brain/tuning/experiments/{id}/rollback` |
| 魔法布挂载 / 卸载 | `POST /racks/{rack_id}/slots/{slot_id}/mount-cloth`、`DELETE .../mount-cloth` |
| 实时视频流 | `WS /racks/{rack_id}/video/ws`、`GET .../sentry/stream.mjpg`、`GET .../slots/{slot_id}/stream.mjpg` |

完整接口与模块说明见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 接入魔法布（`magic-cloth`）

在 `..\magic-cloth` 目录启动 Provider 后，它会自动向 `/api/v1/cloths/providers/register` 注册目录并发送心跳续租：

```powershell
.\pipeline\.venv\Scripts\python.exe -B -m service serve --port 8795 --weaver-url http://127.0.0.1:8790
```

在单机位右侧操作区点击「挂载魔法布」即可选布、路由与参数。挂载或卸载回执不明确时，机位会自动暂停，核对现场画面后再手动恢复。

## 排障

- **暂停与恢复**：顶栏安全菜单点「软暂停（全部调度）」或调用 `POST /api/v1/racks/{rack_id}/pause`，不改变当前运行模式，恢复后继续。
- **急停与熔断锁定**：急停会立刻冻结机柜并锁定，绝不自动复位。排险后调用 `POST /api/v1/racks/{rack_id}/reset-breaker`（`{"reset": true}`）或在控制台点「复位熔断」。
- **前端未构建时访问控制台**：FastAPI 会返回 `src/weaver/api/console.html` 提示页面，按上方步骤在 `frontend/` 执行 `npm ci` 与 `npm run build` 后重启 `weaver serve` 即可。
- **接入 `loom-arena` 闭环调优**：在 `loom-workspace` 运行 `.\loom.ps1 up -Mode exam -Detached` 会自动向 Weaver 注入 `arena_url`。注意 `loom-arena` 的 `total_score` 是风险分（越低越好），且 `mode="capture"` 采集要求基线卷为 `recorded_human`（真人录制）。
- **本地请求被代理拦截**：若本机设置了 `HTTP_PROXY` / `HTTPS_PROXY`（如 `127.0.0.1:7890`），脚本访问 `127.0.0.1` 端口时需设置 `trust_env=False` 或 `NO_PROXY=127.0.0.1,localhost`。

## 延伸阅读

- [AGENTS.md](AGENTS.md)（Agent 交接规范与工程铁律）
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)（完整控制路径与模块架构）
- [docs/VISION_AND_CALIBRATION.md](docs/VISION_AND_CALIBRATION.md)（视觉标定与复现命令）
- [docs/DEV_PLAN.md](docs/DEV_PLAN.md)（历史阶段与验收记录）
