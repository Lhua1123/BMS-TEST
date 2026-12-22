@echo off
setlocal
cd /d "%~dp0"
rem ============================================================
rem  Silent launch (no terminal window). This is a PyQt GUI app:
rem  startup progress is written to logs\bms_test.log and shown
rem  on the splash screen, so no console is needed.
rem  - Double-click run.bat: starts via pythonw.exe, this window
rem    disappears immediately (brief flash of cmd itself).
rem  - Double-click run_silent.vbs: completely windowless (daily use).
rem  - Startup failure? Use run_debug.bat to see console errors.
rem ============================================================

set "PYTHON="
if exist "D:\programfiles\python312\python.exe" (
    set "PYTHON=D:\programfiles\python312\python.exe"
)
if not defined PYTHON (
    for /f "delims=" %%i in ('where python 2^>nul') do (
        if not defined PYTHON set "PYTHON=%%i"
    )
)
if not defined PYTHON (
    if defined BMS_HIDDEN (
        if not exist "%~dp0logs" mkdir "%~dp0logs"
        >>"%~dp0logs\run_error.log" echo [%date% %time%] [ERROR] Python not found. Please install Python 3.10+ and add it to PATH.
        exit /b 1
    )
    echo [ERROR] Python not found. Please install Python 3.10+ and add it to PATH.
    pause
    exit /b 1
)

rem pythonw.exe lives next to python.exe; fall back to python.exe
rem only if pythonw.exe is somehow missing.
set "PYTHONW=%PYTHON:python.exe=pythonw.exe%"
if not exist "%PYTHONW%" (
    "%PYTHON%" "%~dp0main.py" %*
    if defined BMS_HIDDEN exit /b 0
    echo.
    echo [EXITED] exit code: %errorlevel%
    pause
    exit /b 0
)

start "" /D "%~dp0" "%PYTHONW%" "%~dp0main.py" %*
exit /b 0
