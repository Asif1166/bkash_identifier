@echo off
rem Starts the verifier API on 127.0.0.1:8000 (expose it with a tunnel / reverse proxy, see docs\API.md).
cd /d "%~dp0"
:loop
".venv\Scripts\uvicorn.exe" bkash_verifier.api:app --host 127.0.0.1 --port 8000 --proxy-headers >> data\api.log 2>&1
echo %date% %time% api exited, restarting in 5s >> data\api.log
timeout /t 5 /nobreak >nul
goto loop
