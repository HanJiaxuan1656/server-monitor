@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
title Server Monitor

rem Keep this bootstrap ASCII; Python owns all localized output.
set "APP_DIR=%~dp0server-monitor"
if not exist "%APP_DIR%\monitor_launcher.py" (
    echo [ERROR] Missing server-monitor\monitor_launcher.py
    pause
    exit /b 1
)
cd /d "%APP_DIR%"

set "PYTHON_EXE="
if defined SERVER_MONITOR_PYTHON if exist "%SERVER_MONITOR_PYTHON%" (
    set "PYTHON_EXE=%SERVER_MONITOR_PYTHON%"
)
if not defined PYTHON_EXE if exist "%APP_DIR%\.venv\Scripts\python.exe" (
    set "PYTHON_EXE=%APP_DIR%\.venv\Scripts\python.exe"
)
if not defined PYTHON_EXE if defined CONDA_PREFIX if exist "%CONDA_PREFIX%\python.exe" (
    set "PYTHON_EXE=%CONDA_PREFIX%\python.exe"
)
for %%P in (
    "%USERPROFILE%\anaconda3\python.exe"
    "%USERPROFILE%\miniconda3\python.exe"
    "C:\ProgramData\anaconda3\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "D:\xuan\Apps\Anaconda\python.exe"
) do (
    if not defined PYTHON_EXE if exist "%%~P" set "PYTHON_EXE=%%~P"
)
if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
    )
)
if not defined PYTHON_EXE (
    echo [ERROR] Python 3.10 or newer is required.
    pause
    exit /b 1
)
for %%I in ("%PYTHON_EXE%") do set "PY_DIR=%%~dpI"
set "PATH=%PY_DIR%;%PY_DIR%Scripts;%PY_DIR%Library\bin;%PATH%"

"%PYTHON_EXE%" -X utf8 "%APP_DIR%\monitor_launcher.py" %*
set "LAUNCH_EXIT=%errorlevel%"
if not "%LAUNCH_EXIT%"=="0" pause
exit /b %LAUNCH_EXIT%
