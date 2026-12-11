@echo off
title CreatorVault - Enable Windows Auto-Start
color 0A
echo ============================================================
echo   CreatorVault - Enable Automatic Background Startup
echo ============================================================
echo.

set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS_TARGET=%~dp0Start_Background.vbs"
set "SHORTCUT_PATH=%STARTUP_DIR%\CreatorVault_Engine.lnk"

powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut('%SHORTCUT_PATH%'); $s.TargetPath = 'wscript.exe'; $s.Arguments = '\"%VBS_TARGET%\"'; $s.WorkingDirectory = '%~dp0'; $s.Save()"

echo [1/2] Windows Startup shortcut created at:
echo       %SHORTCUT_PATH%
echo.
echo [2/2] Starting CreatorVault Engine silently in background...
wscript.exe "%VBS_TARGET%"
echo.
echo Waiting for engine to come online...
powershell -NoProfile -Command "for($i=0;$i -lt 20;$i++){ try{ $r = Invoke-RestMethod -Uri 'http://127.0.0.1:5000/health' -TimeoutSec 1; if($r.status -eq 'online'){ Write-Host 'SUCCESS: CreatorVault Engine is ONLINE!'; break } } catch{} Start-Sleep -Milliseconds 500 }"
echo.
echo Opening http://127.0.0.1:5000 ...
start "" "http://127.0.0.1:5000"
pause
