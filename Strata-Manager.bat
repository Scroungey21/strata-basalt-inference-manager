@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title Local Inference Manager v0.0.11

rem Prefer the Python Launcher so the GUI uses a predictable Python 3 runtime.
where py.exe >nul 2>&1
if not errorlevel 1 (
    py.exe -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
    if errorlevel 1 goto PYTHON_TOO_OLD
    where pyw.exe >nul 2>&1
    if not errorlevel 1 (
        start "" pyw.exe -3 "%~dp0app\StrataManager.py"
        exit /b 0
    )
    start "Local Inference Manager" /min py.exe -3 "%~dp0app\StrataManager.py"
    exit /b 0
)

rem Fall back to a standard Python installation without the launcher.
where python.exe >nul 2>&1
if not errorlevel 1 (
    python.exe -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" >nul 2>&1
    if errorlevel 1 goto PYTHON_TOO_OLD
    where pythonw.exe >nul 2>&1
    if not errorlevel 1 (
        start "" pythonw.exe "%~dp0app\StrataManager.py"
        exit /b 0
    )
    start "Local Inference Manager" /min python.exe "%~dp0app\StrataManager.py"
    exit /b 0
)

echo Python 3.10 or newer was not found.
echo Install Python 3.10+ for Windows with the standard Tcl/Tk component enabled, then run this file again.
pause
exit /b 1

:PYTHON_TOO_OLD
echo A Python installation was found, but it is older than Python 3.10.
echo Install Python 3.10 or newer, then run this file again.
pause
exit /b 1
