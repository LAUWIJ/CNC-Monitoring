@echo off
rem Usage: fix_reset_aborts_pi.bat <machine-id>
rem   One-off: reclassify past COMPLETED cycles that ended by RESET as ABORTED for one machine.
rem   Use after adding a machine that has a part counter (e.g. a DMG MDC machine), to clean up the first
rem   cycles that were logged COMPLETED before the monitor had seen the counter tick.
cd /d "%~dp0.."
call pi\pi_settings.bat
if "%~1"=="" (echo usage: fix_reset_aborts_pi.bat ^<machine-id^>   e.g.  fix_reset_aborts_pi.bat m13 & pause & exit /b 1)
ssh %PI% "cd ~/%PI_DIR% && .venv/bin/python run.py --fix-reset-aborts %~1"
pause
