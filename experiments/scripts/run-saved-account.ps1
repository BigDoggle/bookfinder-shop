# 使用当前 Windows 用户的加密配置，不在参数或环境变量中传递账号密码。
$taskRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$pythonWindow = Join-Path $taskRoot '.venv/Scripts/pythonw.exe'
$entryScript = Join-Path $PSScriptRoot 'local_account_download.py'
$credentialFile = Join-Path $taskRoot '.local/zlibrary-login.dpapi'
if (-not (Test-Path -LiteralPath $credentialFile)) {
    throw '尚未配置本机加密凭据，请使用本地输入窗口。'
}
Start-Process -FilePath $pythonWindow -ArgumentList @('"' + $entryScript + '"', '--saved-login', '--transport', 'requests') -WorkingDirectory $taskRoot -WindowStyle Hidden
