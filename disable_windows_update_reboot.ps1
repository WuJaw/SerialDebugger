#Requires -Version 5.1
<#
.SYNOPSIS
Disable (or restore) Windows Update automatic updates / auto-reboot.

.DESCRIPTION
Equivalent to gpedit -> Computer Configuration -> Administrative Templates ->
Windows Components -> Windows Update -> Configure Automatic Updates = Disabled.
Works on Windows Home where gpedit.msc is not available.

Usage:
  powershell -ExecutionPolicy Bypass -File disable_windows_update_reboot.ps1
  powershell -ExecutionPolicy Bypass -File disable_windows_update_reboot.ps1 -Restore

The script self-elevates via UAC. All changes are logged to
windows_update_policy.log next to this script, and the original registry key
is exported to a .reg backup before modification.
#>
param([switch]$Restore)

$ErrorActionPreference = 'Stop'
$auPath  = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
$auKey   = 'HKLM\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate\AU'
$logFile = Join-Path $PSScriptRoot 'windows_update_policy.log'

function Write-Log($msg) {
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $msg
    Write-Host $line
    Add-Content -Path $logFile -Value $line -Encoding UTF8
}

# ---- self-elevate ----
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Requesting administrator privileges (UAC)...'
    $args = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"{0}"' -f $PSCommandPath))
    if ($Restore) { $args += '-Restore' }
    Start-Process -FilePath 'powershell.exe' -ArgumentList $args -Verb RunAs
    exit 0
}

if ($Restore) {
    Write-Log '=== RESTORE: re-enable Windows Update automatic updates ==='
    if (Test-Path $auPath) {
        Remove-ItemProperty -Path $auPath -Name 'NoAutoUpdate' -ErrorAction SilentlyContinue
        Remove-ItemProperty -Path $auPath -Name 'NoAutoRebootWithLoggedOnUsers' -ErrorAction SilentlyContinue
        Write-Log 'Removed NoAutoUpdate / NoAutoRebootWithLoggedOnUsers policy values.'
    } else {
        Write-Log 'No AU policy key found; nothing to remove.'
    }
    Write-Log '=== RESTORE DONE. Reboot not required for the policy change. ==='
} else {
    Write-Log '=== DISABLE: stop Windows Update auto download / auto reboot ==='

    if (Test-Path $auPath) {
        $backup = Join-Path $PSScriptRoot ('windows_update_backup_{0}.reg' -f (Get-Date -Format 'yyyyMMdd_HHmmss'))
        & reg.exe export $auKey $backup /y | Out-Null
        Write-Log "Registry backup exported: $backup"
    } else {
        Write-Log 'No existing AU policy key; a new one will be created.'
    }

    New-Item -Path $auPath -Force | Out-Null

    New-ItemProperty -Path $auPath -Name 'NoAutoUpdate' -Value 1 -PropertyType DWord -Force | Out-Null
    Write-Log 'Set NoAutoUpdate = 1  (Configure Automatic Updates = Disabled)'

    New-ItemProperty -Path $auPath -Name 'NoAutoRebootWithLoggedOnUsers' -Value 1 -PropertyType DWord -Force | Out-Null
    Write-Log 'Set NoAutoRebootWithLoggedOnUsers = 1  (no auto-reboot with user logged on)'

    $verify = Get-ItemProperty -Path $auPath | Select-Object NoAutoUpdate, NoAutoRebootWithLoggedOnUsers
    Write-Log ("Verify -> NoAutoUpdate={0}, NoAutoRebootWithLoggedOnUsers={1}" -f $verify.NoAutoUpdate, $verify.NoAutoRebootWithLoggedOnUsers)
    Write-Log '=== DISABLE DONE. Windows Update will no longer auto-download or auto-reboot. ==='
    Write-Log 'NOTE: security updates will no longer be installed automatically. Use -Restore to revert.'
}

Write-Host ''
Write-Host 'Press Enter to close...'
Read-Host | Out-Null
