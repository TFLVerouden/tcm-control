@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Could not find the repository virtual environment at .venv\Scripts\python.exe
    echo Create the virtual environment and install the project dependencies first.
    pause
    exit /b 1
)

".venv\Scripts\python.exe" "scripts\manual_serial_control.py"
set "exit_code=%errorlevel%"
if not "%exit_code%"=="0" (
    echo.
    echo Manual serial control exited with code %exit_code%.
    pause
)
exit /b %exit_code%
