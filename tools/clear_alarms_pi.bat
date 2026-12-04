@echo off
rem Usage: clear_alarms_pi.bat <machine-id>
rem   Deletes ONE machine's alarm history on the Pi (e.g. the CLX after alarms were logged wrongly).
rem   Stops the monitor for a moment, clears, starts it again - the alarms active right now are then
rem   logged again with their own start time.
cd /d "%~dp0.."
call pi\pi_settings.bat
if "%~1"=="" (echo usage: clear_alarms_pi.bat ^<machine-id^>   e.g.  clear_alarms_pi.bat m13 & pause & exit /b 1)
ssh %PI% "cd ~/%PI_DIR% && systemctl --user stop machine-monitor.service && .venv/bin/python run.py --clear-alarms %~1; systemctl --user start machine-monitor.service"
pause
