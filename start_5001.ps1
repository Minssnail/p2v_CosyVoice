<#
.SYNOPSIS
    启动/重启 5001 主应用服务，并确保 CosyVoice 多实例语音服务正常运行。

.DESCRIPTION
    1. 检查 CosyVoice 多实例语音集群 (端口 9880-9884)：
       - 若已在运行且健康，则直接复用现有 GPU 实例，避免重复加载 20GB 显存；
       - 若某端口未启动，则自动拉起对应的 api_server.py 实例。
    2. 停止并重新启动 5001 端口服务 (run.py --port 5001)，加载最新代码，日志输出至 logs\app5001.log。
    3. 执行健康检查，验证 5001 服务可访问性与语音集群发现。

.PARAMETER RestartVoice
    强制重启所有 CosyVoice 语音实例（默认不重启，直接复用健康实例）。

.EXAMPLE
    .\start_5001.ps1
    .\start_5001.ps1 -RestartVoice
#>

[CmdletBinding()]
param(
    [switch]$RestartVoice
)

$ErrorActionPreference = 'Stop'

# ── 路径与常量 ───────────────────────────────────────────────
$ProjectRoot = $PSScriptRoot
$Python      = 'C:\Users\admin\.conda\envs\p2v\python.exe'
$CosyPython  = 'C:\Users\admin\.conda\envs\cosyvoice\python.exe'
$CosyDir     = 'E:\cosyVoice\CosyVoice'
$LogDir      = Join-Path $ProjectRoot 'logs'
$AppPort     = 5001
$VoicePorts  = 9880..9884

if (-not (Test-Path $Python)) {
    Write-Host "[错误] 找不到 p2v Python 解释器: $Python" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }


function Stop-ServiceOnPort {
    param([int]$Port, [string]$Label)

    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if (-not $conn) {
        Write-Host "  [$Label] 端口 $Port 未被占用，无需停止" -ForegroundColor DarkGray
        return
    }
    $procId = ($conn | Select-Object -First 1).OwningProcess
    $proc   = Get-Process -Id $procId -ErrorAction SilentlyContinue
    $since  = if ($proc) { $proc.StartTime.ToString('MM-dd HH:mm') } else { '未知' }
    Stop-Process -Id $procId -Force
    Start-Sleep -Milliseconds 600
    Write-Host "  [$Label] 已停止旧进程 PID=$procId (原启动于 $since)" -ForegroundColor Yellow
}


function Test-VoiceHealth {
    param([int]$Port)
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 3 -ErrorAction Stop
        if ($resp.status -eq 'ok') { return $true }
    } catch {}
    return $false
}


function Start-DetachedProcess {
    param([string]$CommandLine, [string]$WorkingDir)
    $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $CommandLine
        CurrentDirectory = $WorkingDir
    }
    return $res.ReturnValue -eq 0
}


function Start-VoiceInstance {
    param([int]$Port)
    $logFile = Join-Path $LogDir "cosyvoice_$Port.log"
    $cmd = "cmd.exe /c ""`"$CosyPython`" api_server.py --port $Port --workers 1 --fp16 > `"$logFile`" 2> `"$logFile.err`""""
    Start-DetachedProcess -CommandLine $cmd -WorkingDir $CosyDir | Out-Null

    Write-Host "  [Voice $Port] 启动中，等待模型载入..." -ForegroundColor Cyan
    $deadline = (Get-Date).AddSeconds(45)
    while ((Get-Date) -lt $deadline) {
        if (Test-VoiceHealth -Port $Port) {
            Write-Host "  [Voice $Port] 就绪 (GPU 加速已就绪)" -ForegroundColor Green
            return $true
        }
        Start-Sleep -Seconds 2
    }
    Write-Host "  [Voice $Port] 启动超时，请查看 $logFile" -ForegroundColor Red
    return $false
}


function Wait-ForApp {
    param([string]$Url, [int]$TimeoutSec = 30, [string]$Label)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest -Uri $Url -TimeoutSec 5 -UseBasicParsing -ErrorAction Stop | Out-Null
            return $true
        } catch {
            if ($_.Exception.Response) { return $true }
            Start-Sleep -Milliseconds 800
        }
    }
    Write-Host "  [$Label] 健康检查超时 (${TimeoutSec}s)" -ForegroundColor Red
    return $false
}


# ── 主流程 ───────────────────────────────────────────────────
Write-Host ''
Write-Host ('=' * 62) -ForegroundColor Cyan
Write-Host '  p2v 5001 服务与多实例语音服务启动管理' -ForegroundColor Cyan
Write-Host ('=' * 62) -ForegroundColor Cyan

# 1. 管理 CosyVoice 多实例语音服务
Write-Host "`n[1/3] 检查并管理 CosyVoice 多实例语音服务 (9880-9884)" -ForegroundColor White

if ($RestartVoice) {
    Write-Host "  [Notice] 参数要求重启所有语音实例..." -ForegroundColor Yellow
    foreach ($p in $VoicePorts) {
        Stop-ServiceOnPort -Port $p -Label "Voice $p"
    }
}

$voiceReadyCount = 0
foreach ($p in $VoicePorts) {
    $healthy = Test-VoiceHealth -Port $p
    if ($healthy) {
        Write-Host "  [Voice $p] 已在运行且状态正常 (复用 GPU 进程)" -ForegroundColor Green
        $voiceReadyCount++
    } else {
        Write-Host "  [Voice $p] 未运行或未响应，正在启动..." -ForegroundColor Yellow
        Stop-ServiceOnPort -Port $p -Label "Voice $p"
        if (Start-VoiceInstance -Port $p) {
            $voiceReadyCount++
        }
    }
}

Write-Host "  CosyVoice 可用实例数: $voiceReadyCount / $($VoicePorts.Count)" -ForegroundColor Cyan


# 2. 重启 5001 主应用服务
Write-Host "`n[2/3] 启动 5001 主应用服务" -ForegroundColor White
Stop-ServiceOnPort -Port $AppPort -Label '5001'

$appLog = Join-Path $LogDir 'app5001.log'
$cmd = "cmd.exe /c ""`"$Python`" -u run.py --port $AppPort > `"$appLog`" 2> `"$appLog.err`""""
Start-DetachedProcess -CommandLine $cmd -WorkingDir $ProjectRoot | Out-Null

Write-Host "  [5001] 已在后台启动，日志: $appLog" -ForegroundColor Green


# 3. 健康检查与集群发现
Write-Host "`n[3/3] 服务健康检查与集群联动验证" -ForegroundColor White
$appOk = Wait-ForApp -Url "http://127.0.0.1:$AppPort/" -TimeoutSec 30 -Label '5001'

if ($appOk) {
    Write-Host "  [5001] 主应用服务就绪: http://127.0.0.1:$AppPort" -ForegroundColor Green
} else {
    Write-Host "  [5001] 启动异常，请查看 $appLog" -ForegroundColor Red
}

# 验证 5001 动态发现多实例语音服务
Write-Host "`n验证 CosyVoice 集群发现:" -ForegroundColor White
$probeCmd = @"
import sys, os
sys.path.insert(0, os.getcwd())
import asyncio
from ppt2video_engine import _discover_cosyvoice_instances
instances = asyncio.run(_discover_cosyvoice_instances())
print(f'  已发现活跃语音实例数: {len(instances)}')
for inst in instances:
    print(f'    -> {inst}')
"@

Push-Location $ProjectRoot
$probeFile = Join-Path $env:TEMP "p2v_probe_cosy_$PID.py"
[System.IO.File]::WriteAllText($probeFile, $probeCmd, [System.Text.UTF8Encoding]::new($false))
try {
    & $Python $probeFile 2>&1 | ForEach-Object { Write-Host $_ -ForegroundColor DarkGray }
} catch {
    Write-Host "  集群发现检查出现异常: $_" -ForegroundColor Yellow
} finally {
    Remove-Item $probeFile -ErrorAction SilentlyContinue
    Pop-Location
}

Write-Host ''
if ($appOk -and $voiceReadyCount -gt 0) {
    Write-Host "全部服务就绪 ✓" -ForegroundColor Green
    Write-Host "访问地址: http://127.0.0.1:$AppPort" -ForegroundColor Cyan
    Write-Host "实时日志: Get-Content logs\app5001.log -Wait -Tail 20" -ForegroundColor DarkGray
} else {
    Write-Host "存在异常，请检查上方提示与 logs\app5001.log" -ForegroundColor Red
}
Write-Host ''
