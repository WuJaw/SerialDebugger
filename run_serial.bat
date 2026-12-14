@echo off
title SerialDebugger
cd /d "%~dp0"

rem --- Locate Python: local paths first, then py launcher, then PATH ---
set "PY="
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

if not exist "serial_debugger.py" (
    echo [ERROR] serial_debugger.py not found
    pause
    exit /b 1
)

echo Python : %PY%
echo Starting serial_debugger.py ...
"%PY%" serial_debugger.py
if errorlevel 1 (
    echo.
    echo [ERROR] Script exited with an error.
    pause
)
