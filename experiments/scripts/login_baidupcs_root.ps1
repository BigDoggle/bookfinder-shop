# 独立验证根目录方案；仅启动扫码 CLI，不启动第三方 HTTP 服务，不读取或回显凭据。
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$executable = Join-Path $projectRoot 'var/tools/baidupcs-root/BaiduPCS-Go.exe'
$configDirectory = Join-Path $projectRoot '.local/baidupcs-root'
if (-not (Test-Path -LiteralPath $executable)) { throw '需要先编译经过审查的候选 CLI' }
if (-not (Test-Path -LiteralPath $configDirectory)) { throw '需要先准备仅当前用户可访问的配置目录' }
$env:BAIDUPCS_GO_CONFIG_DIR = $configDirectory
$env:BAIDUPCS_GO_VERBOSE = '0'
Write-Host '根目录分享验证：第三方开源 BaiduPCS-Go-HTTP 的扫码 CLI'
Write-Host '请用百度网盘 App 扫描下方二维码，并在手机核对后确认登录。'
Write-Host '这是独立网页登录会话，不是先前的官方 Skill 授权；凭据只保存在本机私有目录。'
Write-Host '本次只验证 /王大猪/找书商铺/ 中的自制测试文件，不部署到服务器。'
& $executable qrlogin --timeout 300
$code = $LASTEXITCODE
@{exit_code=$code} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $projectRoot 'var/runs/baidu-netdisk/baidupcs-root-login.json') -Encoding utf8
if ($code -eq 0) { Write-Host '流程已结束，请回到对话告知完成；稍后还会核验实际登录状态。' }
else { Write-Host '流程未完成，请保留提示，回到对话告知错误即可。' }
[void](Read-Host '按回车关闭窗口')
