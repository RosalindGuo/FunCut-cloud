@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_test.ps1"
if errorlevel 1 pause
start "" http://127.0.0.1:8001/