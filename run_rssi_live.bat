@echo off
setlocal
title RSSI Live Monitor
cd /d "%~dp0"

set "SCRIPT=rssi_live_monitor.py"
set "PY="
rem --- Locate Python: local paths first, then py launcher, then PATH ---
for %%P in ("C:\Users\wuergou\AppData\Local\Programs\Python\Python38\python.exe" "C:\Users\mi\AppData\Local\Programs\Python\Python39\python.exe" "C:\Python314\python.exe") do if not defined PY if exist "%%~P" set "PY=%%~P"
if not defined PY (
  for /f "usebackq delims=" %%P in (`py -3 -c "import sys;print(sys.executable)" 2^>nul`) do set "PY=%%P"
)
if not defined PY (
  for /f "usebackq delims=" %%P in (`python -c "import sys;print(sys.executable)" 2^>nul`) do set "PY=%%P"
)
if not defined PY (
  echo [ERROR] Python not found.
  pause
  exit /b 1
)
if not exist "%SCRIPT%" (
  echo [ERROR] Script not found: %SCRIPT%
  pause
  exit /b 1
)
echo Python : %PY%
echo Starting RSSI Live Monitor...
echo.
"%PY%" "%SCRIPT%"
if errorlevel 1 (
  echo.
  echo [ERROR] Script exited with an error.
  pause
)
