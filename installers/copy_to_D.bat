@echo off
title Build & sync packages to D:\SchoolMonitor
chcp 65001 >nul

rem ---- locate ISCC (Inno Setup 6 or 7) ----
set "ISS=C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
if not exist "%ISS%" set "ISS=C:\Program Files (x86)\Inno Setup 7\ISCC.exe"
if not exist "%ISS%" (
    echo [ERROR] ISCC.exe not found. Please install Inno Setup 6/7.
    pause
    exit /b 1
)

set "SRC=%~dp0"
set "DST=D:\SchoolMonitor"

if not exist "%DST%" mkdir "%DST%"

echo === 1. Build SchoolAgent_Setup.exe  ===
"%ISS%" "%SRC%school_agent.iss"
if errorlevel 1 ( echo [ERROR] SchoolAgent build failed & pause & exit /b 1 )

echo === 2. Build SchoolMonitor_Setup.exe ===
"%ISS%" "%SRC%school_monitor.iss"
if errorlevel 1 ( echo [ERROR] SchoolMonitor build failed & pause & exit /b 1 )

echo === 3. Sync extras (apk / zip / version.json) ===
copy /y "%SRC%..\server_python\updates\app-release.apk" "%DST%\" >nul
copy /y "%SRC%..\server_python\updates\school_monitor_win.zip" "%DST%\" >nul
copy /y "%SRC%..\server_python\updates\version.json" "%DST%\" >nul

echo.
echo Done. Files in %DST%:
dir /b "%DST%"
echo.
pause
