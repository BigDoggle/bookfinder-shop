# 正式模型密钥只在本机遮挡输入，使用当前 Windows 用户的 DPAPI 加密保存。
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$projectRoot = Split-Path -Parent $PSScriptRoot
$target = Join-Path $projectRoot '.local/agent-production.dpapi'
$form = New-Object Windows.Forms.Form
$form.Text = 'Bookfinder 正式环境配置'
$form.Size = New-Object Drawing.Size(520,225)
$form.StartPosition = 'CenterScreen'
$label = New-Object Windows.Forms.Label
$label.Text = '请输入新建的正式环境 DeepSeek API Key（与本地开发 Key 分开）'
$label.Location = New-Object Drawing.Point(20,20)
$label.Size = New-Object Drawing.Size(470,40)
$inputBox = New-Object Windows.Forms.TextBox
$inputBox.Location = New-Object Drawing.Point(20,65)
$inputBox.Width = 465
$inputBox.UseSystemPasswordChar = $true
$resultLabel = New-Object Windows.Forms.Label
$resultLabel.Location = New-Object Drawing.Point(20,145)
$resultLabel.Size = New-Object Drawing.Size(465,35)
$button = New-Object Windows.Forms.Button
$button.Text = '加密保存'
$button.Location = New-Object Drawing.Point(375,105)
$button.Width = 110
$button.Add_Click({
    $keyValue = $inputBox.Text.Trim()
    if ($keyValue.Length -lt 16 -or $keyValue -match '\s') {
        $resultLabel.Text = '密钥格式不正确，请检查。'; return
    }
    if ($keyValue -ceq $env:API_KEY_DEEPSEEK) {
        $resultLabel.Text = '这是本地开发 Key，请另建正式环境 Key。'; return
    }
    $payload = @{ api_key = $keyValue } | ConvertTo-Json -Compress
    $encrypted = ConvertTo-SecureString $payload -AsPlainText -Force | ConvertFrom-SecureString
    [IO.Directory]::CreateDirectory((Split-Path -Parent $target)) | Out-Null
    [IO.File]::WriteAllText($target, $encrypted)
    $inputBox.Clear()
    $form.Close()
})
$form.Controls.AddRange(@($label,$inputBox,$button,$resultLabel))
[void]$form.ShowDialog()
