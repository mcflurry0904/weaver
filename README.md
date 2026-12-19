# Weaver · Loom Phase 1

单槽视觉闭环。通过 loom-gateway 下发动作和标定，通过网关公告的相机 URL 取 JPEG。默认目标为 rack_01 / phone_01 的白底靶纸。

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

## 本机联调

```powershell
.\scripts\virtual.ps1 -Headless
```

脚本使用同级 virtual-loom-3d/backend/.venv 中的 virtual-loom、已有 frontend/dist、PATH 中的 loom-gateway 和本仓库 .venv。需要空闲端口 8760、8761、8770。它启动默认虚拟台面和网关 virtual 预设，使用 Program Files 下的 Chrome 渲染 Three.js，等待网关公告的两路快照脱离占位状态，执行 inspect 和一次闭环。在 finally 中停止本次启动的服务和无头渲染器。服务日志和独立 Chrome 缓存位于 artifacts。传 -Count 3 可跑三轮。去掉 -Headless 可打开默认浏览器，保持标签页可见，运行结束后可自行关闭页面。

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
| no actionable target | 核对策略、悬停偏移、视野和 before.png。黑边是投影到相机视野外的区域。 |
| UNVERIFIED | 对比 before、contact 和 after，检查掉帧或触点被挡。静止点击可能没有持久笔迹。 |
| RACK_BUSY | 查看 backoff 和 active_trace_id，排查其他控制者。重试有上限。 |
| hardware.alarm、RACK_ALARMED 或 WS_LOST | 用 trace_id 和 alarm_trace_id 对照网关日志。确认设备安全后由操作员处理，重新启动 Weaver。不会自动复位。 |

详见 [架构](docs/ARCHITECTURE.md)、[视觉标定](docs/VISION_AND_CALIBRATION.md) 和 [里程碑](docs/DEV_PLAN.md)。
