# 只在本机窗口中复制工作台口令；与模型 API Key 无关。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$projectRoot = Split-Path -Parent $PSScriptRoot
$path = Join-Path $projectRoot '.local/console-production.dpapi'
$secureValue = Get-Content -LiteralPath $path -Raw | ConvertTo-SecureString
$buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureValue)
try { $config = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer) | ConvertFrom-Json }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer) }
$form = New-Object Windows.Forms.Form
$form.Text = '正式找书工作台 · 访问口令'
$form.Size = New-Object Drawing.Size(520,230)
$form.StartPosition = 'CenterScreen'
$label = New-Object Windows.Forms.Label
$label.Text = ('正式入口：{0}' -f $config.url) + "`n点击复制，再到页面的访问设置粘贴口令并保存。"
$label.Location = New-Object Drawing.Point(20,20)
$label.Size = New-Object Drawing.Size(470,55)
$field = New-Object Windows.Forms.TextBox
$field.Location = New-Object Drawing.Point(20,80)
$field.Width = 465
$field.UseSystemPasswordChar = $true
$field.ReadOnly = $true
$field.Text = $config.console_token
$button = New-Object Windows.Forms.Button
$button.Text = '复制访问口令'
$button.Location = New-Object Drawing.Point(335,120)
$button.Width = 150
$status = New-Object Windows.Forms.Label
$status.Location = New-Object Drawing.Point(20,160)
$status.Size = New-Object Drawing.Size(470,25)
$button.Add_Click({
    [Windows.Forms.Clipboard]::SetText($config.console_token)
    $status.Text = '已复制。请在正式工作台的“访问设置”中粘贴。'
})
$form.Controls.AddRange(@($label,$field,$button,$status))
[void]$form.ShowDialog()
