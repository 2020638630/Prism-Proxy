@echo off
chcp 65001 >nul
setlocal EnableExtensions
pushd "%~dp0."
call tools\script_config.bat "%~1"
if errorlevel 1 (
    popd
    exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\stop_proxy.ps1" -ProjectRoot "%CD%" -Port %PORT%
set "STOP_EXIT=%ERRORLEVEL%"
if not "%NO_PAUSE%"=="1" pause
popd
exit /b %STOP_EXIT%
