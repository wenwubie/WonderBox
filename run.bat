@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [ERROR] Project virtual environment not found.
    echo Run install_dependencies.bat first, or restore the .venv folder.
    echo.
    pause
    exit /b 1
)

"%PY%" main.py %*
if errorlevel 1 (
    echo.
    echo [ERROR] Wonder Box exited with an error. See the message above.
    echo.
    pause
)

endlocal
