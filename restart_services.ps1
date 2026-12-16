<#
.SYNOPSIS
    一键重启 p2v_CosyVoice 的两个后台服务（9892 数字人服务 + 5003 主应用）。

.DESCRIPTION
    改完 Python 代码后必须重启服务才会生效——Python 在进程启动时就把模块载入内存，
    之后修改源文件对已运行的进程没有任何影响。本项目已因此踩坑两次：
    改了合成布局却发现成片没变化，实际是进程还跑着启动时的旧代码。

    本脚本做三件事：
      1. 按端口找到真实的 Windows PID 并强制结束（Git Bash 的 kill $! 拿到的是
         Bash 内部 PID，杀不掉真实进程，这是另一个踩过的坑）
      2. 以 UTF-8 无缓冲模式重新启动服务，日志写入 logs\ 目录
      3. 健康检查，并回显关键运行参数（provider / 余额 / 引擎 / 布局）

.PARAMETER Only
    只重启指定服务：dh（仅 9892）| app（仅 5003）| all（默认，两个都重启）

.PARAMETER NoDigitalHuman
    5003 不启用数字人功能（不加 --digital-human）

.EXAMPLE
    .\restart_services.ps1
    .\restart_services.ps1 -Only dh
    .\restart_services.ps1 -NoDigitalHuman
#>

[CmdletBinding()]
param(
    [ValidateSet('all', 'dh', 'app')]
    [string]$Only = 'all',

    [switch]$NoDigitalHuman
)

$ErrorActionPreference = 'Stop'

# ── 路径与常量 ───────────────────────────────────────────────
$ProjectRoot = $PSScriptRoot
$Python      = 'C:\Users\admin\.conda\envs\p2v\python.exe'
$LogDir      = Join-Path $ProjectRoot 'logs'
$DhPort      = 9892
$AppPort     = 5003

if (-not (Test-Path $Python)) {
    Write-Host "[错误] 找不到 Python 解释器: $Python" -ForegroundColor Red
    Write-Host "       请修改本脚本顶部的 `$Python 变量指向你的 conda 环境" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }


function Stop-ServiceOnPort {
    <#  按端口找到真实 Windows PID 并结束进程。
        不能用 Bash 的 kill——那拿到的是 Bash 内部 PID，杀不掉真实进程。 #>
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


function Start-DetachedProcess {
    param([string]$CommandLine, [string]$WorkingDir)
    $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $CommandLine
        CurrentDirectory = $WorkingDir
    }
    return $res.ReturnValue -eq 0
}


function Start-BackgroundService {
    <#  后台独立进程启动服务，日志重定向到文件。
        使用 Win32_Process 脱离当前终端控制，确保进程长期常驻后台。 #>
    param([string]$ScriptArgs, [string]$LogFile, [string]$Label)

    $cmd = "cmd.exe /c ""`"$Python`" -u $ScriptArgs > `"$LogFile`" 2> `"$LogFile.err`""""
    Start-DetachedProcess -CommandLine $cmd -WorkingDir $ProjectRoot | Out-Null

    Write-Host "  [$Label] 已启动，日志: $LogFile" -ForegroundColor Green
}



function Wait-ForHealth {
    <#  轮询健康检查端点，返回响应对象或 $null #>
    param([string]$Url, [int]$TimeoutSec = 30, [string]$Label)

    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-RestMethod -Uri $Url -TimeoutSec 5 -ErrorAction Stop
            return $r
        } catch {
            Start-Sleep -Milliseconds 800
        }
    }
    Write-Host "  [$Label] 健康检查超时 (${TimeoutSec}s)" -ForegroundColor Red
    return $null
}


# ── 主流程 ───────────────────────────────────────────────────
Write-Host ''
Write-Host ('=' * 62) -ForegroundColor Cyan
Write-Host '  p2v_CosyVoice 服务重启' -ForegroundColor Cyan
Write-Host ('=' * 62) -ForegroundColor Cyan

$doDh  = $Only -in @('all', 'dh')
$doApp = $Only -in @('all', 'app')

# 停止
Write-Host "`n[1/3] 停止旧进程" -ForegroundColor White
if ($doApp) { Stop-ServiceOnPort -Port $AppPort -Label '5003' }   # 先停上游，避免请求打到半启动的下游
if ($doDh)  { Stop-ServiceOnPort -Port $DhPort  -Label '9892' }

# 启动
Write-Host "`n[2/3] 启动服务" -ForegroundColor White
if ($doDh) {
    Start-BackgroundService -ScriptArgs "heygen_dh_service.py --port $DhPort" `
                            -LogFile (Join-Path $LogDir 'heygen9892.log') -Label '9892'
}
if ($doApp) {
    $appArgs = "run.py --port $AppPort"
    if (-not $NoDigitalHuman) { $appArgs += ' --digital-human' }
    Start-BackgroundService -ScriptArgs $appArgs `
                            -LogFile (Join-Path $LogDir 'app5003.log') -Label '5003'
}

# 健康检查
Write-Host "`n[3/3] 健康检查" -ForegroundColor White
$ok = $true

if ($doDh) {
    $h = Wait-ForHealth -Url "http://127.0.0.1:$DhPort/api/health" -Label '9892'
    if ($h) {
        Write-Host "  [9892] $($h.status)  provider=$($h.provider)  engine=$($h.engine)" -ForegroundColor Green
        Write-Host "         余额: $($h.credits_remaining) $($h.credits_unit)  已缓存形象: $($h.cached_avatars)" -ForegroundColor DarkGray
        if (-not $h.cloud_reachable) {
            Write-Host '         [警告] cloud_reachable=false，云端不可达' -ForegroundColor Red
            $ok = $false
        }
    } else { $ok = $false }
}

if ($doApp) {
    # 未登录时根路径会 302 跳到 /login，让 Invoke-WebRequest 自行跟随即可拿到 200。
    # 不要加 -MaximumRedirection 0——PowerShell 5.1 遇到未跟随的重定向会直接抛异常，
    # 会把"其实已经正常启动"的服务误判为启动失败。
    # 判定标准：只要拿到任意 HTTP 响应就说明服务存活；仅连接失败才算没起来。
    $deadline = (Get-Date).AddSeconds(30)
    $appUp = $false
    while ((Get-Date) -lt $deadline) {
        try {
            Invoke-WebRequest -Uri "http://127.0.0.1:$AppPort/" -TimeoutSec 5 `
                              -UseBasicParsing -ErrorAction Stop | Out-Null
            $appUp = $true; break
        } catch {
            if ($_.Exception.Response) { $appUp = $true; break }
            Start-Sleep -Milliseconds 800
        }
    }
    if ($appUp) {
        Write-Host "  [5003] ok  http://127.0.0.1:$AppPort" -ForegroundColor Green
    } else {
        Write-Host '  [5003] 启动失败，请查看 logs\app5003.log' -ForegroundColor Red
        $ok = $false
    }
}

# 关键配置回显——确认新代码/新配置真的载入了
if ($ok) {
    Write-Host "`n当前生效配置:" -ForegroundColor White
    $probe = @'
import sys, os
sys.path.insert(0, os.getcwd())
import digital_human as dh
L = dh.DH_PIP_LAYOUT
print(f"  数字人引擎  : {dh.ECHOMIMIC_ENGINE}")
print(f"  画中画布局  : {L.get('avatar_width')}x{L.get('avatar_height')} "
      f"垂直对齐={L.get('vertical_align')} 裁留白={L.get('trim_transparent', True)}")
print(f"  留白裁剪函数: {'已加载' if hasattr(dh, 'detect_person_vertical_bounds') else '缺失(旧代码!)'}")
'@
    # 用临时文件而不是 stdin 管道传脚本：管道会经过 PowerShell 的默认编码转换，
    # 中文会被打成 ?????。写成 UTF-8 文件再让 Python 读，编码全程可控。
    Push-Location $ProjectRoot
    $env:PYTHONIOENCODING = 'utf-8'
    $probeFile = Join-Path $env:TEMP "p2v_probe_$PID.py"
    [System.IO.File]::WriteAllText($probeFile, $probe, [System.Text.UTF8Encoding]::new($false))
    & $Python $probeFile 2>&1 | ForEach-Object { Write-Host $_ -ForegroundColor DarkGray }
    Remove-Item $probeFile -ErrorAction SilentlyContinue
    Pop-Location
}

Write-Host ''
if ($ok) {
    Write-Host '全部就绪 ✓' -ForegroundColor Green
    Write-Host "实时日志: Get-Content logs\app5003.log -Wait -Tail 20" -ForegroundColor DarkGray
} else {
    Write-Host '存在异常，请检查上方红色提示与 logs\ 目录' -ForegroundColor Red
}
Write-Host ''
exit $(if ($ok) { 0 } else { 1 })
