<#
.SYNOPSIS
    安全启动本地 we-mp-rss 服务（默认仅监听回环，不打印环境变量；内置 Redis 启用时强制回环）。
.DESCRIPTION
    同时兼容标准上游克隆布局（we-mp-rss\web.py）与子目录布局（we-mp-rss\app\web.py）。
    支持通过参数或环境变量覆盖默认路径与地址：
    - WERSS_APP_DIR       : we-mp-rss 应用目录（含 web.py）
    - WERSS_PYTHON        : 运行 we-mp-rss 的 Python 路径
    - WERSS_HOST          : 监听地址（默认 127.0.0.1）
    - WERSS_PORT          : 监听端口（默认 8001）
    - WERSS_BASE_URL      : 对外 RSS 基础地址（默认 http://<WERSS_HOST>:<WERSS_PORT>）
    - WERSS_REDIS_ENABLED : 是否启用内置 Redis（默认 False；启用时强制仅监听 127.0.0.1）
#>
param(
    [string]$AppDir = "",
    [string]$PythonExe = "",
    [string]$BindHost = "",
    [string]$Port = "",
    [string]$BaseUrl = "",
    [string]$RedisEnabled = ""
)

$ProjectDir = Split-Path -Parent $PSScriptRoot
$SafeRunner = Join-Path $PSScriptRoot "run_we_mp_rss_safe.py"

if (-not $AppDir) {
    if ($env:WERSS_APP_DIR) {
        $AppDir = $env:WERSS_APP_DIR
    } elseif (Test-Path (Join-Path $ProjectDir "we-mp-rss\app\web.py")) {
        $AppDir = Join-Path $ProjectDir "we-mp-rss\app"
    } else {
        $AppDir = Join-Path $ProjectDir "we-mp-rss"
    }
}
if (-not $PythonExe)    { $PythonExe    = if ($env:WERSS_PYTHON)        { $env:WERSS_PYTHON }        else { "$env:USERPROFILE\miniconda3\envs\we-mp-rss\python.exe" } }
if (-not $BindHost)     { $BindHost     = if ($env:WERSS_HOST)          { $env:WERSS_HOST }          else { "127.0.0.1" } }
if (-not $Port)         { $Port         = if ($env:WERSS_PORT)          { $env:WERSS_PORT }          else { "8001" } }
if (-not $BaseUrl)      { $BaseUrl      = if ($env:WERSS_BASE_URL)      { $env:WERSS_BASE_URL }      else { "http://${BindHost}:${Port}" } }
if (-not $RedisEnabled) { $RedisEnabled = if ($env:WERSS_REDIS_ENABLED) { $env:WERSS_REDIS_ENABLED } else { "False" } }
$BaseUrl = $BaseUrl.TrimEnd("/")

if (-not (Test-Path (Join-Path $AppDir "web.py"))) {
    Write-Error "未找到 we-mp-rss 入口文件：$AppDir\web.py（请先按 README 克隆上游 we-mp-rss 或设置 WERSS_APP_DIR）"
    exit 1
}

if (-not (Test-Path $PythonExe)) {
    Write-Error "未找到 we-mp-rss Python 环境：$PythonExe（可通过 WERSS_PYTHON 指定）"
    exit 1
}

Set-Location $AppDir
$env:HOST = $BindHost
$env:PORT = $Port
$env:BROWSER_TYPE = "chromium"
$env:SPAN_INTERVAL = "10"
$env:MAX_PAGE = "1"
$env:GATHER_MODEL = "weread_mp"
[System.Environment]::SetEnvironmentVariable("GATHER.MODEL", "weread_mp", "Process")
$env:RSS_BASE_URL = $BaseUrl
$env:RSS_FULL_CONTEXT = "True"
$env:RSS_LOCAL = "False"
$env:RSS_CDATA = "False"
$env:WERSS_REDIS_ENABLED = $RedisEnabled
$env:REDIS_SERVER_ENABLED = $RedisEnabled
$env:REDIS_SERVER_HOST = "127.0.0.1"

Write-Host "正在通过安全包装器启动 we-mp-rss -> $BaseUrl (HTTP=$BindHost, Redis=$RedisEnabled 强制回环) ..." -ForegroundColor Cyan
& $PythonExe $SafeRunner -job True -init True
exit $LASTEXITCODE
