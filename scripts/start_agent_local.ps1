# 与生产一致，默认把会话和检查点保存在本地 SQLite。
param([int]$Port = 8765)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $env:API_KEY_DEEPSEEK) { throw '当前进程缺少 API_KEY_DEEPSEEK' }
Push-Location $root
try {
    if (-not $env:BOOKFINDER_SQLITE_PATH) { $env:BOOKFINDER_SQLITE_PATH = Join-Path $root 'var/bookfinder/web.sqlite3' }
    if (-not $env:ZLIBRARY_LOGIN_FILE -and (Test-Path '.local/zlibrary-login.dpapi')) {
        $env:ZLIBRARY_LOGIN_FILE = Join-Path $root '.local/zlibrary-login.dpapi'
    }
    if (-not $env:LIBGEN_MCP_EXECUTABLE -and (Test-Path 'var/tools/libgen-mcp/libgen-mcp.exe')) {
        $env:LIBGEN_MCP_EXECUTABLE = Join-Path $root 'var/tools/libgen-mcp/libgen-mcp.exe'
    }
    & '.venv/Scripts/python.exe' -m bookfinder_shop.agent.web --port $Port
    exit $LASTEXITCODE
} finally { Pop-Location }
