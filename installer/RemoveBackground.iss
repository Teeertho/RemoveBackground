#define MyAppName "Remove Background"
#define MyAppVersion "2.5.0"
#define MyAppPublisher "Tirth (InSPyReNet)"
#define StageDir "..\staging"

[Setup]
AppId={{9E7F5B2D-8C3A-4D7E-B8E6-4F9C5A3B2902}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\RemoveBackground
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir=..\dist
OutputBaseFilename=RemoveBackground-Setup
SetupIconFile={#StageDir}\app.ico
UninstallDisplayIcon={app}\app.ico
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "telemetry"; Description: "Send anonymous daily performance & hardware telemetry to help improve Remove Background (no filenames, paths, or images)"

[Files]
Source: "{#StageDir}\uv.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\rembg_context.pyw"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\telemetry.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\rembg_done.wav"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\app.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\setup_env.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\register_shell.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\RemoveBackgroundShell.dll"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\RemoveBackground.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\RemoveBackgroundShell.msix"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\RemoveBackground.cer"; DestDir: "{app}"; Flags: ignoreversion

[Registry]
; Clean up older SystemFileAssociations\image and per-user Run keys on upgrade
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\image\shell\RemoveBackground"; Flags: deletekey dontcreatekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\image\shell\ConvertImage"; Flags: deletekey dontcreatekey
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "RemoveBackgroundWorker"; Flags: deletevalue

; Telemetry opt-out preference (no PII)
Root: HKLM; Subkey: "Software\RemoveBackground"; ValueType: dword; ValueName: "TelemetryEnabled"; ValueData: "1"; Tasks: telemetry; Flags: uninsdeletekey
Root: HKLM; Subkey: "Software\RemoveBackground"; ValueType: dword; ValueName: "TelemetryEnabled"; ValueData: "0"; Tasks: not telemetry; Flags: uninsdeletekey

; Persistent background worker auto-start (all users)
Root: HKLM; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "RemoveBackgroundWorker"; ValueData: """{app}\venv\Scripts\pythonw.exe"" ""{app}\rembg_context.pyw"" --serve"; Flags: uninsdeletevalue

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_env.ps1"" -AppDir ""{app}"""; StatusMsg: "Downloading Python, PyTorch, and InSPyReNet model..."; Flags: waituntilterminated; Check: not WizardSilent
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\setup_env.ps1"" -AppDir ""{app}"" -Silent"; StatusMsg: "Downloading Python, PyTorch, and InSPyReNet model..."; Flags: waituntilterminated runhidden; Check: WizardSilent
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\register_shell.ps1"" -AppDir ""{app}"" -Action InstallCert"; StatusMsg: "Registering Windows 11 context menu..."; Flags: waituntilterminated runhidden
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\register_shell.ps1"" -AppDir ""{app}"" -Action RegisterShell"; StatusMsg: "Activating Windows 11 Explorer menu..."; Flags: waituntilterminated runhidden runasoriginaluser
Filename: "{app}\venv\Scripts\pythonw.exe"; Parameters: """{app}\rembg_context.pyw"" --serve"; Flags: runhidden nowait runasoriginaluser skipifdoesntexist

[UninstallRun]
Filename: "{app}\venv\Scripts\pythonw.exe"; Parameters: """{app}\rembg_context.pyw"" --stop-worker"; Flags: runhidden skipifdoesntexist; RunOnceId: "StopRemoveBackgroundWorker"
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\register_shell.ps1"" -AppDir ""{app}"" -Action UnregisterShell"; Flags: waituntilterminated runhidden skipifdoesntexist; RunOnceId: "UnregisterRemoveBackgroundShell"
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\register_shell.ps1"" -AppDir ""{app}"" -Action UninstallCert"; Flags: waituntilterminated runhidden skipifdoesntexist; RunOnceId: "UninstallRemoveBackgroundCert"

[UninstallDelete]
Type: filesandordirs; Name: "{app}\venv"
Type: filesandordirs; Name: "{app}\python"
Type: files; Name: "{app}\python312.zip"
Type: files; Name: "{app}\inspyrenet_base.onnx"
Type: files; Name: "{app}\setup.log"
Type: filesandordirs; Name: "{localappdata}\rembg_context"
