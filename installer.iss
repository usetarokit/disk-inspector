; Inno Setup 6 script for TaroKit Disk Inspector
; IMPORTANT: Never change AppId so version upgrades cleanly replace previous versions
; while preserving user data in %LOCALAPPDATA%\TaroKit\DiskInspector.

#ifndef AppVersion
  #define AppVersion "0.3.1"
#endif

#ifndef BundleDir
  #define BundleDir "dist\TaroKitDiskInspector"
#endif

#define AppName "TaroKit Disk Inspector"
#define AppPublisher "TaroKit"
#define AppURL "https://tarokit.com/"
#define AppExeName "TaroKitDiskInspector.exe"

[Setup]
AppId={{8E7B4F2A-6C3D-4F1E-9A5B-2D8C1E7F4A90}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
AppPublisherURL={#AppURL}
AppSupportURL={#AppURL}
AppUpdatesURL={#AppURL}
DefaultDirName={autopf}\TaroKit Disk Inspector
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=release
OutputBaseFilename=TaroKit-DiskInspector-Setup-{#AppVersion}
SetupIconFile=assets\disk-inspector.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no
ShowLanguageDialog=yes

[Languages]
Name: "zhtw"; MessagesFile: "installer-langs\ChineseTraditional.isl"
Name: "zhhk"; MessagesFile: "installer-langs\ChineseHongKong.isl"
Name: "zhcn"; MessagesFile: "installer-langs\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "japanese"; MessagesFile: "compiler:Languages\Japanese.isl"
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "spanish"; MessagesFile: "compiler:Languages\Spanish.isl"
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
