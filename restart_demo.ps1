<#
.SYNOPSIS
    一键重启 p2v_CosyVoice 数字人演示版服务（5004 端口，零付费演示）。

.DESCRIPTION
    本脚本只管理 5004 演示服务，不影响 5003 生产应用与 9892 数字人服务：
      1. 按端口找到真实的 Windows PID 并强制结束
      2. 以 UTF-8 无缓冲模式重新启动服务（run.py --demo），日志写入 logs\ 目录
      3. 健康检查

.EXAMPLE
    .\restart_demo.ps1
#>

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

# ── 路径与常量 ───────────────────────────────────────────────
$ProjectRoot = $PSScriptRoot
$Python      = 'C:\Users\admin\.conda\envs\p2v\python.exe'
$LogDir      = Join-Path $ProjectRoot 'logs'
$DemoPort    = 5004

if (-not (Test-Path $Python)) {
    Write-Host "[错误] 找不到 Python 解释器: $Python" -ForegroundColor Red
    Write-Host "       请修改本脚本顶部的 `$Python 变量指向你的 conda 环境" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }


function Stop-ServiceOnPort {
    <#  按端口找到真实 Windows PID 并结束进程。 #>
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
    Write-Host "  [$Label] 已停止 PID=$procId (原启动于 $since)" -ForegroundColor Yellow
}


function Wait-ForApp {
    <#  轮询直到拿到任意 HTTP 响应（未登录根路径会 302 到 /login，同样算存活）。 #>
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


function Start-DetachedProcess {
    param([string]$CommandLine, [string]$WorkingDir)
    $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $CommandLine
        CurrentDirectory = $WorkingDir
    }
    return $res.ReturnValue -eq 0
}


# ── 主流程 ───────────────────────────────────────────────────
Write-Host ''
Write-Host ('=' * 62) -ForegroundColor Cyan
Write-Host '  p2v_CosyVoice 数字人演示版（5004）重启' -ForegroundColor Cyan
Write-Host ('=' * 62) -ForegroundColor Cyan

Write-Host "`n[1/3] 停止旧进程" -ForegroundColor White
Stop-ServiceOnPort -Port $DemoPort -Label '5004'

Write-Host "`n[2/3] 启动服务" -ForegroundColor White
$logFile = Join-Path $LogDir 'app5004.log'
$cmd = "cmd.exe /c ""`"$Python`" -u run.py --port $DemoPort --digital-human --demo > `"$logFile`" 2> `"$logFile.err`""""
Start-DetachedProcess -CommandLine $cmd -WorkingDir $ProjectRoot | Out-Null
Write-Host "  [5004] 已启动，日志: $logFile" -ForegroundColor Green


Write-Host "`n[3/3] 健康检查" -ForegroundColor White
$ok = Wait-ForApp -Url "http://127.0.0.1:$DemoPort/" -TimeoutSec 30 -Label '5004'
if ($ok) {
    Write-Host "  [5004] ok  http://127.0.0.1:$DemoPort  （演示版 · 零付费）" -ForegroundColor Green
}

Write-Host ''
if ($ok) {
    Write-Host '演示版就绪 ✓' -ForegroundColor Green
    Write-Host "实时日志: Get-Content logs\app5004.log -Wait -Tail 20" -ForegroundColor DarkGray
} else {
    Write-Host '启动失败，请查看 logs\app5004.log' -ForegroundColor Red
}
Write-Host ''
exit $(if ($ok) { 0 } else { 1 })
