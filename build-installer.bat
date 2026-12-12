@echo off
REM build-installer.bat - double-click to build the CopyTrades installer.
REM
REM Wraps make-installer.ps1: runs PyInstaller (CopyTrades.spec) then
REM Inno Setup (CopyTrades.iss), producing installer\CopyTradesSetup-<ver>.exe.
REM Any arguments are passed through, e.g.:
REM     build-installer.bat -SkipPyInstaller
REM     build-installer.bat -Version 0.2.0

setlocal
cd /d "%~dp0"
title CopyTrades installer build

REM The build needs the project venv (created by setup.bat).
if not exist ".venv\Scripts\python.exe" (
    echo ERROR: Python venv not found at .venv
    echo Run setup.bat first, then double-click this file again.
    echo.
    pause
    exit /b 1
)

REM PyInstaller is not part of the project dependencies - add it if missing.
".venv\Scripts\python.exe" -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo PyInstaller not found in the venv - installing it...
    ".venv\Scripts\python.exe" -m pip install pyinstaller
    if errorlevel 1 (
        echo ERROR: could not install PyInstaller.
        echo.
        pause
        exit /b 1
    )
)

REM Prefer PowerShell 7 (pwsh); fall back to Windows PowerShell.
set "PS=powershell.exe"
where pwsh.exe >nul 2>&1 && set "PS=pwsh.exe"

"%PS%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0make-installer.ps1" %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo BUILD SUCCEEDED - opening the installer folder.
    if exist "%~dp0installer" start "" explorer.exe "%~dp0installer"
) else (
    echo BUILD FAILED with exit code %RC% - see the error above.
)
echo.
pause
exit /b %RC%
