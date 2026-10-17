# 只传入脚本路径；账号密码由本地窗口接收，不经命令行或环境变量传递。
$taskRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$pythonWindow = Join-Path $taskRoot '.venv/Scripts/pythonw.exe'
$entryScript = Join-Path $PSScriptRoot 'local_account_download.py'
if (-not (Test-Path -LiteralPath $pythonWindow)) {
    throw '找不到已准备的 Python 运行环境，请先检查项目目录。'
}
Start-Process -FilePath $pythonWindow -ArgumentList @('"' + $entryScript + '"') -WorkingDirectory $taskRoot -WindowStyle Hidden
