; Inno Setup script for the per-user Windows x64 installer.
;
; Contract:
;   * installs only for the current Windows user (no administrator rights);
;   * leaves application data and Windows Credential Manager entries untouched;
;   * never force-closes a running application;
;   * only the explicit /SHTRIHUPDATE=1 handoff waits for the old process and
;     restarts the app after a successful silent update; normal installs keep
;     the existing unchecked launch entry and are otherwise unchanged;
;   * does not install, replace or modify DrvLP / AddIn.DrvLP;
;   * creates a Start menu shortcut and an optional desktop shortcut;
;   * uses the same multi-size icon as the portable executable: the EXE
;     resource drives Explorer, the taskbar and shortcuts, while
;     SetupIconFile gives the installer and its uninstall entry the same mark.
;
; Build (from the repository root, after PyInstaller):
;   ISCC.exe /DAppVersion=<version> packaging\windows\ShtrihPrintSync.iss

#ifndef AppVersion
  #error Define AppVersion using /DAppVersion=X.Y.Z
#endif

#define ProjectRoot "..\.."
#define AppName "Shtrih Print Sync"
#define AppExeName "ShtrihPrintSync.exe"
; Relative to this script, so ISCC resolves it from the script's directory
; regardless of the current working directory or a /DPortableExe override.
#define AppIcon ProjectRoot + "\src\shtrih_print_sync\assets\icon.ico"
#ifndef PortableExe
  #define PortableExe ProjectRoot + "\dist\windows\" + AppExeName
#endif
#define Publisher "thegrayfoxxx"
#define ProjectUrl "https://github.com/thegrayfoxxx/shtrih-print-sync"

; Do not change AppId: it is the stable upgrade/uninstall identity.
#define AppId "{{3A901018-B28A-4C92-B32E-A11CF8589181}"

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
SetupIconFile={#AppIcon}
AppPublisher={#Publisher}
AppPublisherURL={#ProjectUrl}
AppSupportURL={#ProjectUrl}/issues
AppUpdatesURL={#ProjectUrl}/releases/latest
DefaultDirName={localappdata}\Programs\ShtrihPrintSync
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
DisableDirPage=no
UsePreviousAppDir=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
OutputDir=..\..\dist\installer
OutputBaseFilename=ShtrihPrintSync-Setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppName}
SetupLogging=yes
VersionInfoVersion={#AppVersion}
VersionInfoProductName={#AppName}
VersionInfoProductVersion={#AppVersion}
VersionInfoDescription={#AppName} installer
VersionInfoCompany={#Publisher}
; No license page: MIT is installed as LICENSE.txt, acceptance is not needed.
; No signing directives: sign only when a real trusted certificate is configured.
; No CloseApplications/RestartApplications: never force-close the running app.
CloseApplications=no
RestartApplications=no

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#PortableExe}"; DestDir: "{app}"; DestName: "{#AppExeName}"; Flags: ignoreversion
Source: "{#ProjectRoot}\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"; Flags: ignoreversion
Source: "{#ProjectRoot}\dist\installer\ShtrihPrintSync-ServiceManager.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
; IconFilename points at the installed EXE, whose embedded icon is the same
; multi-size icon.ico used by the installer, Explorer and the taskbar.
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Comment: "{#AppName}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Comment: "{#AppName}"; Tasks: desktopicon

[Run]
; Normal interactive install: unchanged and unchecked.
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent unchecked
; Self-update only: restart the app after a successful silent update. The
; normal entry above is skipped in silent mode, so this one is needed for the
; /SHTRIHUPDATE=1 handoff. It does not appear for a normal install.
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall runascurrentuser; Check: ShouldRestartAfterUpdate

[Code]
const
  UpdateWaitMilliseconds = 30000;
  UpdateSynchronize = $00100000;
  UpdateWaitObject0 = $00000000;
  UpdateErrorInvalidParameter = 87;

function OpenProcess(dwDesiredAccess: DWORD; bInheritHandle: BOOL; dwProcessId: DWORD): THandle;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(hHandle: THandle; dwMilliseconds: DWORD): DWORD;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(hObject: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';
function SetEnvironmentVariableW(lpName, lpValue: String): BOOL;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function IsUpdateInstall: Boolean;
begin
  Result := ExpandConstant('{param:SHTRIHUPDATE|0}') = '1';
end;

function NumericParam(const Name: String): DWORD;
var
  Value: String;
  I: Integer;
begin
  Result := 0;
  Value := ExpandConstant('{param:' + Name + '|0}');
  if (Value = '') or (Length(Value) > 10) then
    Exit;
  for I := 1 to Length(Value) do
    if (Value[I] < '0') or (Value[I] > '9') then
      Exit;
  Result := DWORD(StrToIntDef(Value, 0));
end;

function WaitForProcessExit(ProcessId: DWORD): Boolean;
var
  ProcessHandle: THandle;
  WaitResult: DWORD;
  ErrorCode: DWORD;
begin
  Result := True;
  if ProcessId = 0 then
    Exit;
  ProcessHandle := OpenProcess(UpdateSynchronize, False, ProcessId);
  if ProcessHandle = 0 then begin
    { DLLGetLastError is the Setup-safe way to read the last Win32 error. }
    ErrorCode := DWORD(DLLGetLastError);
    { No such process means it already exited, which is the normal fast path. }
    if ErrorCode = UpdateErrorInvalidParameter then begin
      Log('Update handoff: process ' + IntToStr(ProcessId) + ' already exited.');
      Exit;
    end;
    Log('Update handoff: cannot open process ' + IntToStr(ProcessId) +
      ' (error ' + IntToStr(ErrorCode) + ').');
    Result := False;
    Exit;
  end;
  WaitResult := WaitForSingleObject(ProcessHandle, UpdateWaitMilliseconds);
  Result := WaitResult = UpdateWaitObject0;
  if Result then
    Log('Update handoff: process ' + IntToStr(ProcessId) + ' exited.')
  else
    Log('Update handoff: process ' + IntToStr(ProcessId) +
      ' did not exit within ' + IntToStr(UpdateWaitMilliseconds) +
      ' ms (result ' + IntToStr(WaitResult) + ').');
  CloseHandle(ProcessHandle);
end;

function ServiceInstalled(): Boolean;
begin
  Result := RegKeyExists(HKLM64, 'SYSTEM\CurrentControlSet\Services\ShtrihPrintSyncAutomation');
end;

function InitializeUninstall(): Boolean;
begin
  Result := not ServiceInstalled();
  if not Result then
    SuppressibleMsgBox('Сначала удалите службу в разделе «Настройки → Обслуживание → Автовыгрузка».', mbError, MB_OK, IDOK);
end;

function UpdateWorker(): String;
var
  Code: Integer;
begin
  Result := '';
  if not ServiceInstalled() then Exit;
  ExtractTemporaryFile('ShtrihPrintSync-ServiceManager.exe');
  if not ShellExec('runas', ExpandConstant('{tmp}\ShtrihPrintSync-ServiceManager.exe'),
                   '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /ACTION=Update', '',
                   SW_HIDE, ewWaitUntilTerminated, Code) or (Code <> 0) then
    Result := 'Служба не обновлена. Проверьте права администратора и повторите установку.';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ChildProcessId, ParentProcessId: DWORD;
begin
  Result := '';
  NeedsRestart := False;
  { Keep every wait and restart decision outside the normal install path. }
  if not IsUpdateInstall then begin
    Result := UpdateWorker();
    Exit;
  end;

  ChildProcessId := NumericParam('UPDATEPID');
  ParentProcessId := NumericParam('UPDATEPARENTPID');
  Log('Update handoff: waiting for process ' + IntToStr(ChildProcessId) +
    ' and parent ' + IntToStr(ParentProcessId) + '.');

  if ChildProcessId = 0 then begin
    Result := 'Self-update cannot continue: the application process id is missing.';
    Exit;
  end;
  { Wait for the real PyInstaller child first; its onefile parent exits after it. }
  if not WaitForProcessExit(ChildProcessId) then begin
    Result := 'Self-update cannot continue: the application is still running. Close it and retry.';
    Exit;
  end;
  if not WaitForProcessExit(ParentProcessId) then begin
    Result := 'Self-update cannot continue: the application launcher is still running. Close it and retry.';
    Exit;
  end;
  { Setup can inherit the old onefile environment. Force the restarted
    application to unpack again instead of loading from the deleted directory. }
  if not SetEnvironmentVariableW('PYINSTALLER_RESET_ENVIRONMENT', '1') then
    Result := 'Self-update cannot continue: failed to prepare the application restart.'
  else
    Result := UpdateWorker();
end;

function ShouldRestartAfterUpdate: Boolean;
begin
  Result := IsUpdateInstall;
end;

// Deliberately no [UninstallDelete] for the application data directory:
// The application data directory is not owned by this installer and must
// survive upgrades and uninstalls. The uninstaller removes only files copied
// into {app} above.
