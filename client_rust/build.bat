@echo off
REM School Agent Client - Build Script (ASCII only, no encoding issues)
cd /d "%~dp0"

set "CARGO_BIN=%USERPROFILE%\.cargo\bin\cargo.exe"
set "CARGO_REAL=%USERPROFILE%\.rustup\toolchains\stable-x86_64-pc-windows-gnu\bin\cargo.exe"

if not exist "%CARGO_BIN%" goto try_real
set "CARGO=%CARGO_BIN%"
goto run

:try_real
if not exist "%CARGO_REAL%" goto no_cargo
set "CARGO=%CARGO_REAL%"

:run
echo [BUILD] Using: %CARGO%
"%CARGO%" build --release
if errorlevel 1 goto fail

echo.
echo [OK] Output: %~dp0target\release\school_agent_client.exe
echo.
echo Next steps (run as Administrator):
echo   1) reg add "HKLM\SOFTWARE\SchoolAgent" /v ServerIP /t REG_SZ /d your-server.example.com /f
echo   2) reg add "HKLM\SOFTWARE\SchoolAgent" /v ServerPort /t REG_DWORD /d 8005 /f
echo   3) reg add "HKLM\SOFTWARE\SchoolAgent" /v RegToken /t REG_SZ /d CHANGE_ME /f
echo   4) target\release\school_agent_client.exe --install
pause
exit /b 0

:no_cargo
echo [ERROR] cargo.exe not found.
echo Check: %CARGO_BIN%
echo Check: %CARGO_REAL%
echo Install Rust first, then retry.
pause
exit /b 1

:fail
echo.
echo [FAILED] Build error. Send me the error output above.
pause
exit /b 1
