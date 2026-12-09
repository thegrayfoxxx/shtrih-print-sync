; Inno Setup script for the per-user Windows x64 installer.
;
; Contract:
;   * installs only for the current Windows user (no administrator rights);
;   * installs into %LOCALAPPDATA%\Programs\ShtrihPrintSync;
;   * never touches %LOCALAPPDATA%\shtrih-print-sync (settings, history,
;     diagnostics and Windows Credential Manager entries belong to the app);
;   * does not force-close or restart a running application;
;   * does not install, replace or modify DrvLP / AddIn.DrvLP;
;   * creates a Start menu shortcut and an optional desktop shortcut.
;
; Build (from the repository root, after PyInstaller):
;   ISCC.exe /DAppVersion=<version> packaging\windows\ShtrihPrintSync.iss

#ifndef AppVersion
  #error Define AppVersion using /DAppVersion=X.Y.Z
#endif

#define ProjectRoot "..\.."
#define AppName "Shtrih Print Sync"
#define AppExeName "ShtrihPrintSync.exe"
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

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Comment: "{#AppName}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; Comment: "{#AppName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent unchecked

; Deliberately no [UninstallDelete] for the application data directory:
; {localappdata}\shtrih-print-sync is not owned by this installer and must
; survive upgrades and uninstalls. The uninstaller removes only files copied
; into {app} above.
