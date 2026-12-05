@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "%~dp0Syntra.exe" if exist "%~dp0runtime\Syntra.exe" (
    start "" "%~dp0Syntra.exe"
    exit /b 0
)
set "PYW="
if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not defined PYW if exist "%~dp0runtime\Syntra.exe" set "PYW=%~dp0runtime\Syntra.exe"
if not defined PYW if exist "%~dp0runtime\pythonw.exe" set "PYW=%~dp0runtime\pythonw.exe"
if not defined PYW for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do if not defined PYW set "PYW=%%P"
if not defined PYW for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%~fD\pythonw.exe" set "PYW=%%~fD\pythonw.exe"
if not defined PYW set "PYW=pythonw.exe"
"%PYW%" "%~dp0scripts\setup_startup_and_shortcut.py" --silent --no-autostart >nul 2>&1
start "" "%PYW%" "%~dp0desktop_app.py"
