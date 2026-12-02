@echo off
rem Starts the bKash portal monitor (needs a desktop session: it opens a visible browser).
cd /d "%~dp0"
:loop
".venv\Scripts\python.exe" -m bkash_verifier.monitor >> data\monitor.log 2>&1
echo %date% %time% monitor exited, restarting in 30s >> data\monitor.log
timeout /t 30 /nobreak >nul
goto loop
