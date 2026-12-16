@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
title Syntra Agent · 一鍵自動安裝程式 (MIT 開源核心)
cd /d "%~dp0"

echo ==============================================================
echo   Syntra Agent · 商用級一鍵環境安裝與啟動引導 (MIT License)
echo ==============================================================
echo.

REM 1. 優先偵測獨立內建執行環境 (runtime\Syntra.exe)
if exist "%~dp0runtime\Syntra.exe" if exist "%~dp0Syntra.exe" (
    echo [偵測完成] 已具備內建獨立執行環境，正在建立捷徑並啟動 Syntra...
    "%~dp0runtime\python.exe" "%~dp0scripts\setup_startup_and_shortcut.py" --silent --no-autostart >nul 2>&1
    start "" "%~dp0Syntra.exe"
    exit /b 0
)

REM 2. 動態偵測使用者電腦上的 Python 3.9+（支援 py launcher / PATH / 本機安裝目錄）
set "PY_CMD="
set "PY_ARGS="
call :find_python
if not defined PY_CMD (
    echo [1/4] 本機尚未安裝 Python 3.9+，嘗試透過 Windows winget 自動安裝 Python 3.11...
    where winget >nul 2>&1
    if !errorlevel!==0 (
        winget install -e --id Python.Python.3.11 --scope user --accept-package-agreements --accept-source-agreements
        set "PATH=%LOCALAPPDATA%\Programs\Python\Python311;%LOCALAPPDATA%\Programs\Python\Python311\Scripts;%PATH%"
        call :find_python
        REM 記錄 Python 是由這裡自動安裝的，解除安裝時可選擇一併移除
        if defined PY_CMD (echo Python.Python.3.11)>"%~dp0.syntra_installed_python"
    )
)

if not defined PY_CMD (
    echo.
    echo [錯誤] 找不到 Python 3.9 以上版本，且無法自動安裝。
    echo 請先至 https://www.python.org/downloads/ 下載安裝 Python 3.11+（安裝時請勾選 Add Python to PATH），
    echo 裝完後再次雙擊本檔案即可一鍵完成。
    echo.
    pause
    exit /b 2
)

echo [1/4] 偵測到 Python：%PY_CMD% %PY_ARGS%

REM 3. 建立專案隔離虛擬環境 .venv（不污染使用者全域 Python）
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
set "VENV_PYW=%~dp0.venv\Scripts\pythonw.exe"
if not exist "%VENV_PY%" (
    echo [2/4] 正在建立獨立隔離環境 (.venv)...
    "%PY_CMD%" %PY_ARGS% -m venv "%~dp0.venv"
    if errorlevel 1 (
        echo [錯誤] 建立虛擬環境失敗，請確認磁碟空間與目錄寫入權限。
        pause
        exit /b 3
    )
) else (
    echo [2/4] 已偵測到獨立環境 (.venv)，跳過重建。
)

REM 4. 依本機硬體環境自適應安裝相依套件
echo [3/4] 正在依您的電腦環境自動安裝必要相依套件（首次可能需要 1~3 分鐘）...
"%VENV_PY%" -m pip install --upgrade pip --quiet >nul 2>&1
"%VENV_PY%" -m installer --recommended --yes
if errorlevel 1 (
    echo [提示] 切換至標準 requirements.txt 安裝模式...
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
    if errorlevel 1 (
        echo [錯誤] 套件安裝失敗，請檢查網路連線後重試。
        pause
        exit /b 4
    )
) else (
    "%VENV_PY%" -m pip install -r "%~dp0requirements.txt" --quiet
)

REM 5. 建立桌面單一捷徑 (Syntra.lnk) 與開始功能表捷徑
echo [4/4] 正在建立桌面單一捷徑與開始功能表圖示...
"%VENV_PY%" "%~dp0scripts\setup_startup_and_shortcut.py" --no-autostart >nul 2>&1

REM 6. 註冊到 Windows「設定 → 應用程式」，可從那裡圖形化解除安裝（或雙擊 解除安裝_Syntra.bat）
for %%I in ("%~dp0.") do set "PROJ=%%~fI"
set "UNREG=HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\Syntra.Source"
reg add "%UNREG%" /v DisplayName /t REG_SZ /d "Syntra Agent（一鍵安裝版）" /f >nul 2>&1
reg add "%UNREG%" /v Publisher /t REG_SZ /d "Syntra Contributors (MIT)" /f >nul 2>&1
reg add "%UNREG%" /v InstallLocation /t REG_SZ /d "%PROJ%" /f >nul 2>&1
reg add "%UNREG%" /v DisplayIcon /t REG_SZ /d "%PROJ%\assets\syntra_icon.ico" /f >nul 2>&1
reg add "%UNREG%" /v UninstallString /t REG_SZ /d "\"%PROJ%\解除安裝_Syntra.bat\"" /f >nul 2>&1
reg add "%UNREG%" /v NoModify /t REG_DWORD /d 1 /f >nul 2>&1
reg add "%UNREG%" /v NoRepair /t REG_DWORD /d 1 /f >nul 2>&1

echo.
echo ==============================================================
echo   安裝完成！桌面已建立單一「Syntra」捷徑，正在啟動 Syntra...
echo   日後要移除：Windows「設定 → 應用程式」或雙擊 解除安裝_Syntra.bat
echo ==============================================================
start "" "%VENV_PYW%" "%~dp0desktop_app.py"
exit /b 0

:find_python
for %%C in (python python3) do (
    if not defined PY_CMD (
        for /f "delims=" %%P in ('where %%C 2^>nul') do (
            if not defined PY_CMD (
                "%%P" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
                if !errorlevel!==0 (
                    set "PY_CMD=%%P"
                    set "PY_ARGS="
                )
            )
        )
    )
)
if not defined PY_CMD (
    where py >nul 2>&1
    if !errorlevel!==0 (
        py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
        if !errorlevel!==0 (
            set "PY_CMD=py"
            set "PY_ARGS=-3"
        )
    )
)
if not defined PY_CMD (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
        if not defined PY_CMD if exist "%%~fD\python.exe" (
            "%%~fD\python.exe" -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
            if !errorlevel!==0 (
                set "PY_CMD=%%~fD\python.exe"
                set "PY_ARGS="
            )
        )
    )
)
exit /b 0
