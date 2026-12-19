Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = "O:\gdjszp"
ws.Run """O:\gdjszp\.venv\Scripts\pythonw.exe"" -m uvicorn app.main:app --host 0.0.0.0 --port 8848", 0, False
