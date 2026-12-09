<#
.SYNOPSIS
    一键注册交大个人情报雷达的 Windows 午班(12:30) / 晚班(20:30)定时任务。
.DESCRIPTION
    已开启“错过计划时间尽快补跑”（StartWhenAvailable），支持笔记本合盖休眠后唤醒补跑。
#>

function Format-WinArg {
    param([string]$Value)
    if ($null -eq $Value) { return '""' }
    $escaped = [regex]::Replace($Value, '(\\*)"', '$1$1\"')
    $escaped = [regex]::Replace($escaped, '(\\+)$', '$1$1')
    return '"' + $escaped + '"'
}

$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $PSScriptRoot
$PythonExe  = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$DigestPy   = Join-Path $ProjectDir "digest.py"

if (-not (Test-Path $PythonExe)) {
    Write-Error "未找到虚拟环境 Python：$PythonExe"
    exit 1
}

$Settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 3) `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20)

$Tasks = @(
    @{ Name = "SJTU-Daily-Radar-Noon";    Time = "12:30"; Slot = "noon";    Desc = "交大个人情报雷达 - 午班轻量抢票场 (12:30)" },
    @{ Name = "SJTU-Daily-Radar-Evening"; Time = "20:30"; Slot = "evening"; Desc = "交大个人情报雷达 - 晚班全量总结场 (20:30)" }
)

foreach ($t in $Tasks) {
    $DigestArgs = @(
        (Format-WinArg $DigestPy),
        "--once",
        "--slot",
        $t.Slot
    )
    if ($env:WERSS_APP_DIR)  { $DigestArgs += @("--werss-app-dir",  (Format-WinArg $env:WERSS_APP_DIR)) }
    if ($env:WERSS_BASE_URL) { $DigestArgs += @("--werss-base-url", (Format-WinArg $env:WERSS_BASE_URL)) }
    $Action  = New-ScheduledTaskAction -Execute $PythonExe -Argument ($DigestArgs -join " ") -WorkingDirectory $ProjectDir
    $Trigger = New-ScheduledTaskTrigger -Daily -At $t.Time
    Register-ScheduledTask `
        -TaskName $t.Name `
        -Action $Action `
        -Trigger $Trigger `
        -Settings $Settings `
        -Description $t.Desc `
        -Force | Out-Null
    Write-Host "✅ 已注册任务：$($t.Name) （每天 $($t.Time)，支持合盖补跑）" -ForegroundColor Green
}

# 注册开机登录自动拉起 we-mp-rss 服务（兼容 we-mp-rss\app\web.py 与 we-mp-rss\web.py）
$StartWeRss = Join-Path $PSScriptRoot "start_we_mp_rss.ps1"
$WeRssAppDir = ""
if ($env:WERSS_APP_DIR) {
    $WeRssAppDir = $env:WERSS_APP_DIR
} elseif (Test-Path (Join-Path $ProjectDir "we-mp-rss\app\web.py")) {
    $WeRssAppDir = Join-Path $ProjectDir "we-mp-rss\app"
} elseif (Test-Path (Join-Path $ProjectDir "we-mp-rss\web.py")) {
    $WeRssAppDir = Join-Path $ProjectDir "we-mp-rss"
}

if ((Test-Path $StartWeRss) -and $WeRssAppDir -and (Test-Path (Join-Path $WeRssAppDir "web.py"))) {
    $WeRssArgs = @("-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", (Format-WinArg $StartWeRss))
    if ($env:WERSS_APP_DIR)       { $WeRssArgs += @("-AppDir",       (Format-WinArg $env:WERSS_APP_DIR)) }
    if ($env:WERSS_PYTHON)        { $WeRssArgs += @("-PythonExe",    (Format-WinArg $env:WERSS_PYTHON)) }
    if ($env:WERSS_HOST)          { $WeRssArgs += @("-BindHost",     (Format-WinArg $env:WERSS_HOST)) }
    if ($env:WERSS_PORT)          { $WeRssArgs += @("-Port",         (Format-WinArg $env:WERSS_PORT)) }
    if ($env:WERSS_BASE_URL)      { $WeRssArgs += @("-BaseUrl",      (Format-WinArg $env:WERSS_BASE_URL)) }
    if ($env:WERSS_REDIS_ENABLED) { $WeRssArgs += @("-RedisEnabled", (Format-WinArg $env:WERSS_REDIS_ENABLED)) }

    $WeRssAction  = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($WeRssArgs -join " ") -WorkingDirectory $ProjectDir
    $WeRssTrigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $WeRssSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask `
        -TaskName "SJTU-Daily-Radar-WeRSS" `
        -Action $WeRssAction `
        -Trigger $WeRssTrigger `
        -Settings $WeRssSettings `
        -Description "交大个人情报雷达 - 开机自动启动本地 we-mp-rss（回环监听）" `
        -Force | Out-Null
    Write-Host "✅ 已注册任务：SJTU-Daily-Radar-WeRSS（目录：$WeRssAppDir）" -ForegroundColor Green
} else {
    Write-Host "ℹ️ 未检测到本地 we-mp-rss（we-mp-rss\web.py 或 we-mp-rss\app\web.py），已跳过 SJTU-Daily-Radar-WeRSS 自启任务注册。" -ForegroundColor Yellow
}

Write-Host "`n提示：请在 .env 中填入密钥并设置 PUBLISH_ENABLED=true 后，定时任务才会执行真实推送。" -ForegroundColor Cyan
