@echo off
rem Starts the monitor with simulated machines and two days of history - no machines needed.
rem Opens http://localhost:8080 in your browser after a few seconds. Close this window to stop the demo.
cd /d "%~dp0"
set PY=python
if exist ".venv\Scripts\python.exe" set PY=".venv\Scripts\python.exe"
echo Demo with simulated machines - the dashboard opens in your browser (http://localhost:8080).
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep 6; Start-Process 'http://localhost:8080'"
%PY% run.py --demo %*
pause
