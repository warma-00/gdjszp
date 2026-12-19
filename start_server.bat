@echo off
cd /d O:\gdjszp
start "" /B "O:\gdjszp\.venv\Scripts\pythonw.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8848 >> server.log 2>> server.err.log

