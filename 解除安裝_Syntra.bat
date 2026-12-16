@echo off
chcp 65001 >nul
setlocal
title 解除安裝 Syntra Agent
REM 圖形化解除安裝 Syntra。
REM 安裝版：直接開 Uninstall.exe。
REM 一鍵安裝版：用 Windows 內建的 .NET Framework 編譯器把解除安裝程式編到暫存資料夾再開啟（不需要 Python）。

if exist "%~dp0Uninstall.exe" if exist "%~dp0runtime\Syntra.exe" (
    start "" "%~dp0Uninstall.exe" %*
    exit /b 0
)

set "SRC=%~dp0installer\launcher\SyntraUninstaller.cs"
if not exist "%SRC%" (
    echo [錯誤] 找不到解除安裝程式原始碼：installer\launcher\SyntraUninstaller.cs
    pause
    exit /b 1
)
set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
    echo [錯誤] 找不到 Windows 內建的 .NET Framework 4 編譯器，無法開啟解除安裝程式。
    pause
    exit /b 1
)
set "ICON="
if exist "%~dp0assets\syntra_icon.ico" set "ICON="/win32icon:%~dp0assets\syntra_icon.ico""
set "OUT=%TEMP%\SyntraUninstall_%RANDOM%%RANDOM%.exe"
echo 正在開啟解除安裝程式...
"%CSC%" /nologo /target:winexe /optimize+ /codepage:65001 "/out:%OUT%" %ICON% /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:Microsoft.CSharp.dll /r:System.Management.dll "%SRC%" >nul
if errorlevel 1 (
    echo [錯誤] 無法建立解除安裝程式。
    pause
    exit /b 1
)
cd /d "%TEMP%"
start "" "%OUT%" "/D=%~dp0." %*
exit /b 0
