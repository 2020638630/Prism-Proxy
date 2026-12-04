@echo off
chcp 65001 >nul
setlocal EnableExtensions
pushd "%~dp0."

call tools\script_config.bat "%~1"
if errorlevel 1 exit /b 1

"%PY%" "tools\doctor.py" --port %PORT%
if errorlevel 1 (
    echo.
    echo [错误] 体检没通过，按上面的提示修完再试（setup.bat 可一键装依赖）
    if not "%NO_PAUSE%"=="1" pause
    popd
    exit /b 1
)

rem 端口已被占用就不再启动，避免第二个进程静默退出
netstat -ano | findstr /r /c:":%PORT% .*LISTENING" >nul
if not errorlevel 1 (
    echo.
    echo [提示] %PORT% 端口已在监听，服务可能已在运行
    echo         需要重启请先运行 stop_proxy.bat %PORT%
    if not "%NO_PAUSE%"=="1" pause
    popd
    exit /b 1
)

if not exist "logs" mkdir logs
rem 清掉上一次的残留输出，免得这次失败时看到的是旧报错
del /q "logs\console.out.log" "logs\console.err.log" "logs\proxy.pid" >nul 2>nul

rem 交给 PowerShell 的子进程继承（不污染当前窗口的环境）
set "PROXY_CWD=%CD%"
set "PROXY_PY=%PY%"
set "PROXY_PORT=%PORT%"
set "PYTHONUNBUFFERED=1"
rem 让子进程的 stdout/stderr 一律 UTF-8：否则「导入阶段就崩」（如缺依赖）的 traceback 会按 GBK 落盘，
rem 日志里全是乱码；上面 chcp 65001 保证控制台侧也是 UTF-8
set "PYTHONIOENCODING=utf-8"

echo.
echo 正在后台启动代理（端口 %PORT%）...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference = 'Stop'; $p = Start-Process -FilePath $env:PROXY_PY -ArgumentList ([char]34 + (Join-Path $env:PROXY_CWD 'prism_gateway.py') + [char]34) -WorkingDirectory $env:PROXY_CWD -WindowStyle Hidden -RedirectStandardOutput (Join-Path $env:PROXY_CWD 'logs\console.out.log') -RedirectStandardError (Join-Path $env:PROXY_CWD 'logs\console.err.log') -PassThru; $p.Id | Set-Content -LiteralPath (Join-Path $env:PROXY_CWD 'logs\proxy.pid') -Encoding ascii; exit 0"
if errorlevel 1 (
    echo [错误] 启动进程失败（PowerShell 报错见上）
    if not "%NO_PAUSE%"=="1" pause
    popd
    exit /b 1
)

echo 等待服务就绪...
rem 退出码：0=就绪 2=进程已退出（通常是缺依赖/配置错） 3=超时
powershell -NoProfile -ExecutionPolicy Bypass -Command "$procId = Get-Content -LiteralPath (Join-Path $env:PROXY_CWD 'logs\proxy.pid') -ErrorAction SilentlyContinue; if (-not $procId) { exit 2 }; $procId = [int]$procId; $url = 'http://127.0.0.1:' + $env:PROXY_PORT + '/healthz'; for ($i = 0; $i -lt 40; $i++) { if (-not (Get-Process -Id $procId -ErrorAction SilentlyContinue)) { exit 2 }; try { $r = Invoke-WebRequest -Uri $url -TimeoutSec 2 -UseBasicParsing; Write-Output ('     ' + $r.Content); exit 0 } catch { Start-Sleep -Milliseconds 500 } }; exit 3"
if "%ERRORLEVEL%"=="2" goto :died
if "%ERRORLEVEL%"=="3" goto :timeout
if not "%ERRORLEVEL%"=="0" goto :died

echo.
echo 服务已在后台运行，关闭本窗口不影响。
echo   面板: http://127.0.0.1:%PORT%/dashboard
echo   日志: logs\proxy.log / logs\console.err.log
echo   停止: stop_proxy.bat %PORT%
echo.
if not "%NO_PAUSE%"=="1" pause
popd
exit /b 0

:died
echo.
echo [错误] 进程启动后立刻退出了，控制台输出末尾：
echo --------------------------------------------------
rem 日志是 UTF-8，交给 PowerShell 截尾后写成无 BOM 的 UTF-8，再用 type 原样显示（避免中文乱码）
powershell -NoProfile -Command "$p = Join-Path $env:PROXY_CWD 'logs\console.err.log'; $q = Join-Path $env:PROXY_CWD 'logs\_tail.txt'; if (Test-Path -LiteralPath $p) { $l = [IO.File]::ReadAllLines($p, [Text.Encoding]::UTF8); [IO.File]::WriteAllLines($q, ($l | Select-Object -Last 20), (New-Object Text.UTF8Encoding($false))) }" 2>nul
if exist "logs\_tail.txt" type "logs\_tail.txt"
del /q "logs\_tail.txt" >nul 2>nul
echo --------------------------------------------------
echo 常见原因：依赖没装（跑 setup.bat）、端口被占、.env 配置错
if not "%NO_PAUSE%"=="1" pause
popd
exit /b 1

:timeout
echo.
echo [警告] 等待周期内没等到 /healthz 响应，进程可能卡在启动阶段
echo        看 logs\console.err.log 与 logs\proxy.log；极慢时先用 start_proxy.bat 前台跑一次
if not "%NO_PAUSE%"=="1" pause
popd
exit /b 1
