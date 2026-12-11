@echo off
title CreatorVault - Local Video Engine
color 0B
echo ============================================================
echo   CreatorVault - Personal Social Media Video Archiver
echo ============================================================
echo.

:: 1. Check if Python is installed
python --version >nul 2>&1
if %errorlevel% neq 0 (
    color 0C
    echo [ERROR] Python was not found on your system PATH!
    echo Please install Python 3.9+ from https://www.python.org/downloads/
    echo IMPORTANT: Check "Add Python to PATH" during installation.
    echo.
    pause
    exit /b 1
)

:: 2. Verify server.py exists in the same folder
if not exist "%~dp0server.py" (
    color 0C
    echo [ERROR] server.py was not found in: %~dp0
    echo Please keep server.py and Start_CreatorVault.bat in the same folder.
    echo.
    pause
    exit /b 1
)

:: 3. Install required Python packages only if missing (fast startup)
python -c "import flask, flask_cors, yt_dlp" >nul 2>&1
if %errorlevel% neq 0 (
    echo [1/2] Installing required Python dependencies...
    python -m pip install --upgrade flask flask-cors yt-dlp imageio-ffmpeg
) else (
    echo [1/2] Dependencies ready.
)

echo.
echo [2/2] Launching CreatorVault Engine on http://127.0.0.1:5000 ...
echo Keep this terminal window open while downloading videos!
echo.
start /b "" powershell -NoProfile -Command "for($i=0;$i -lt 30;$i++){ try{ $r = Invoke-RestMethod -Uri 'http://127.0.0.1:5000/health' -TimeoutSec 1; if($r.status -eq 'online'){ Start-Process 'http://127.0.0.1:5000'; break } } catch{} Start-Sleep -Milliseconds 500 }"
python "%~dp0server.py"
if %errorlevel% neq 0 pause
