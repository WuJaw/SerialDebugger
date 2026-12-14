@echo off
setlocal
title Restore Windows Update Auto-Reboot
cd /d "%~dp0"
echo Requesting administrator privileges (UAC prompt may appear)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0disable_windows_update_reboot.ps1" -Restore
echo.
echo Done. Details: windows_update_policy.log
pause
