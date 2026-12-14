@echo off
title SerialDebugger
cd /d "%~dp0"

set "PY=C:\Users\wuergou\AppData\Local\Programs\Python\Python38\python.exe"
if not exist "%PY%" set "PY=python"

if not exist "serial_debugger.py" (
    echo [ERROR] serial_debugger.py not found
    pause
    exit /b 1
)

echo Starting serial_debugger.py ...
"%PY%" serial_debugger.py
if errorlevel 1 (
    echo.
    echo [ERROR] Script exited with an error.
    pause
)
