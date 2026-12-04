@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo   Prism环境准备
echo ============================================
echo.

set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=%CD%\.venv\Scripts\python.exe"
"%PY%" -c "import sys; sys.exit(sys.version_info[:2] < (3, 12))" >nul 2>nul
if errorlevel 1 (
    echo [X] 需要 Python 3.12+；请安装并加入 PATH，或准备有效的项目 .venv
    echo     下载: https://www.python.org/downloads/
    pause
    exit /b 1
)

for /f "tokens=2" %%v in ('""%PY%" -V 2^>^&1"') do set PYVER=%%v
echo [1/4] Python %PYVER%

echo [2/4] 准备虚拟环境并安装依赖...
if not exist ".venv\Scripts\python.exe" (
    "%PY%" -m venv .venv
    if errorlevel 1 (
        echo [X] 创建虚拟环境失败，请检查 python -m venv 是否可用
        pause
        exit /b 1
    )
    echo       已创建项目内虚拟环境 .venv（与全局 Python 环境隔离）
)
".venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [X] 依赖安装失败，请检查网络或代理设置
    pause
    exit /b 1
)

if not exist ".env" (
    copy /y ".env.example" ".env" >nul
    echo [3/4] 已生成 .env
    echo       请打开 .env 配置所选模型通道，例如 AI Studio 的 GOOGLE_AI_STUDIO_KEY
) else (
    echo [3/4] .env 已存在，跳过
)

echo [4/4] 体检（依赖 / .env / 鉴权 / 端口）...
echo.
".venv\Scripts\python.exe" "tools\doctor.py"
set "DOCTOR_RC=%ERRORLEVEL%"
echo.

echo 准备完成。
echo   启动服务: start_proxy_daemon.bat ^(后台^)  或  start_proxy.bat ^(前台^)
echo   自测接口: test_proxy.bat
echo   跑测试:   .venv\Scripts\python.exe -m pip install -r requirements-dev.txt ^&^& .venv\Scripts\python.exe -m pytest
echo.
if not "%DOCTOR_RC%"=="0" (
    echo [注意] 体检有致命问题，按上面的提示补完配置再启动
)
pause
exit /b %DOCTOR_RC%
