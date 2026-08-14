@echo off
rem SchoolAgent watchdog: restart agent if not running
tasklist /fi "imagename eq school_agent.exe" | findstr /i school_agent.exe >nul
if errorlevel 1 start "" "C:\Program Files\SchoolAgent\school_agent.exe"
