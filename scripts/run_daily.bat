@echo off
rem KRX daily batch (manual run). Args pass through: run_daily.bat -BaseDate 20261211
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_daily.ps1" %*
exit /b %ERRORLEVEL%
