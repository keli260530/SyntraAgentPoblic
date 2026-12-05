@echo off
chcp 65001 >nul
REM Syntra 無介面伺服器模式：不開視窗，開遙控 API（預設只接受本機連線）
REM 讓區域網路其他電腦連線：在下面那行最後加上  --host 0.0.0.0
cd /d "%~dp0"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
if not defined PY if exist "%~dp0runtime\python.exe" set "PY=%~dp0runtime\python.exe"
if not defined PY set "PY=python"
"%PY%" "%~dp0syntra_headless.py" serve %*
pause
