@echo off
chcp 65001 >nul
title SchoolAgent 客户端一键安装
cd /d "%~dp0"

net session >nul 2>&1
if %errorlevel% neq 0 (
  echo [错误] 请右键本脚本, 选择"以管理员身份运行"。
  pause
  exit /b 1
)

echo ============================================
echo  学校希沃一体机运维客户端 - 一键安装
echo  服务器: your-server.example.com:8005
echo ============================================

echo [0/6] 清理旧客户端(杀进程 + 卸载 Rust 服务, 避免文件占用)...
taskkill /f /im school_agent_client.exe >nul 2>&1
taskkill /f /im school_agent_cam.exe >nul 2>&1
taskkill /f /im school_agent_helper.exe >nul 2>&1
taskkill /f /im school_agent.exe >nul 2>&1
sc stop SchoolAgentClient >nul 2>&1
if exist "C:\Program Files\SchoolAgent\school_agent_client.exe" (
  "C:\Program Files\SchoolAgent\school_agent_client.exe" --uninstall >nul 2>&1
)
reg delete "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Run" /v SchoolAgentHelper /f >nul 2>&1
reg delete "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Run" /v SchoolAgent /f >nul 2>&1

echo [1/6] 写入注册表配置...
reg add "HKLM\SOFTWARE\SchoolAgent" /v ServerIP /t REG_SZ /d your-server.example.com /f >nul
reg add "HKLM\SOFTWARE\SchoolAgent" /v ServerPort /t REG_DWORD /d 8005 /f >nul
reg add "HKLM\SOFTWARE\SchoolAgent" /v RegToken /t REG_SZ /d CHANGE_ME /f >nul

echo [2/6] 复制纯 Python 客户端(一体进程: 控制通道+采集推流+音量/弹窗)...
if not exist "C:\Program Files\SchoolAgent" mkdir "C:\Program Files\SchoolAgent"
if exist dist\school_agent.exe (
  copy /y dist\school_agent.exe "C:\Program Files\SchoolAgent\school_agent.exe" >nul
  echo [OK] school_agent.exe 已复制。
) else if exist school_agent.exe (
  copy /y school_agent.exe "C:\Program Files\SchoolAgent\school_agent.exe" >nul
  echo [OK] school_agent.exe 已复制。
) else (
  echo [错误] 未找到 school_agent.exe。
  pause
  exit /b 1
)
reg add "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Run" /v SchoolAgent /t REG_SZ /d "\"C:\Program Files\SchoolAgent\school_agent.exe\"" /f >nul

echo [3/6] 启动纯 Python 客户端(用户会话常驻)...
start "" "C:\Program Files\SchoolAgent\school_agent.exe"
echo [OK] school_agent.exe 已启动(常驻, 控制通道+采集推流+音量/弹窗)。

echo [4/6] 可选: Python 运行环境(纯 Python 客户端已内置, 无需额外安装)。
where python >nul 2>&1
if %errorlevel% neq 0 (
  echo [提示] 未找到系统 python(不影响, 客户端已打包内置运行环境)。
)

echo [5/6] 完成。清理旧版本残留文件...
del "C:\Program Files\SchoolAgent\school_agent_cam.exe" >nul 2>&1
del "C:\Program Files\SchoolAgent\school_agent_helper.exe" >nul 2>&1
del "C:\Program Files\SchoolAgent\school_agent_client.exe" >nul 2>&1
del "C:\Program Files\SchoolAgent\monitor.py" >nul 2>&1

echo [6/6] 确认运行状态...
tasklist /fi "imagename eq school_agent.exe" | findstr /i school_agent >nul 2>&1
if %errorlevel% equ 0 (
  echo [OK] school_agent.exe 正在运行。
) else (
  echo [提示] school_agent.exe 未检测到, 请检查上方启动输出。
)

echo.
echo 本机设备序列号(SN)如下, 请发给管理员加入白名单后才能上线:
for /f "tokens=2,*" %%a in ('reg query "HKLM\SOFTWARE\SchoolAgent" /v HardwareSN 2^>nul') do echo   SN = %%b
echo.
echo 如未显示 SN, 稍后运行: reg query "HKLM\SOFTWARE\SchoolAgent" /v HardwareSN
pause
