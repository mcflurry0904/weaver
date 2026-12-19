# DECISIONS.md - 技术决策与踩坑记录

> 每做一个关键选型（如最终选用的视觉模型、Prompt 输出格式、降级方案）或踩到环境/依赖/接口坑，按时间顺序追加记录，方便明早复盘。

## 初始约定
- 2026-12-19：全部操作在 Windows 原生 PowerShell 中执行，不使用 WSL，复用本地代理与系统环境变量。
- 2026-12-19：若 M2 的 Colab 环节连续 3 次失败，优先保底完成 M3~M5，不阻塞整晚任务。
## M0
- 根目录只有 AGENT.md，已完整读取并按其中的通宵规范执行。保留原有未提交修改。
- HF 凭据只在 Windows 用户范围可见。colab new -s 名称 --gpu T4，upload -s 名称 本地 远程，exec -s 名称 -f 文件 --timeout 秒，download -s 名称 远程 本地，stop -s 名称 后核对 status 和 sessions。
- 两档均用 /chat/completions，messages 的 content 放 text 和可选 image_url 数据 URI，thinking.type=disabled，response_format.type=json_object。Lite 红圆小图和 Pro 文本都正确返回，分别 1499、192 token，无需试备用接口。artifacts/ark.sqlite 在发送前用事务占用一次预算，后续共用。

## M1
- 复用 Phase 1 测试的 grid 素材，画布 640×980。固定种子，靶环中心随机，真值为半径 40 的圆框，不含十字突出部分。按测试槽 72×160 毫米等比例换算。漏检计未命中，距离单列有效预测。

## M2
- 无字圆靶不能用文字框代表目标。对比 OpenCV 霍夫圆、边缘模板与 torchvision MobileNetV3 Small 的预训练特征滑窗匹配。模型公开，CLI 的 --env 需要把值放进参数，因此不传任何密钥。先在本机留两组 CPU 结果。
- 三方同图实测，按命中率优先选边缘模板（69/72），霍夫圆作为 CPU 快速基线。MobileNetV3 用单个手绘参考，不加拒识门槛，远处误检会显著拉高均值。

## M3
- 云端脚本与本地适配器共用同一个 rings.py，避免实现漂移。异步接口用独立线程跑 OpenCV，超时丢弃结果，不会中断底层运算。
