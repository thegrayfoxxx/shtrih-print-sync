#ifndef AppVersion
  #error AppVersion required
#endif
[Setup]
AppName=Shtrih Print Sync — служба автовыгрузки
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
SetupIconFile=..\..\src\shtrih_print_sync\assets\icon.ico
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CreateAppDir=no
Uninstallable=no
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
CloseApplications=no
RestartApplications=no
OutputDir=..\..\dist\installer
OutputBaseFilename=ShtrihPrintSync-ServiceManager
SolidCompression=yes

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Files]
Source: "automation.ps1"; DestDir: "{tmp}"; Flags: deleteafterinstall
Source: "..\..\dist\automation\ShtrihPrintSyncAutomation\*"; DestDir: "{tmp}\ShtrihPrintSyncAutomation"; Flags: recursesubdirs createallsubdirs deleteafterinstall

[Code]
var
  Action: String;
  Failed: Boolean;

function SetEnvironmentVariableW(lpName, lpValue: String): BOOL;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function InitializeSetup(): Boolean;
begin
  Action := ExpandConstant('{param:ACTION|}');
  Result := (Action = 'Install') or (Action = 'Update') or (Action = 'Start') or
            (Action = 'Stop') or (Action = 'Remove');
  if Result then
    Result := SetEnvironmentVariableW('SHTRIH_OWNER_SID', ExpandConstant('{param:OWNER|}'));
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Code: Integer;
begin
  if CurStep <> ssPostInstall then Exit;
  Failed := True;
  if Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
          '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{tmp}\automation.ps1') +
          '" -Action ' + Action, ExpandConstant('{tmp}'), SW_HIDE, ewWaitUntilTerminated, Code) then
    Failed := Code <> 0;
end;

function GetCustomSetupExitCode(): Integer;
begin
  if Failed then Result := 20 else Result := 0;
end;
