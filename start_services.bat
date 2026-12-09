@echo off
rem HomeAPI persistent launcher (python.exe + -u; pythonw.exe deadlocks this app's stdout logging)
set PY=C:\Users\Ushop\AppData\Local\Programs\Python\Python311\python.exe
cd /d F:\homeapi-cn
start "" /min "%PY%" -u agw_adapter.py
timeout /t 3 /nobreak >nul
start "" /min "%PY%" -u server.py
rem portal80.py not used: server.py itself binds 80 + 8081
