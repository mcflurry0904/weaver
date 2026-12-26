# Weaver · Loom Phase 1 / Phase 2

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

## 打开多槽控制台

如果同级目录已经配置好本机 `loom-workspace`，在 Weaver 根目录执行 `..\loom-workspace\loom.ps1 up -Web` 即可启动虚拟台面、渲染器、网关和控制台。已启动时用 `..\loom-workspace\loom.ps1 status -Web`，关闭整套服务用 `..\loom-workspace\loom.ps1 down`。

已准备好本机虚拟网关、八槽台面和渲染页面时，在仓库根目录运行这一行。

```powershell
.\.venv\Scripts\weaver.exe serve --preset virtual --open
```

浏览器会在服务开始监听后打开 [本机控制台](http://127.0.0.1:8790/)。这条命令只启动 Weaver。它会自动连接网关并开始调度，按 Ctrl+C 退出。使用前请确认 `LOOM_GATEWAY_URL` 指向预期机柜。管理端口按 `serve --port`、`WEAVER_API_PORT`、YAML 的顺序取值。去掉 `--open` 可继续使用原来的无界面启动方式。

首页由 FastAPI 直接返回一个 HTML 文件，采用 Ant Design 6 的主题变量、基础样式和图标，交互用原生 HTML 和 JS 实现。无需 React、Node、构建工具或 CDN。[第三方许可](src/weaver/api/ANT_DESIGN_LICENSE.txt)随服务一起发布。管理面无登录认证，只在可信本机使用。

- **机柜监控**可筛选活跃或异常槽位，查看电量、温度、默认策略和叠图。选择“默认策略”会使用该槽的配置。手动指定其他策略不会切换手机画面。机柜熔断时，请确认现场安全后再操作复位。
- **任务队列**显示正在执行的槽位、按优先级排序的前 20 项等待任务，以及过期后重新观察的累计次数。
- **运行轨迹**支持按槽查询，在最近 100 条记录中搜索轨迹 ID 或事件名。打开详情后可展开事件，查看参数和快照。

[桌面预览](reports/console_ant_desktop.png) · [手机预览](reports/console_ant_mobile.png)。截图来自独立模拟服务，桌面叠图取自此前的虚拟八槽联调。

本机已安装开发依赖和 Chrome 时，可用以下命令离线验证调度、管理 API 和浏览器交互。该脚本使用临时模拟服务，结束后不保留监听端口。

```powershell
.\scripts\verify_multislot.ps1
```

查看[此前的多槽验收报告](reports/multislot_summary.md)。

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
- **仅 serve 自动复位**。默认最多尝试 2 次，不回零。现场不允许自动复位时，将 `circuit_breaker.max_reset_attempts` 设为 0。CIRCUIT_OPEN 跨重启保持。现场确认安全且网关已解除告警后执行 `weaver reset-breaker`，需要同时请求一次网关复位时使用 `weaver reset-breaker --reset`。两者均要求回读空闲且压头已抬起。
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
