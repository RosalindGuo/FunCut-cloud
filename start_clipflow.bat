@echo off
rem ============================================
rem  clipflow launcher: double-click to open.
rem  Starts the server if not already running,
rem  then opens the browser.
rem  Portable: uses the folder this script is in.
rem ============================================
set APPDIR=%~dp0
if "%APPDIR:~-1%"=="\" set APPDIR=%APPDIR:~0,-1%

set UV=%USERPROFILE%\.local\bin\uv.exe
if not exist "%UV%" set UV=uv

rem Skip server start if port 8001 is already in use
powershell -NoProfile -Command "exit @(Get-NetTCPConnection -Localport 8001 -State Listen -ErrorAction SilentlyContinue).Count"
if %errorlevel% GTR 0 goto open

rem Start server in a minimized window (close that window to stop it)
start "clipflow-server" /min "%UV%" run --directory "%APPDIR%" uvicorn app.main:app --port 8001

rem Wait until the server is ready (up to 30s)
powershell -NoProfile -Command "for($i=0;$i -lt 60;$i++){ if(Get-NetTCPConnection -Localport 8001 -State Listen -ErrorAction SilentlyContinue){exit 0}; Start-Sleep -Milliseconds 500 }"

:open
start http://localhost:8001

