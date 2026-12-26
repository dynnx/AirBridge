; AirBridge installer (Inno Setup 6.3 or newer).  Built by scripts\build_release.py, which passes
;   /DAppVersion=2.2.0  /DSource=<dist\AirBridge>  /DOutput=<dist>
;
; For the current user only, so it never asks for administrator rights.  It uses the same folder and
; shortcuts as install.ps1 and therefore upgrades a 1.x installation in place.
; Settings and pairings live in %LOCALAPPDATA%\AirBridge and are not part of the installation.
;
; The app's updater runs it with /SILENT, and AirBridge starts again afterwards; /RELAUNCH=0 prevents that.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Source
  #define Source "..\dist\AirBridge"
#endif
#ifndef Output
  #define Output "..\dist"
#endif

[Setup]
AppId={{6E0D2B53-6C0B-4B0E-9C39-5B1D3A8F2C74}
AppName=AirBridge
AppVersion={#AppVersion}
AppVerName=AirBridge {#AppVersion}
AppPublisher=AirBridge contributors
AppPublisherURL=https://github.com/dynnx/AirBridge
AppSupportURL=https://github.com/dynnx/AirBridge/issues
AppUpdatesURL=https://github.com/dynnx/AirBridge/releases
VersionInfoVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\AirBridge
DisableDirPage=auto
; the folder of a 1.x installation is expected to exist
DirExistsWarning=no
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#Output}
OutputBaseFilename=AirBridge-{#AppVersion}-setup
SetupIconFile=..\assets\airbridge.ico
UninstallDisplayIcon={app}\AirBridge.exe
UninstallDisplayName=AirBridge
LicenseFile=..\LICENSE
WizardStyle=modern
Compression=lzma2/max
SolidCompression=yes
; StopAirBridge below closes the app first; this catches anything else that holds a file
CloseApplications=yes
RestartApplications=no

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut"
; only offered the first time: afterwards the app's own "Start with Windows" switch decides
Name: "autostart"; Description: "&Start AirBridge with Windows"; Flags: unchecked; Check: IsFirstInstall

[InstallDelete]
; files of the previous version that the new one may no longer have
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\docs"
Type: filesandordirs; Name: "{app}\licenses"

[Files]
Source: "{#Source}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\AirBridge"; Filename: "{app}\AirBridge.exe"; WorkingDir: "{app}"; Comment: "Show this PC's screen on an iPad or Apple TV"
Name: "{autodesktop}\AirBridge"; Filename: "{app}\AirBridge.exe"; WorkingDir: "{app}"; Comment: "Show this PC's screen on an iPad or Apple TV"; Tasks: desktopicon

[Registry]
; the same entry as the app's "Start with Windows"; removed in CurUninstallStepChanged
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "AirBridge"; ValueData: """{app}\AirBridge.exe"" --tray"; Tasks: autostart

[Run]
Filename: "{app}\AirBridge.exe"; Description: "Start AirBridge"; Flags: nowait postinstall skipifsilent
Filename: "{app}\AirBridge.exe"; Flags: nowait; Check: RelaunchWanted

[UninstallDelete]
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\docs"
Type: filesandordirs; Name: "{app}\licenses"

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';

function IsFirstInstall: Boolean;
begin
  Result := not FileExists(AddBackslash(WizardDirValue) + 'AirBridge.exe');
end;

function RelaunchWanted: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:RELAUNCH|1}') <> '0');
end;

{ Ends the AirBridge that runs from this folder, and its capture helper; other copies are left alone. }
procedure StopAirBridge(Folder: String);
var
  Code: Integer;
  Quoted: String;
begin
  Quoted := AddBackslash(Folder);
  StringChangeEx(Quoted, '''', '''''', True);
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -Command "Get-Process -Name AirBridge, airbridge-capture -ErrorAction SilentlyContinue | ' +
    'Where-Object { $_.Path -and $_.Path.StartsWith(''' + Quoted + ''', [StringComparison]::OrdinalIgnoreCase) } | ' +
    'Stop-Process -Force; Start-Sleep -Milliseconds 800"',
    '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopAirBridge(ExpandConstant('{app}'));
  Result := '';
end;

{ The rules the app adds (with permission) when an iPad or an older TV has to reach this PC. }
procedure RemoveFirewallRules;
var
  Code: Integer;
  Netsh: String;
begin
  Netsh := ExpandConstant('{sys}\netsh.exe');
  if not Exec(Netsh, 'advfirewall firewall show rule name="AirBridge"', '', SW_HIDE, ewWaitUntilTerminated, Code) then
    exit;
  if Code <> 0 then
    exit;
  if MsgBox('Also remove AirBridge''s Windows Firewall rule? Windows will ask for permission.',
            mbConfirmation, MB_YESNO) = IDYES then
    ShellExec('runas', Netsh, 'advfirewall firewall delete rule name=all program="' +
              ExpandConstant('{app}\AirBridge.exe') + '"', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Command: String;
begin
  if Step = usUninstall then
  begin
    StopAirBridge(ExpandConstant('{app}'));
    if RegQueryStringValue(HKCU, RunKey, 'AirBridge', Command) then
      if Pos(Lowercase(ExpandConstant('{app}\')), Lowercase(Command)) > 0 then
        RegDeleteValue(HKCU, RunKey, 'AirBridge');
    if not UninstallSilent then
      RemoveFirewallRules;
  end;
  { a silent uninstall always keeps the settings }
  if (Step = usPostUninstall) and not UninstallSilent then
    if DirExists(ExpandConstant('{localappdata}\AirBridge')) then
      if MsgBox('Also delete your AirBridge settings and pairings?' + #13#10#13#10 +
                'Choose No if you may install AirBridge again.',
                mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(ExpandConstant('{localappdata}\AirBridge'), True, True, True);
end;
