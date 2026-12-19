@echo off
chcp 65001 >nul
cd /d O:\gdjszp
powershell -NoProfile -Command "try{(Invoke-WebRequest http://127.0.0.1:8848/api/health -TimeoutSec 2 -UseBasicParsing)|Out-Null}catch{Start-Process -FilePath 'O:\gdjszp\.venv\Scripts\pythonw.exe' -ArgumentList '-m','uvicorn','app.main:app','--host','0.0.0.0','--port','8848' -WorkingDirectory 'O:\gdjszp' -WindowStyle Hidden; Start-Sleep -Seconds 4}"
start http://127.0.0.1:8848
