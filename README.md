# Weaver v2 · Loom 机柜视觉操控台

Weaver 通过 loom-gateway 下发动作和标定，通过网关公告的相机 URL 取 JPEG。单槽命令默认操作 rack_01 / phone_01 的白底靶纸。`serve` 管理一个机柜的全部已注册槽位。

## 安装和离线验收

在仓库根目录执行，Python 3.11+。下面使用 PowerShell 和 uv，也可以使用 venv 和 pip。

```powershell
uv venv --python 3.12
.\.venv\Scripts\Activate.ps1
uv pip install -e ".[dev]"
ruff check src tests
mypy src
pytest -v --cov=weaver --cov-report=term-missing
weaver validate-config
weaver validate-config --preset virtual
```

安装好依赖后，测试只用合成图像和本机临时 HTTP/WS 服务。无需启动上游、浏览器、硬件或 API Key。

## Weaver v2 单机位操控台

一个 `weaver serve` 进程管理一个机柜，默认在 [127.0.0.1:8790](http://127.0.0.1:8790/) 提供管理接口与操控台。请先确认 `LOOM_GATEWAY_URL`、机柜和工作区配置。服务连上网关后会按原策略巡航，单步确认适用于显式派发的宏。底层手控和原有 CLI 仍直接执行。管理面没有登录认证，仅限可信本机。

### 首次准备和启动

从仓库根目录执行，先按上节安装并激活 Python 环境。安装依赖和构建需要 Node，开发时也需要 Node。这里使用 React 18、TypeScript、Vite 6 和 Ant Design 5。

```powershell
npm --prefix frontend ci
npm --prefix frontend run typecheck
npm --prefix frontend run build
```

- 开发热更新运行 `python scripts/dev_ui.py`，打开 Vite 显示的地址，默认 http://127.0.0.1:5173/ 。它启动前台 Weaver 并把同源 API、SSE 代理到 8790。已有后端时只运行 `npm --prefix frontend run dev`。
- 生产托管运行 `weaver serve --open`。FastAPI 从本仓库的 `frontend/dist/` 直接提供页面和本地依赖，可在构建机打包后复制整个 dist 目录到相同位置。运行时无需 Node 或 CDN。构建缺失时根路径显示准备提示，API 可继续使用。
- 已配置对应网关和台面时，两个启动命令均可追加 `--preset virtual`。服务端口按 `--port`、`WEAVER_API_PORT`、YAML 的次序取值。开发脚本固定后端端口 8790。每个机柜只启动一个服务，按 Ctrl+C 退出。

### 一次宏的使用流程

1. 在左栏选择机位，核对业务档案和实际页面。档案只决定业务模板。默认由槽位策略初始化 `web_mock / target_grid` 或 `web_mock / feed_scroll`，通过“机位档案”可保存名称、业务类型、卡带和默认模式。
2. 在右侧选择模板，或输入“连击 3 次靶心”“浏览 2 屏并互动”“重标定”。自然语言只生成预览，确认后才加入队列。选择 `magic-cloth / qq` 可试“对A打字发送-你好呀”和“给A点赞”。这些步骤只在本地核验联系人、草稿与动作顺序，不发送消息、不点赞、不触碰手机。无需模型密钥。
3. 默认单步模式先悬停取景。橙色预览区显示拟触点或滑动方向。放行后重新取帧，目标改变会再次请求确认。重算舍弃旧意图，中止结束整条宏。切换模式不代替当前审批。半托管对风险、识别不确定或验收失败的步骤申请人工处理。全托管仍检查图像和行程，不能安全执行时失败停止。
4. 点击中央分镜回看叠图、原图或操作前后对比。电量、温度单独画曲线。右下角队列可切换范围、调整显式宏的顺序或取消。底栏打开近五分钟的多机泳道。

### 暂停、急停与评测

- 软暂停停止新派发，网关已接受的动作可以收尾。机位暂停、热保护、告警锁定各自独立。
- 硬件急停需要二次确认。Weaver 立即冻结机柜、锁住审批并向网关发送原因。**网关未确认时只能确定本地已锁定，请现场核查设备。** 手动急停不会自动复位。排险后再用“复位熔断”，确认空闲和抬笔后才恢复。保留的自毁入口未装配，始终返回 501。
- 在顶栏选择 loom-eval 或 loom-arena 并打开 Eval 让路。看到“接管，Weaver 只读”后再启动外部评测。外部程序完全停止后关闭开关。让路状态写入数据库，重启仍有效。急停始终可用。
- 可选 `ecosystem.eval_url` 和 `ecosystem.arena_url` 默认指向本机的 8780 和 8791。底栏徽章只表示 HTTP 可达性。

### 离线端到端验收

安装好开发依赖和本机 Chrome、构建好页面后运行 `npm --prefix frontend run test:e2e`。该命令启动临时八机 Mock、独立 SQLite、真实 `weaver serve` 和 Playwright。浏览器只访问本次回环服务。截图放在 `artifacts/ui_v2_preview/`。完整复验也可执行 `.\scripts\verify_multislot.ps1`。详见[接口与状态机](docs/ARCHITECTURE.md)和[验收记录](docs/DEV_PLAN.md)。

## Phase 2 多槽服务

已准备好下节所列虚拟栈依赖时，一条命令启动 matrix_8、网关、Chrome 和本机管理服务。额外需要空闲端口 8790。

```powershell
.\scripts\virtual.ps1 -Headless -Scenario phase2
```

外部脚本在虚拟台面将奇数槽设为 target_grid、偶数槽设为 feed_scroll。先等待调度器自动轮换，再向其余槽位注入高优任务。实测 8 槽共 11 轮通过，其中常规 5 轮、管理任务 6 轮。报告、下载的对比图和独立 SQLite 位于 `artifacts/session-*/`，原图和 JSONL 位于 `artifacts/tr_*/`。查看 [验收记录](docs/DEV_PLAN.md) 获取具体路径。

接入已有网关时，先配置相机参考点、每槽策略与工作区。超过 4 槽需要显式提供 references。虚拟预设的固定参考点适用于 matrix_8。每个机柜仅运行一个服务进程，服务启动后自动参排。不要同时用单槽命令操作同一机柜。

混合机型共用机柜时，按 USB-C 豁口朝下装夹。每槽在网关登记实际 `screen_resolution`、有效显示区四角和 `safe_margin_mm`，宽下巴和夹爪不计入显示区。默认允许的绝对偏航上限为 `max_auto_yaw_deg: 15.0`。纯白矩形无法靠轮廓区分正放与倒放，有固定暗色挖孔或灵动岛时可按槽配置 [顶部标记校验](docs/VISION_AND_CALIBRATION.md#漂移和安检)。

```powershell
weaver serve --preset virtual
# 在另一终端执行
weaver status
weaver status --slot phone_02
weaver pause --slot phone_02
weaver resume --slot phone_02
weaver pause
weaver resume
$api = 'http://127.0.0.1:8790/api/v1'
$rack = "$api/racks/rack_01"
Invoke-RestMethod "$rack/slots"
$task = Invoke-RestMethod "$rack/slots/phone_02/tasks" -Method Post -ContentType application/json -Body '{"kind":"run_once","policy":"feed_scroll"}'
Invoke-RestMethod "$api/traces/$($task.trace_id)"
Invoke-WebRequest "$api/slots/phone_02/latest-overlay.png" -OutFile latest.png
```

- 管理面默认仅监听 127.0.0.1，无认证。请限可信本机访问。自定义配置时，服务与管理命令使用同一份 `--config`。调度参数见 `config/weaver.yaml`，存储默认 `artifacts/weaver.db`，可用 `serve --db` 覆盖。
- `pause` 暂停调度，已被网关接收的动作仍可能完成。暂停期间继续接收遥测。热保护、人工暂停和标定故障独立生效。槽位进入 FAULTED 后，检查环境并通过 tasks 提交 `{"kind":"recalibrate"}`，通过视觉安检才恢复。
- **仅 serve 对普通故障尝试自动复位**。人工急停需要手动解除。默认最多尝试 2 次，不回零。现场不允许自动复位时，将 `circuit_breaker.max_reset_attempts` 设为 0。CIRCUIT_OPEN 跨重启保持。现场确认安全且网关已解除告警后执行 `weaver reset-breaker`，需要同时请求一次网关复位时使用 `weaver reset-breaker --reset`。两者均要求回读空闲且压头已抬起。
- 网关无电源接口时记录告警，管理面显示 `power_supported=false`。缺少 WS 遥测时回退到 REST。请核对 `last_power_ms` 判断读数是否过期。服务不会替代硬件温控或急停保护。

## Phase 1 本机联调

```powershell
.\scripts\virtual.ps1 -Headless -Scenario target
.\scripts\virtual.ps1 -Headless -Scenario drift
.\scripts\virtual.ps1 -Headless -Scenario feed
# 共用一次虚拟栈启动，依次执行三项
.\scripts\virtual.ps1 -Headless -Scenario all
```

脚本使用同级 virtual-loom-3d/backend/.venv 中的 virtual-loom、已有 frontend/dist、PATH 中的 loom-gateway 和本仓库 .venv。需要空闲端口 8760、8761、8770。脚本启动默认虚拟台面和网关 virtual 预设，使用 Program Files 下的 Chrome 渲染 Three.js，等待两路快照脱离占位状态后运行验收。在 finally 中停止本次启动的服务和无头渲染器。去掉 -Headless 可打开默认浏览器，保持标签页可见。可选 -Slot phone_01 和 -Count 3，后者重复基线或信息流，漂移只注入一次。

| 场景 | 通过条件 |
| --- | --- |
| target | 80 ms 轻触后重新悬停，确认靶环稳定、上报落点在靶内、顶部 taps 数字区域变化 |
| drift | 基线通过后仅拖动虚拟手机，验证网关标定未同步改变。检查自动 PATCH、重新取帧和点击，四角最大误差 < 1 mm 且偏角误差 < 0.5° |
| feed | 切换到 feed_scroll，检测标题、上滑，抬笔后至少两行标题呈现一致的向上位移 |

本机 Three.js 独立场景实测（2026-12-19，phone_01）通过。注入 (+6, −4) mm、顺时针 5° 后，自动 PATCH 一次，最大角点误差 **0.5381 mm**，偏角误差 **0.0093°**，重新取帧后 80 ms 轻触命中。信息流上滑后，三行卡片标题平均上移 **75.67 个拉正画布像素**。详见 [验收记录](docs/DEV_PLAN.md)。

只有 `scripts/acceptance.py` 负责注入和读取模拟器真值。网关 PATCH 会触发虚拟驱动整槽 PUT，可能改变物理位姿。故在注入后立即将独立导出的物理角点写入 `artifacts/session-*/injected.json`，运行结束后用它评估网关回读，并另存回写后的物理位置。每次验收的 `acceptance.json` 包含指标和 trace 目录。浏览器只复用 `artifacts/renderer-profile`，产物和缓存都由 .gitignore 排除。

只想接入已运行的虚拟栈时，不用脚本。手动启动时，在 virtual-loom-3d/backend 执行 `virtual-loom serve` 并打开 http://127.0.0.1:8770/ ，在 loom-gateway 根目录执行 `loom-gateway serve --preset virtual`。然后在 Weaver 虚拟环境执行以下命令。

```powershell
weaver inspect --preset virtual
weaver run-once --preset virtual --slot phone_01
weaver run --preset virtual --policy target_grid --count 3
weaver recalibrate --preset virtual --slot phone_01
```

- inspect 只读。recalibrate 会按需移开横梁，并强制用通过安检的视觉结果更新槽位，不执行业务点击。
- run-once 执行一轮，发现漂移时允许一次纠偏重试。run 不带 --count 时持续运行，Ctrl+C 退出。连续未命中计数和自动拟合的 H 保存在当前 runner 内。
- 在上游页面切到信息流后，执行 `weaver run-once --preset virtual --policy feed_scroll`。策略选择不会修改手机模式。上游没有可见的点赞按钮，因此使用上滑和卡片位移验证。当前网关的槽位更新会转发整槽 PUT，虚拟端可能把 mock_mode 恢复为 target_grid。
- 退出码 0 表示成功，1 表示未验证命中，2 表示参数、通信、告警或视觉错误。产物存于 `artifacts/<trace_id>/events.jsonl` 和同目录 PNG。截图可能含屏幕内容，默认不入库。

## 配置和排障

--config 和 --preset 互斥，优先于 WEAVER_CONFIG。默认从当前目录向上查找 config/weaver.yaml 或 config/presets/名称.yaml，再查源码目录对应的仓库根。预设使用自身 YAML 和模型默认值。validate-config 不联网。接入其他工作台前核对行程、避让点、参考面、相机安装和分辨率。

| 现象 | 检查 |
| --- | --- |
| no fresh non-placeholder frame | 保持 3D 页面渲染，检查相机帧号、Unix 毫秒时钟和网络延时。只启动 daemon 会持续返回占位图。 |
| expected one plausible screen | 查看 rejected.png，确认无遮挡、白底屏幕清晰且参考点与当前分辨率匹配。虚拟预设使用默认 1280×720 俯视图。 |
| ORIENTATION_ANOMALY | 该槽停止自动纠偏。检查头朝上、偏航、分辨率和可选顶部标记，摆正后提交 recalibrate。 |
| no actionable target | 核对策略、悬停偏移、视野和 before.png。黑边是投影到相机视野外的区域。 |
| UNVERIFIED | 检查 verification.png 的目标框、落点和放大的计数区域，或卡片标题框。核对悬停视野、遮挡和模式。 |
| RACK_BUSY | 查看 backoff 和 active_trace_id，排查其他控制者。重试有上限。 |
| hardware.alarm、RACK_ALARMED 或 WS_LOST | 用 trace_id 和 alarm_trace_id 对照网关日志。单槽命令停止，需人工检查。serve 遇到告警会按预算受控复位，连接中断则冻结到重连核验通过。 |

详见 [架构](docs/ARCHITECTURE.md)、[视觉标定](docs/VISION_AND_CALIBRATION.md) 和 [里程碑](docs/DEV_PLAN.md)。
