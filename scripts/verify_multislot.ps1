# 离线复验只使用合成图、模拟服务与本机 Chrome，不会启动外部机柜。
$ErrorActionPreference="Stop"
Push-Location (Resolve-Path "$PSScriptRoot/..")
$oldPort=$env:WEAVER_API_PORT
$oldGateway=$env:LOOM_GATEWAY_URL
$oldConfig=$env:WEAVER_CONFIG
$oldPath=$env:PATH
try {
    $env:WEAVER_API_PORT="8790"
    $env:LOOM_GATEWAY_URL="http://127.0.0.1:8760"
    $env:WEAVER_CONFIG=$null
    $python=(Resolve-Path ".venv/Scripts/python.exe").Path
    $weaver=(Resolve-Path ".venv/Scripts/weaver.exe").Path
    $null=New-Item -ItemType Directory -Force artifacts
    & $weaver validate-config
    if ($LASTEXITCODE) {throw "默认配置校验失败"}
    & $weaver validate-config --preset virtual
    if ($LASTEXITCODE) {throw "虚拟配置校验失败"}
    & $python -m ruff check src tests scripts/acceptance_phase2.py scripts/check_console.py
    if ($LASTEXITCODE) {throw "Ruff 检查失败"}
    & $python -m mypy src
    if ($LASTEXITCODE) {throw "类型检查失败"}
    & $python -m pytest -v -s --tb=short --cov=weaver --cov-report=term-missing --cov-fail-under=85
    if ($LASTEXITCODE) {throw "测试或覆盖率未达标"}
    $env:PATH="$(Resolve-Path '.venv/Scripts');$env:PATH"
    & npm.cmd --prefix frontend run typecheck
    if ($LASTEXITCODE) {throw "前端类型检查失败"}
    & npm.cmd --prefix frontend run build
    if ($LASTEXITCODE) {throw "前端构建失败"}
    & $python scripts/verify_ui_v2.py
    if ($LASTEXITCODE) {throw "控制台交互验收失败"}
    Write-Output "多槽离线复验通过，截图见 artifacts/ui_v2_1_preview/"
} finally {
    $env:PATH=$oldPath
    $env:WEAVER_API_PORT=$oldPort
    $env:LOOM_GATEWAY_URL=$oldGateway
    $env:WEAVER_CONFIG=$oldConfig
    Pop-Location
}
