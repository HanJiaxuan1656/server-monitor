@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
title 服务器监控中心 - 一键启动

set "APP_DIR=%~dp0server-monitor"
if not exist "%APP_DIR%\app.py" (
    echo [错误] 未找到 %APP_DIR%\app.py
    pause
    exit /b 1
)
cd /d "%APP_DIR%"

if not exist "config.json" (
    echo [提示] 未找到 config.json，正在从 config.example.json 创建默认配置...
    if exist "config.example.json" copy "config.example.json" "config.json" >nul
    echo [提示] 请先编辑 server-monitor\config.json 中的服务器 IP 与 SSH 凭据，然后重新运行此脚本。
    pause
    exit /b 0
)

:: 查找可用的 Python 解释器（优先级：显式指定 > 项目 venv > Conda > 系统 Python）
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
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "D:\xuan\Apps\Anaconda\python.exe"
) do (
    if not defined PYTHON_EXE if exist "%%~P" (
        set "PYTHON_EXE=%%~P"
    )
)

if not defined PYTHON_EXE (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo "%%P" | findstr /i "WindowsApps" >nul
        if errorlevel 1 if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
    )
)

if not defined PYTHON_EXE (
    echo [错误] 未找到可用的 Python 环境，请检查 Anaconda 或 Python 安装。
    pause
    exit /b 1
)

:: 可选：设置 SERVER_MONITOR_USE_VENV=1 时在项目内创建隔离环境
if /i "%SERVER_MONITOR_USE_VENV%"=="1" if not exist "%APP_DIR%\.venv\Scripts\python.exe" (
    echo [信息] 正在创建虚拟环境 %APP_DIR%\.venv ...
    "%PYTHON_EXE%" -m venv "%APP_DIR%\.venv"
    if errorlevel 1 (
        echo [警告] 虚拟环境创建失败，继续使用当前解释器。
    ) else (
        set "PYTHON_EXE=%APP_DIR%\.venv\Scripts\python.exe"
        echo [信息] 已切换到项目虚拟环境。
    )
)

for %%I in ("%PYTHON_EXE%") do set "PY_DIR=%%~dpI"
set "PATH=%PY_DIR%;%PY_DIR%Scripts;%PY_DIR%Library\bin;%PATH%"

:: 读取 config.json 中的监听端口（严格校验 1..65535，非法则回退 5000）
set "LISTEN_PORT=5000"
for /f "delims=" %%L in ('python -c "import json,os; p='config.json'; v=json.load(open(p,encoding='utf-8')).get('listen_port',5000) if os.path.exists(p) else 5000; n=int(v) if isinstance(v,(int,str)) and str(v).isdigit() else 5000; print(n if 1<=n<=65535 else 5000)" 2^>nul') do (
    set "LISTEN_PORT=%%L"
)
echo !LISTEN_PORT!| findstr /R "^[0-9][0-9]*$" >nul || set "LISTEN_PORT=5000"

echo ==================================================
echo   服务器监控中心 ^(端口: %LISTEN_PORT%^)
echo ==================================================
echo [信息] 使用 Python: %PYTHON_EXE%

:: 精确检查目标端口是否已在监听（带尾部空格避免误匹配 50001 等端口）
netstat -ano | findstr /R /C:":%LISTEN_PORT% .*LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [提示] 监控服务已经在运行中 ^(http://localhost:%LISTEN_PORT%^)
    if /i not "%~1"=="--no-browser" start http://localhost:%LISTEN_PORT%
    echo.
    set /p "ACT=输入 R 重启服务，直接回车退出: "
    if /i "!ACT!"=="R" (
        echo [信息] 正在停止旧进程...
        for /f "tokens=5" %%p in ('netstat -ano ^| findstr /R /C:":%LISTEN_PORT% .*LISTENING"') do (
            taskkill /PID %%p /F >nul 2>&1
        )
        ping -n 2 127.0.0.1 >nul
    ) else (
        exit /b 0
    )
)

:: 检查必要依赖（含可选 WSGI 服务器）
"%PYTHON_EXE%" -c "import flask, paramiko, waitress" >nul 2>&1
if errorlevel 1 (
    echo [信息] 正在安装依赖 ^(flask, paramiko, waitress^)...
    "%PYTHON_EXE%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败，请检查网络连接。
        pause
        exit /b 1
    )
)

echo [信息] 正在启动监控服务，3 秒后将自动打开浏览器...
echo [信息] 访问地址: http://localhost:%LISTEN_PORT%
echo [提示] 本机访问模式：已绑定 127.0.0.1，无需登录
echo [提示] 如需局域网访问，请先将 config.json 中 auth.enabled 设为 true
echo [提示] 可选：创建 .venv 隔离依赖，或用 SERVER_MONITOR_PYTHON 指定解释器
echo [提示] 按 Ctrl+C 或直接关闭此窗口即可停止服务
echo.

if /i not "%~1"=="--no-browser" start "" /b cmd /c "ping -n 4 127.0.0.1 >nul & start http://localhost:%LISTEN_PORT%"

"%PYTHON_EXE%" app.py
if errorlevel 1 (
    echo.
    echo [错误] 服务异常退出。
    pause
)
