# 保持官方 login.sh 的确认和隐藏输入流程，不读取 CLI 的 Token 配置。
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$gitRoot = Split-Path -Parent (Split-Path -Parent (Get-Command git).Source)
$bash = Join-Path $gitRoot 'bin/bash.exe'
$helper = Join-Path $env:USERPROFILE '.codex/skills/baidu-drive/scripts/login.sh'
$cliDirectory = Join-Path $env:LOCALAPPDATA 'bdpan'
if (-not (Test-Path -LiteralPath $bash)) { throw '需要 Git Bash' }
if (-not (Test-Path -LiteralPath $helper)) { throw '需要先安装官方 baidu-drive Skill' }
& $bash --noprofile --norc -c 'export PATH="$(cygpath -u "$1"):$PATH"; bash "$(cygpath -u "$2")" --continue-task' '_' $cliDirectory $helper
$loginCode = $LASTEXITCODE
$marker = Join-Path $projectRoot 'var/runs/baidu-netdisk/bdpan-login-result.json'
@{ exit_code = $loginCode } | ConvertTo-Json | Set-Content -LiteralPath $marker -Encoding utf8
if ($loginCode -eq 0) { Write-Host '授权流程已结束，请回到对话告知完成。' }
else { Write-Host '登录没有完成，请保留窗口并告诉我提示。' }
[void](Read-Host '按回车关闭此窗口')
