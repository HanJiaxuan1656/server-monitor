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

:: 与应用共用配置加载器，完整应用 .env、指定配置文件和环境变量。
set "LISTEN_PORT="
set "AUTH_ENABLED="
set "LAUNCH_SUMMARY=%TEMP%\server-monitor-config-%RANDOM%-%RANDOM%.tmp"
"%PYTHON_EXE%" monitor_config.py --summary --batch >"%LAUNCH_SUMMARY%"
set "CONFIG_EXIT=%errorlevel%"
if "%CONFIG_EXIT%"=="2" (
    del /q "%LAUNCH_SUMMARY%" >nul 2>&1
    echo [提示] 未找到 config.json，正在从模板创建默认配置。
    if exist "config.example.json" copy "config.example.json" "config.json" >nul
    echo [提示] 请编辑服务器信息后重新启动。
    pause
    exit /b 0
)
if not "%CONFIG_EXIT%"=="0" (
    del /q "%LAUNCH_SUMMARY%" >nul 2>&1
    echo [错误] 配置校验失败，未启动服务。
    exit /b 1
)
for /f "usebackq tokens=1,2 delims==" %%A in ("%LAUNCH_SUMMARY%") do (
    if "%%A"=="LISTEN_PORT" set "LISTEN_PORT=%%B"
    if "%%A"=="AUTH_ENABLED" set "AUTH_ENABLED=%%B"
)
del /q "%LAUNCH_SUMMARY%" >nul 2>&1
if not defined LISTEN_PORT exit /b 1

echo ==================================================
echo   服务器监控中心 ^(端口: %LISTEN_PORT%^)
echo ==================================================
echo [信息] 使用 Python: %PYTHON_EXE%

:: 精确检查目标端口是否已在监听（带尾部空格避免误匹配 50001 等端口）
netstat -ano | findstr /R /C:":%LISTEN_PORT% .*LISTENING" >nul 2>&1
if %errorlevel%==0 (
    echo [错误] 端口 %LISTEN_PORT% 已被占用，请关闭旧服务或修改端口后重试。
    echo [提示] 启动脚本不会结束占用端口的进程。
    exit /b 1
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
if "%AUTH_ENABLED%"=="1" (
    echo [提示] 当前配置已启用登录鉴权。
) else (
    echo [提示] 当前为本机免登录模式，写操作仍校验页面令牌。
)
echo [提示] 可选：创建 .venv 隔离依赖，或用 SERVER_MONITOR_PYTHON 指定解释器
echo [提示] 按 Ctrl+C 或直接关闭此窗口即可停止服务
echo.

if /i not "%~1"=="--no-browser" start "" /b cmd /c "ping -n 4 127.0.0.1 >nul & start http://localhost:%LISTEN_PORT%"

"%PYTHON_EXE%" app.py
set "APP_EXIT=%errorlevel%"
if not "%APP_EXIT%"=="0" (
    echo.
    echo [错误] 服务异常退出。
    pause
)
exit /b %APP_EXIT%
