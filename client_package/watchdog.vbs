' SchoolAgent watchdog: hidden window launcher
' 由任务计划调用, 隐藏运行 watchdog.bat, 避免弹出 cmd 窗口
Dim fso, dir, sh
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.Run "cmd /c """ & dir & "\watchdog.bat""", 0, False
