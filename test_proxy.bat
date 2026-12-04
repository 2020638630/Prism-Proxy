@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYTHONIOENCODING=utf-8"
"%PY%" "%~dp0tools\check_gateway.py" %*
set "PROXY_EXIT=%ERRORLEVEL%"
if not "%NO_PAUSE%"=="1" pause
exit /b %PROXY_EXIT%
