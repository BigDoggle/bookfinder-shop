# 设备授权由用户在百度官方页面完成；此窗口不处理密码和验证码。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$projectRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$cipherPath = Join-Path $projectRoot '.local/baidu-netdisk-device.dpapi'
$secure = Get-Content -LiteralPath $cipherPath -Raw | ConvertTo-SecureString
$buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try { $device = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer) | ConvertFrom-Json }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer) }
$form = New-Object Windows.Forms.Form
$form.Text = '百度网盘 · 官方账号授权'
$form.Size = New-Object Drawing.Size(560,285)
$form.StartPosition = 'CenterScreen'
$hint = New-Object Windows.Forms.Label
$hint.Text = '请打开下方百度官方页面，输入设备授权码，再由你确认授权给自己创建的应用。授权码有效期约 5 分钟。'
$hint.Location = New-Object Drawing.Point(20,20)
$hint.Size = New-Object Drawing.Size(510,50)
$code = New-Object Windows.Forms.TextBox
$code.Location = New-Object Drawing.Point(20,85)
$code.Width = 330
$code.ReadOnly = $true
$code.Text = $device.user_code
$copy = New-Object Windows.Forms.Button
$copy.Text = '复制授权码'
$copy.Location = New-Object Drawing.Point(370,82)
$copy.Width = 150
$copy.Add_Click({ [Windows.Forms.Clipboard]::SetText($device.user_code) })
$link = New-Object Windows.Forms.LinkLabel
$link.Text = '打开百度官方授权页（openapi.baidu.com）'
$link.Location = New-Object Drawing.Point(20,145)
$link.Size = New-Object Drawing.Size(500,25)
$link.Add_LinkClicked({ Start-Process $device.verification_url })
$note = New-Object Windows.Forms.Label
$note.Text = '请核对应用名称为你创建的“找书工作台”；完成后回到对话告诉我即可。无需发送授权码或链接。'
$note.Location = New-Object Drawing.Point(20,190)
$note.Size = New-Object Drawing.Size(510,45)
$form.Controls.AddRange(@($hint,$code,$copy,$link,$note))
[void]$form.ShowDialog()
