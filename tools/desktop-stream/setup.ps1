# Run once in an elevated PowerShell on the target computer (Windows).
# Expects mediamtx.exe and this folder's mediamtx.yml in -Folder, and ffmpeg
# 6.0+ on PATH. Opens only the WebRTC ports to private networks and starts
# MediaMTX at your logon (desktop capture needs the interactive session).
param([string]$Folder = "$env:LOCALAPPDATA\desktop-stream")
$ErrorActionPreference = 'Stop'
$exe = Join-Path $Folder 'mediamtx.exe'
$yml = Join-Path $Folder 'mediamtx.yml'
foreach ($f in @($exe, $yml)) { if (-not (Test-Path $f)) { throw "Missing $f" } }
if (Select-String -Path $yml -Pattern 'CHANGE_ME' -Quiet) { throw 'Set the viewer password in mediamtx.yml first.' }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) { throw 'ffmpeg is not on PATH.' }
if (Get-NetConnectionProfile | Where-Object NetworkCategory -eq 'Public') {
  Write-Warning 'A network is set to Public. These firewall rules apply only to Private networks.'
}

foreach ($rule in @(
    @{Name='Desktop stream WebRTC signaling'; Protocol='TCP'; Port=8889},
    @{Name='Desktop stream WebRTC media'; Protocol='UDP'; Port=8189})) {
  Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
  New-NetFirewallRule -DisplayName $rule.Name -Direction Inbound -Action Allow -Profile Private `
    -Protocol $rule.Protocol -LocalPort $rule.Port -Program $exe | Out-Null
}

$action = New-ScheduledTaskAction -Execute $exe -Argument "`"$yml`"" -WorkingDirectory $Folder
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName 'Desktop stream' -Action $action -Trigger $trigger `
  -Settings $settings -RunLevel Limited -Force | Out-Null
Start-ScheduledTask -TaskName 'Desktop stream'
Write-Host 'Desktop stream started. WHEP URL: http://<this computer>:8889/screen/whep'
