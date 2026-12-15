@echo off
rem SantaWork desktop launcher for Windows: tray + Mission Control window, no console left behind.
setlocal
set "HERE=%~dp0"
set "ROOT=%HERE%..\.."
if not defined SANTAWORK_ROOT set "SANTAWORK_ROOT=%ROOT%"
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
if not exist "%PYW%" set "PYW=pythonw.exe"
start "" "%PYW%" "%HERE%santawork_desktop.py" %*
endlocal
