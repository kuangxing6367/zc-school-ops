; SchoolAgent 设备端安装程序
; 编译: "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" school_agent.iss
[Setup]
AppId={{59BB8564-CE17-49F0-AD87-9B101EA9A858}
AppName=SchoolAgent 设备端
AppVersion=1.2.1
AppPublisher=校园监控
DefaultDirName={autopf}\SchoolAgent
DisableProgramGroupPage=yes
OutputDir=D:\SchoolMonitor
OutputBaseFilename=SchoolAgent_Setup
Compression=lzma2/max
SolidCompression=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=SchoolAgent 设备端
UninstallDisplayIcon={app}\school_agent.exe
WizardStyle=modern

[Languages]
Name: "chinesesimp"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Files]
; C# 版设备端(含 ffmpeg.exe 软编 + watchdog)
Source: "..\SchoolAgent\publish_deploy\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Registry]
; 服务器地址列表: 按顺序尝试, 公网优先, 内网回退(部署时修改)
Root: HKLM; Subkey: "SOFTWARE\SchoolAgent"; ValueType: string; ValueName: "ServerIPs"; ValueData: "your-server.example.com,your-internal-ip"; Flags: uninsdeletekey
Root: HKLM; Subkey: "SOFTWARE\SchoolAgent"; ValueType: dword; ValueName: "ServerPort"; ValueData: 8005

[Run]
Filename: "{app}\school_agent.exe"; Description: "立即启动设备端"; Flags: nowait postinstall skipifsilent

[Code]
var
  ConfigPage: TInputQueryWizardPage;

function GetHardwareSN: string;
var
  Locator, Service: Variant;
  Item: string;
begin
  Result := '';
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('', 'root\CIMV2');
    // 依次尝试: 主板序列号 -> 系统产品序列号 -> BIOS 序列号
    Item := Service.Get('Win32_BaseBoard').SerialNumber;
    if Item <> '' then Result := Trim(Item);
    if Result = '' then
    begin
      Item := Service.Get('Win32_ComputerSystemProduct').IdentifyingNumber;
      if Item <> '' then Result := Trim(Item);
    end;
    if Result = '' then
    begin
      Item := Service.Get('Win32_BIOS').SerialNumber;
      if Item <> '' then Result := Trim(Item);
    end;
  except
    Result := '';
  end;
  if Result = '' then
    Result := GetComputerNameString;
end;

procedure InitializeWizard;
begin
  ConfigPage := CreateInputQueryPage(wpSelectDir, '设备配置', '请确认设备编号(SN)与注册密钥',
    'SN 用于在服务器上标识本机(已自动读取主板序列号, 可修改);'#13#10'注册密钥需与服务器 register_key 一致(默认 CHANGE_ME, 部署时修改)。');
  ConfigPage.Add('注册密钥(RegToken):', False);
  ConfigPage.Values[0] := GetHardwareSN;
  ConfigPage.Values[1] := 'CHANGE_ME';
end;

procedure StopAgent;
var
  R: Integer;
begin
  // 结束正在运行的 agent 并删除旧守护任务(否则 watchdog 会重新拉起导致文件占用)
  Exec('taskkill.exe', '/f /im school_agent.exe /t', '', SW_HIDE, ewWaitUntilTerminated, R);
  Exec('schtasks.exe', '/delete /tn "SchoolAgentWatchdog" /f', '', SW_HIDE, ewWaitUntilTerminated, R);
end;

// 检测 .NET 9 Desktop Runtime 是否已安装(注册表 sharedfx)
function IsDotnet9DesktopInstalled: Boolean;
var
  V: string;
begin
  Result := False;
  try
    if RegQueryStringValue(HKLM, 'SOFTWARE\dotnet\Setup\InstalledVersions\x64\sharedfx\Microsoft.WindowsDesktop.App', 'Version', V) then
      Result := Copy(V, 1, 2) = '9.';
  except
  end;
end;

// 联网下载并静默安装 .NET 9 Desktop Runtime(优先 curl, 失败回退 PowerShell)
procedure DownloadAndInstallDotnet;
var
  R, Code: Integer;
  Exe: string;
begin
  Exe := ExpandConstant('{tmp}\dotnet-runtime-9.exe');
  Exec('cmd.exe', '/c curl.exe -L -sS -o "' + Exe + '" "https://aka.ms/dotnet/9.0/windowsdesktop-runtime/windows-x64"',
       '', SW_HIDE, ewWaitUntilTerminated, R);
  if not FileExists(Exe) then
    Exec('powershell.exe',
         '-NoProfile -Command "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri ''https://aka.ms/dotnet/9.0/windowsdesktop-runtime/windows-x64'' -OutFile ''''' + Exe + '''''"',
         '', SW_HIDE, ewWaitUntilTerminated, R);
  if FileExists(Exe) then
  begin
    if MsgBox('已下载 .NET 9 桌面运行时, 现在静默安装(约需1分钟)?', mbConfirmation, MB_YESNO) = IDYES then
      Exec(Exe, '/quiet /norestart', '', SW_HIDE, ewWaitUntilTerminated, Code);
  end
  else
    MsgBox('运行时下载失败, 请检查网络后重试安装。', mbError, MB_OK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  R: Integer;
  AppDir: string;
begin
  if CurStep = ssInstall then
  begin
    if not IsDotnet9DesktopInstalled then
    begin
      if MsgBox('检测到系统缺少 .NET 9 桌面运行时(程序运行必需)。'#13#10#13#10'是否现在联网下载并安装?(约30MB)',
                mbConfirmation, MB_YESNO) = IDYES then
        DownloadAndInstallDotnet
      else
        Abort;
    end;
    StopAgent;
  end;
  if CurStep = ssPostInstall then
  begin
    AppDir := ExpandConstant('{app}');
    if ConfigPage.Values[0] <> '' then
      RegWriteStringValue(HKEY_LOCAL_MACHINE, 'SOFTWARE\SchoolAgent', 'HardwareSN', ConfigPage.Values[0]);
    if ConfigPage.Values[1] <> '' then
      RegWriteStringValue(HKEY_LOCAL_MACHINE, 'SOFTWARE\SchoolAgent', 'RegToken', ConfigPage.Values[1]);
    // 开机自启(用户登录后以桌面会话运行, 保证摄像头/音频/弹窗可用)
    RegWriteStringValue(HKEY_LOCAL_MACHINE, 'SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'SchoolAgent', '"' + AppDir + '\school_agent.exe"');
    RegWriteStringValue(HKEY_CURRENT_USER, 'SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'SchoolAgent', '"' + AppDir + '\school_agent.exe"');
    // 守护任务: 每 5 分钟检查 agent 是否运行, 异常退出则自动拉起(wscript 隐藏窗口运行)
    Exec('schtasks.exe', '/create /tn "SchoolAgentWatchdog" /tr "\"wscript.exe "' + AppDir + '\watchdog.vbs\"" /sc minute /mo 5 /f',
         '', SW_HIDE, ewWaitUntilTerminated, R);
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  R: Integer;
begin
  if CurUninstallStep = usUninstall then
    StopAgent;
  if CurUninstallStep = usPostUninstall then
  begin
    Exec('schtasks.exe', '/delete /tn "SchoolAgentWatchdog" /f', '', SW_HIDE, ewWaitUntilTerminated, R);
    RegDeleteValue(HKEY_LOCAL_MACHINE, 'SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'SchoolAgent');
    RegDeleteValue(HKEY_CURRENT_USER, 'SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'SchoolAgent');
  end;
end;
