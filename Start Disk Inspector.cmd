@echo off
setlocal
set "DISK_INSPECTOR_PY=%LocalAppData%\Programs\Python\Python312\pythonw.exe"
if exist "%DISK_INSPECTOR_PY%" (
    start "TaroKit AI Dev Disk Inspector" "%DISK_INSPECTOR_PY%" "%~dp0app.py"
    exit /b
)
where pyw.exe >nul 2>&1
if errorlevel 1 (
    echo Python 3.12 with Tk is required.
    pause
    exit /b 1
)
start "TaroKit AI Dev Disk Inspector" pyw.exe -3.12 "%~dp0app.py"
