@echo off
rem Starts TeleBatch: double-click it, or "run.bat demo", "run.bat check".
rem First time: powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
rem keep the window open after an error when it was double-clicked
if errorlevel 1 pause
