#define AppTitle "番茄小说自动发布工具（独立版）"
#define ExeName "FanqiePublisher.exe"
#define NewKey "Software\FanqiePublisher\DesktopSetup"

[Setup]
AppId=FanqiePublisher.Desktop
AppName={#AppTitle}
AppVersion={#ProductVersion}
AppPublisher=Fanqie Publisher
VersionInfoCompany=Fanqie Publisher
VersionInfoProductName=FanqiePublisher.Desktop
VersionInfoProductVersion={#ProductVersion}.0
VersionInfoProductTextVersion={#ProductVersion}
VersionInfoVersion={#ProductVersion}.0
VersionInfoDescription={#AppTitle}
DefaultDirName={code:DefaultPath}
DisableDirPage=no
UsePreviousAppDir=yes
DisableProgramGroupPage=yes
DisableWelcomePage=no
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile=..\app\assets\fanqie.ico
UninstallDisplayIcon={app}\{#ExeName}
UninstallDisplayName={#AppTitle}
AppMutex=FanqiePublisher.Desktop.Running
SetupMutex=FanqiePublisher.Desktop.Setup
CloseApplications=no
RestartApplications=no
AllowRootDirectory=no
AllowUNCPath=no
OutputBaseFilename=FanqiePublisher-{#ProductVersion}-Windows-x64
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=no
SetupLogging=yes
ChangesAssociations=no

[Languages]
Name: "zh"; MessagesFile: "{#LangFile}"

[Messages]
WelcomeLabel1=安装番茄小说自动发布工具 · {#ProductVersion}
WelcomeLabel2=保留原有书籍、进度和设置。%n%n从 MSI 版切换时，请选择单独的安装目录，不需要卸载旧版。后续更新会沿用独立版目录。%n%n启动独立版前请先退出旧版。
FinishedLabel=安装完成。请退出旧版，再从桌面或开始菜单打开「{#AppTitle}」。
FinishedLabelNoIcons=安装完成。请退出旧版，再从所选目录运行 FanqiePublisher.exe。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "快捷方式"
[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
[Icons]
Name: "{userprograms}\{#AppTitle}"; Filename: "{app}\{#ExeName}"; WorkingDir: "{app}"
Name: "{userdesktop}\{#AppTitle}"; Filename: "{app}\{#ExeName}"; WorkingDir: "{app}"; Tasks: desktopicon
[Registry]
Root: HKCU; Subkey: "{#NewKey}"; ValueType: string; ValueName: "InstallDir"; ValueData: "{app}"; Flags: uninsdeletevalue uninsdeletekeyifempty
Root: HKCU; Subkey: "{#NewKey}"; ValueType: string; ValueName: "Version"; ValueData: "{#ProductVersion}"; Flags: uninsdeletevalue uninsdeletekeyifempty
[Code]
function LegacyPath: String;
begin
  if not RegQueryStringValue(HKCU, 'Software\FanqiePublisher\Installer', 'InstallDir', Result) then
    Result := '';
  Result := RemoveBackslashUnlessRoot(Result);
end;

function DefaultPath(Param: String): String;
var Prev: String;
begin
  Prev := LegacyPath;
  if (Length(Prev) > 3) and FileExists(AddBackslash(Prev) + '{#ExeName}') then
    Result := Prev + '（独立版）'
  else
    Result := ExpandConstant('{localappdata}\Programs\FanqiePublisherDesktop');
end;

function IsInside(Dir, Parent: String): Boolean;
begin
  Result := (Parent <> '') and (Pos(Lowercase(AddBackslash(Parent)), Lowercase(AddBackslash(Dir))) = 1);
end;

function HasEntries(Dir: String): Boolean;
var F: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Dir) + '*', F) then
    try
      repeat
        if (F.Name <> '.') and (F.Name <> '..') then begin
          Result := True;
          Break;
        end;
      until not FindNext(F);
    finally
      FindClose(F);
    end;
end;

function ValidatePath: String;
var Dest, Installed, Current, DataDir: String;
    OldNumber, NewNumber: Int64;
begin
  Result := '';
  Dest := RemoveBackslashUnlessRoot(ExpandFileName(WizardDirValue));
  DataDir := ExpandConstant('{localappdata}\FanqiePublisher');
  if IsInside(Dest, LegacyPath) or IsInside(Dest, DataDir) then begin
    Result := '请使用独立目录，不要选择原 MSI 安装目录或用户数据目录。';
    Exit;
  end;
  if RegQueryStringValue(HKCU, '{#NewKey}', 'InstallDir', Installed) then begin
    if CompareText(Dest, RemoveBackslashUnlessRoot(Installed)) <> 0 then
      Result := '独立版已安装，请使用原目录：' + Installed
    else if RegQueryStringValue(HKCU, '{#NewKey}', 'Version', Current) and
            StrToVersion(Current, OldNumber) and StrToVersion('{#ProductVersion}', NewNumber) and
            (ComparePackedVersion(OldNumber, NewNumber) > 0) then
      Result := '当前已安装更新的独立版。';
  end else if DirExists(Dest) and HasEntries(Dest) then
    Result := '为保护已有文件，请选择空目录或新建文件夹。';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var Err: String;
begin
  Result := True;
  if (CurPageID = wpSelectDir) and not WizardSilent then begin
    Err := ValidatePath;
    Result := Err = '';
    if not Result then MsgBox(Err, mbError, MB_OK);
  end;
end;

var
  BackupReady: Boolean;
  OldVersion, PreviousDir, BackupDir: String;

{ Inno rolls back newly created files but may leave replacements in place.
  Only copy application payload, never the user's data or an MSI folder. }
function CopyPayload(FromPath, ToPath: String): Boolean;
var F: TFindRec;
begin
  Result := False;
  if DirExists(FromPath) then begin
    if not ForceDirectories(ToPath) then Exit;
    if not FindFirst(AddBackslash(FromPath) + '*', F) then Exit;
    try
      repeat
        if (F.Name <> '.') and (F.Name <> '..') then begin
          if (F.Attributes and $400) <> 0 then Exit;
          if not CopyPayload(AddBackslash(FromPath) + F.Name,
                             AddBackslash(ToPath) + F.Name) then Exit;
        end;
      until not FindNext(F);
    finally
      FindClose(F);
    end;
    Result := True;
  end else
    Result := CopyFile(FromPath, ToPath, False);
end;

function SavePrevious: Boolean;
var F: TFindRec;
begin
  Result := False;
  if not ForceDirectories(BackupDir) then Exit;
  if not FindFirst(AddBackslash(PreviousDir) + '*', F) then Exit;
  try
    repeat
      if (CompareText(F.Name, '{#ExeName}') = 0) or
         (CompareText(F.Name, 'FanqieUpdateWorker.exe') = 0) or
         (CompareText(F.Name, '_internal') = 0) then begin
        if (F.Attributes and $400) <> 0 then Exit;
        if not CopyPayload(AddBackslash(PreviousDir) + F.Name,
                           AddBackslash(BackupDir) + F.Name) then Exit;
      end;
    until not FindNext(F);
  finally
    FindClose(F);
  end;
  Result := FileExists(AddBackslash(BackupDir) + '{#ExeName}');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := ValidatePath;
  Log('安装路径核对：' + WizardDirValue + ' ' + Result);
  if Result <> '' then Exit;
  if RegQueryStringValue(HKCU, '{#NewKey}', 'InstallDir', PreviousDir) and
     FileExists(AddBackslash(PreviousDir) + '{#ExeName}') then begin
    BackupDir := ExpandConstant('{tmp}\previous-version');
    if not RegQueryStringValue(HKCU, '{#NewKey}', 'Version', OldVersion) or
       not SavePrevious then begin
      Result := '未能备份原版，请检查临时目录空间及文件权限。尚未安装。';
      Exit;
    end;
    BackupReady := True;
    Log('原程序备份完成。');
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then BackupReady := False;
end;

procedure DeinitializeSetup;
begin
  if not BackupReady then Exit;
  Log('正在恢复升级前的程序文件。');
  if CopyPayload(BackupDir, PreviousDir) and
     RegWriteStringValue(HKCU, '{#NewKey}', 'InstallDir', PreviousDir) and
     RegWriteStringValue(HKCU, '{#NewKey}', 'Version', OldVersion) then
    Log('已恢复原程序和版本登记。')
  else
    Log('恢复未完成，请重新安装原版本。');
end;
