@echo off
chcp 65001 >nul
REM 学校监控系统 - 用户端构建脚本(含语音广播)
REM 请在本机外部终端运行:  cd /d e:\总文件\项目\school_management && build_app.bat
cd /d E:\school_monitor_app
echo ============================================
echo [1/3] flutter pub get
echo ============================================
call flutter pub get
if errorlevel 1 goto :fail

echo ============================================
echo [2/3] flutter analyze
echo ============================================
call flutter analyze
if errorlevel 1 goto :fail

echo ============================================
echo [3/3] flutter build windows --release
echo ============================================
call flutter build windows --release
if errorlevel 1 goto :fail

echo.
echo ============================================
echo  BUILD OK
echo  产物: E:\school_monitor_app\build\windows\x64\runner\Release\school_monitor.exe
echo ============================================
pause
exit /b 0

:fail
echo.
echo ********************************************
echo  构建失败, 请把上方报错信息发给管理员
echo ********************************************
pause
exit /b 1
