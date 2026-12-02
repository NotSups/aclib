@echo off
setlocal
cd /d "%~dp0"
if not exist "python\python.exe" (
  echo Python embarque introuvable dans .\python
  pause
  exit /b 1
)
start "" http://127.0.0.1:8000
"python\python.exe" app.py
pause
