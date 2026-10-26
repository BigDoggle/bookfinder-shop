# 仅供接口探索：密钥在遮挡窗口输入，按当前 Windows 用户以 DPAPI 保存。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$projectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$target = Join-Path $projectRoot '.local/baidu-netdisk-app.dpapi'
$form = New-Object Windows.Forms.Form
$form.Text = '百度网盘 · 本地接口验证配置'
$form.Size = New-Object Drawing.Size(540,315)
$form.StartPosition = 'CenterScreen'
$hint = New-Object Windows.Forms.Label
$hint.Text = '请复制你自己应用的 AppKey 和 SecretKey。这里只加密保存，不自动授权或上传文件。'
$hint.Location = New-Object Drawing.Point(20,20)
$hint.Size = New-Object Drawing.Size(490,45)
$keyLabel = New-Object Windows.Forms.Label
$keyLabel.Text = 'AppKey'
$keyLabel.Location = New-Object Drawing.Point(20,80)
$keyBox = New-Object Windows.Forms.TextBox
$keyBox.Location = New-Object Drawing.Point(130,75)
$keyBox.Width = 375
$keyBox.UseSystemPasswordChar = $true
$secretLabel = New-Object Windows.Forms.Label
$secretLabel.Text = 'SecretKey'
$secretLabel.Location = New-Object Drawing.Point(20,130)
$secretBox = New-Object Windows.Forms.TextBox
$secretBox.Location = New-Object Drawing.Point(130,125)
$secretBox.Width = 375
$secretBox.UseSystemPasswordChar = $true
$status = New-Object Windows.Forms.Label
$status.Location = New-Object Drawing.Point(20,225)
$status.Size = New-Object Drawing.Size(490,40)
$save = New-Object Windows.Forms.Button
$save.Text = '加密保存'
$save.Location = New-Object Drawing.Point(385,180)
$save.Width = 120
$save.Add_Click({
    $appKey = $keyBox.Text.Trim()
    $secretKey = $secretBox.Text.Trim()
    if ($appKey.Length -lt 8 -or $secretKey.Length -lt 8 -or $appKey -match '\s' -or $secretKey -match '\s') {
        $status.Text = '请检查两项内容是否完整，不能包含空白字符。'; return
    }
    $payload = @{ app_key = $appKey; secret_key = $secretKey } | ConvertTo-Json -Compress
    $encrypted = ConvertTo-SecureString $payload -AsPlainText -Force | ConvertFrom-SecureString
    [IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null
    [IO.File]::WriteAllText($target, $encrypted)
    $keyBox.Clear()
    $secretBox.Clear()
    $form.Close()
})
$form.Controls.AddRange(@($hint,$keyLabel,$keyBox,$secretLabel,$secretBox,$save,$status))
[void]$form.ShowDialog()
