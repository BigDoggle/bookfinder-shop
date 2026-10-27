# 只解密当前 Windows 用户的本地开发数据库，不读取正式数据库凭据。
param([int]$Port = 8765)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$configPath = Join-Path $projectRoot '.local/agent-database.dpapi'
if (-not (Test-Path -LiteralPath $configPath)) { throw '请先按开发说明配置本地数据库' }
$secureConfig = Get-Content -LiteralPath $configPath -Raw | ConvertTo-SecureString
$buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureConfig)
try {
    $localConfig = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer) | ConvertFrom-Json
    $env:BOOKFINDER_DATABASE_URL = $localConfig.dsn
} finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer) }
if (-not $env:API_KEY_DEEPSEEK) { throw '当前进程缺少 API_KEY_DEEPSEEK，请设置后重新启动' }
$env:ZLIBRARY_LOGIN_FILE = Join-Path $projectRoot '.local/zlibrary-login.dpapi'
$env:LIBGEN_MCP_EXECUTABLE = Join-Path $projectRoot 'var/tools/libgen-mcp/libgen-mcp.exe'
$env:BOOKFINDER_RUN_WORKER = '1'
# 仅本地调试启动器默认开启；正式进程仍须显式配置，不当作平台真实收款。
if (-not $env:BOOKFINDER_SIMULATED_PAYMENT) { $env:BOOKFINDER_SIMULATED_PAYMENT = '1' }
# 默认使用官方工具，授权仍由运行服务的系统用户通过官方登录脚本完成。
$officialCli = Join-Path $env:LOCALAPPDATA 'bdpan/bdpan.exe'
if (-not $env:BOOKFINDER_BDPAN_ENABLED -and (Test-Path -LiteralPath $officialCli)) {
    $env:BOOKFINDER_BDPAN_ENABLED = '1'
    if (-not $env:BOOKFINDER_BDPAN_BACKEND) { $env:BOOKFINDER_BDPAN_BACKEND = 'bdpan' }
    if (-not $env:BOOKFINDER_BDPAN_EXECUTABLE) { $env:BOOKFINDER_BDPAN_EXECUTABLE = $officialCli }
    if (-not $env:BOOKFINDER_BDPAN_DIRECTORY) { $env:BOOKFINDER_BDPAN_DIRECTORY = '找书商铺' }
}
# WSL 的后台数据库服务本身不保证发行版持续驻留；保持一个前台进程到控制台退出。
$wslKeeper = Start-Process -FilePath 'wsl.exe' -ArgumentList @('-d','Ubuntu-20.04','-u','root','--','tail','-f','/dev/null') -WindowStyle Hidden -PassThru
& wsl.exe -d Ubuntu-20.04 -u root -- pg_ctlcluster 12 bookfinder start 2>$null
Push-Location $projectRoot
try { & '.\.venv\Scripts\python.exe' -m bookfinder_shop.agent.web --port $Port }
finally {
    Pop-Location
    if (-not $wslKeeper.HasExited) { Stop-Process -Id $wslKeeper.Id }
}
