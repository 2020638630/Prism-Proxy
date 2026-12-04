@echo off
rem Shared dotenv parsing. Called from the project root; exports PY, PORT and MODEL.
set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PORT="
set "MODEL="
for /f "tokens=1,* delims==" %%a in ('""%PY%" "%~dp0script_config.py" "%~1""') do set "%%a=%%b"
if not defined PORT exit /b 1
exit /b 0
