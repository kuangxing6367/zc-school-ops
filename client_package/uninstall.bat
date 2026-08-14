@echo off
chcp 65001 >nul
cd /d "%~dp0"

net session >nul 2>&1
if %errorlevel% neq 0 (
  echo [错误] 请右键本脚本, 选择"以管理员身份运行"。
  pause
  exit /b 1
)

sc stop SchoolAgentClient >nul 2>&1
sc delete SchoolAgentClient >nul 2>&1
school_agent_client.exe --uninstall
echo 已卸载客户端服务。
pause
