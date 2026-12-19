# 离线复验，仅使用本地数据和模拟服务。
$ErrorActionPreference = "Stop"
Push-Location (Resolve-Path "$PSScriptRoot/..")
try {
    $python = (Resolve-Path ".venv/Scripts/python.exe").Path
    & $python -m ruff check src tests scripts/brain_cases.py scripts/replay.py scripts/vision_bench.py scripts/vision_compare.py scripts/vision_report.py scripts/colab_bench.py
    if ($LASTEXITCODE) {throw "Ruff 检查失败"}
    & $python -m mypy src
    if ($LASTEXITCODE) {throw "类型检查失败"}
    & $python -m pytest -v --cov=weaver --cov-report=term --cov-fail-under=85
    if ($LASTEXITCODE) {throw "测试或覆盖率未通过"}
    & $python scripts/vision_report.py
    if ($LASTEXITCODE) {throw "视觉指标复算失败"}
    & $python scripts/replay.py
    if ($LASTEXITCODE) {throw "轨迹核对失败"}
    Write-Output "离线复验完成，可打开 reports/traces/index.html 查看回放"
} finally {
    Pop-Location
}
