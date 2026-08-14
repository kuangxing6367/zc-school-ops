; 校园监控客户端安装程序
; 编译: "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" school_monitor.iss
[Setup]
AppId={{7E7C865B-6EDA-4BB5-9F96-5DE085B34DA2}
AppName=校园监控客户端
AppVersion=1.0.3
AppPublisher=校园监控
DefaultDirName={autopf}\SchoolMonitor
DisableProgramGroupPage=yes
OutputDir=D:\SchoolMonitor
OutputBaseFilename=SchoolMonitor_Setup
Compression=lzma2/max
SolidCompression=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=校园监控客户端
UninstallDisplayIcon={app}\school_monitor.exe
WizardStyle=modern

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Files]
Source: "E:\school_monitor_app\build\windows\x64\runner\Release\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\校园监控"; Filename: "{app}\school_monitor.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\校园监控"; Filename: "{app}\school_monitor.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\school_monitor.exe"; Description: "立即启动校园监控"; Flags: nowait postinstall skipifsilent

[Code]
// 授权 Users 组对安装目录可写, 保证客户端自动更新(整包 zip 替换)可用
procedure CurStepChanged(CurStep: TSetupStep);
var
  R: Integer;
begin
  if CurStep = ssInstall then
    // 结束正在运行的客户端, 避免文件占用导致安装失败
    Exec('taskkill.exe', '/f /im school_monitor.exe /t', '', SW_HIDE, ewWaitUntilTerminated, R);
  if CurStep = ssPostInstall then
    Exec('icacls.exe', '"{app}" /grant *S-1-5-32-545:(OI)(CI)M /T /Q', '', SW_HIDE, ewWaitUntilTerminated, R);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  R: Integer;
begin
  if CurUninstallStep = usUninstall then
    Exec('taskkill.exe', '/f /im school_monitor.exe /t', '', SW_HIDE, ewWaitUntilTerminated, R);
end;
