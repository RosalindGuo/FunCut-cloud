@echo off
rem ============================================
rem  clipflow one-time setup for Windows.
rem  Installs uv + Python deps + ffmpeg, creates
rem  config.toml and a desktop shortcut.
rem  Safe to run multiple times.
rem ============================================
setlocal
set APPDIR=%~dp0
if "%APPDIR:~-1%"=="\" set APPDIR=%APPDIR:~0,-1%

echo.
echo === [1/5] Checking uv (Python package manager) ===
set UV=%USERPROFILE%\.local\bin\uv.exe
if exist "%UV%" goto uv_ok
where uv >nul 2>nul && (set UV=uv& goto uv_ok)
echo Installing uv ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
if not exist "%UV%" (
  echo [ERROR] uv install failed. Check your network and rerun setup.bat
  pause & exit /b 1
)
:uv_ok
echo uv OK

echo.
echo === [2/5] Checking ffmpeg ===
where ffmpeg >nul 2>nul
if %errorlevel%==0 goto ffmpeg_ok
echo Installing ffmpeg via winget (this may take a few minutes) ...
winget install --id Gyan.FFmpeg -e --source winget --accept-package-agreements --accept-source-agreements --disable-interactivity
:ffmpeg_ok
echo ffmpeg OK

echo.
echo === [3/5] Installing Python dependencies (first run: 2-5 min) ===
"%UV%" sync --directory "%APPDIR%"
if errorlevel 1 (
  echo [ERROR] dependency install failed. Check your network and rerun setup.bat
  pause & exit /b 1
)

echo.
echo === [4/5] Creating config.toml ===
if not exist "%APPDIR%\config.toml" (
  copy /y "%APPDIR%\config.example.toml" "%APPDIR%\config.toml" >nul
  echo Created config.toml from template. REMEMBER to fill in your API keys!
) else (
  echo config.toml already exists, keeping it.
)
rem Write detected ffmpeg path into config.toml (PATH may not refresh this session)
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$exe = (Get-Command ffmpeg -ErrorAction SilentlyContinue).Source; if (-not $exe) { $exe = Get-ChildItem \"$env:LOCALAPPDATA\Microsoft\WinGet\Packages\" -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty FullName }; if ($exe) { $cfg = '%APPDIR%\config.toml'; $text = Get-Content $cfg -Raw -Encoding UTF8; $text = $text -replace 'ffmpeg_path = \"\"', ('ffmpeg_path = \"' + ($exe -replace '\\','/') + '\"'); [IO.File]::WriteAllText($cfg, $text) }"

echo.
echo === [5/5] Creating desktop shortcut ===
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut([Environment]::GetFolderPath('Desktop') + '\clipflow.lnk'); $sc.TargetPath = '%APPDIR%\start_clipflow.bat'; $sc.WorkingDirectory = '%APPDIR%'; $sc.WindowStyle = 7; $sc.IconLocation = 'C:\Windows\System32\imageres.dll,262'; $sc.Save()"

echo.
echo ============================================
echo  Setup complete!
echo  1. Open config.toml and fill in the API keys
echo     (ask the project owner for them)
echo  2. Double-click the "clipflow" shortcut on
echo     your desktop to start.
echo ============================================
pause
