@echo off
rem KRX Open API → PostgreSQL 수집기 (pythonw: 콘솔 창 없음)
cd /d "%~dp0"
start "" pythonw app.py
