@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [提示] 已根据模板创建 .env，请填入凭证（例如 GOOGLE_AI_STUDIO_KEY 或 DEEPSEEK_API_KEY）后重新运行
    notepad .env
    if not "%NO_PAUSE%"=="1" pause
    exit /b 1
)

call tools\script_config.bat "%~1"
if errorlevel 1 exit /b 1

"%PY%" "tools\doctor.py" --port %PORT%
if errorlevel 1 (
    echo.
    echo [错误] 体检没通过，按上面的提示修完再试（setup.bat 可一键装依赖）
    if not "%NO_PAUSE%"=="1" pause
    exit /b 1
)

netstat -ano | findstr /r /c:":%PORT% .*LISTENING" >nul
if not errorlevel 1 (
    echo [提示] %PORT% 端口已在监听，服务可能已经在运行
    echo        先访问 http://127.0.0.1:%PORT%/healthz 确认；要重启请先运行 stop_proxy.bat %PORT%
    if not "%NO_PAUSE%"=="1" pause
    exit /b 0
)

echo ================================================
echo  Base URL : http://127.0.0.1:%PORT%/v1
echo  API Key  : 已配置 PROXY_API_KEY 时请使用该值
echo  关闭窗口即停止服务；日常建议用 start_proxy_daemon.bat 后台跑
echo ================================================
echo.

rem 输出统一 UTF-8（配合上面的 chcp 65001），重定向到文件时中文不乱码
set "PYTHONIOENCODING=utf-8"
set "PROXY_PORT=%PORT%"
"%PY%" "%~dp0prism_gateway.py"
set "PROXY_EXIT=%ERRORLEVEL%"
if not "%NO_PAUSE%"=="1" pause
exit /b %PROXY_EXIT%
