# Run from a prepared Windows checkout. Only processes started here are stopped.
param([switch]$Headless, [ValidateRange(1,1000)][int]$Count=1,
      [ValidateSet("target","drift","feed","all","phase2","brain")][string]$Scenario="target",
      [string]$Slot="phone_01", [ValidateSet("normal","feed","popup","drift","all")][string]$Case="all")
$ErrorActionPreference="Stop"
$root=(Resolve-Path "$PSScriptRoot/..").Path
$sim=(Resolve-Path "$root/../virtual-loom-3d").Path
$gateway=(Resolve-Path "$root/../loom-gateway").Path
$python=(Resolve-Path "$root/.venv/Scripts/python.exe").Path
$daemon=(Resolve-Path "$sim/backend/.venv/Scripts/virtual-loom.exe").Path
$server=(Get-Command loom-gateway).Source
$log=New-Item -ItemType Directory -Force -Path "$root/artifacts/session-$([guid]::NewGuid())"
$started=@()
$previous=$env:PYTHONDONTWRITEBYTECODE
$previousGateway=$env:LOOM_GATEWAY_URL
$previousPort=$env:WEAVER_API_PORT
function Start-LoomService($file,$arguments,$name,$directory) {
    $p=Start-Process -FilePath $file -ArgumentList $arguments -WorkingDirectory $directory -PassThru -WindowStyle Hidden -RedirectStandardError "$log/$name.err" -RedirectStandardOutput "$log/$name.log"
    $script:started=@($p)+$script:started
    return $p
}
function Wait-LoomService($process,$url) {
    foreach ($index in 1..60) {
        if ($process.HasExited) { throw "Service exited. Check $log" }
        try {
            if ((Invoke-RestMethod $url -TimeoutSec 2).status -eq "ok") {return}
        } catch { Start-Sleep -Milliseconds 500 }
    }
    throw "Timeout waiting for $url. Check $log"
}
Push-Location $root
try {
    $env:PYTHONDONTWRITEBYTECODE="1"
    # 本脚本只操作本次启动的本地服务，不继承工作区里其他机柜的地址。
    $env:LOOM_GATEWAY_URL="http://127.0.0.1:8760"
    $env:WEAVER_API_PORT="8790"
    if ($Scenario -eq "brain" -and !$Headless) {throw "请添加 -Headless"}
    $ports=@(8760,8761,8770)
    $stageArgs="serve --config ../config/virtual_rack.yaml"
    if ($Scenario -eq "phase2") {
        $ports+=8790
        & $python scripts/acceptance_phase2.py stage $log.FullName
        if ($LASTEXITCODE -ne 0) {throw "生成八槽配置失败"}
        $stageArgs="serve --config `"$log/stage.yaml`""
    }
    $listeners=[System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    if ($listeners | Where-Object { $_.Port -in $ports }) {
        throw "Ports $ports must be free for this isolated session"
    }
    if (!(Test-Path "$sim/frontend/dist/index.html")) {throw "Missing frontend/dist/index.html"}
    $v=Start-LoomService $daemon $stageArgs "stage" "$sim/backend"
    Wait-LoomService $v "http://127.0.0.1:8770/health"
    $g=Start-LoomService $server "serve --preset virtual" "gateway" $gateway
    Wait-LoomService $g "http://127.0.0.1:8760/health"
    $url="http://127.0.0.1:8770/"
    if ($Headless) {
        $chrome=(Resolve-Path "$env:ProgramFiles/Google/Chrome/Application/chrome.exe").Path
        $profile="$root/artifacts/renderer-profile"
        if ($Scenario -eq "brain") {$profile="$log/renderer"}
        $browserArgs=@("--headless=new","--window-size=480,320","--no-first-run","--no-default-browser-check","--disable-background-networking","--user-data-dir=`"$profile`"")
        if ($Scenario -eq "brain") {$browserArgs+="--remote-debugging-port=0"}
        $browserArgs+=@("--disable-extensions","--disable-sync","--disable-component-update")
        $renderer=Start-LoomService $chrome ($browserArgs+@($url)) "renderer" $root
        if ($Scenario -ne "phase2" -and !$renderer.HasExited) {$renderer.PriorityClass="BelowNormal"}
    } else {
        Start-Process $url
    }
    $cameras=(Invoke-RestMethod "http://127.0.0.1:8760/api/v1/racks/rack_01/cameras").cameras
    foreach ($cam in $cameras) {
        $ready=$false
        foreach ($i in 1..60) {
            $frame=Invoke-WebRequest $cam.snapshot_url -UseBasicParsing -TimeoutSec 3
            if ($frame.Headers['X-Loom-Frame-Placeholder'] -notcontains '1') {$ready=$true; break}
            Start-Sleep -Milliseconds 500
        }
        if (!$ready) {throw "No stage frames. Check $log"}
    }
    if ($Scenario -eq "phase2") {
        & $python scripts/acceptance_phase2.py prepare $log.FullName
        if ($LASTEXITCODE -ne 0) {throw "Matrix setup failed. Check $log"}
        $weaver=(Resolve-Path "$root/.venv/Scripts/weaver.exe").Path
        $null=Start-LoomService $weaver "serve --autostart --config `"$log/matrix.yaml`" --db `"$log/weaver.db`"" "weaver" $root
        & $python scripts/acceptance_phase2.py verify $log.FullName
    } elseif ($Scenario -eq "brain") {
        & $python scripts/brain_cases.py $log.FullName $Case
    } else {
        & $python scripts/acceptance.py $Scenario.ToLowerInvariant() $log.FullName $Slot $Count
    }
    if ($LASTEXITCODE -ne 0) {throw "Run failed. See artifacts and $log"}
} finally {
    foreach ($p in $started) {
        if (!$p.HasExited) {taskkill.exe /PID $p.Id /T /F 2>$null | Out-Null}
    }
    $env:PYTHONDONTWRITEBYTECODE=$previous
    $env:LOOM_GATEWAY_URL=$previousGateway
    $env:WEAVER_API_PORT=$previousPort
    Pop-Location
}
