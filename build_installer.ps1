param(
    [string]$Iscc = 'ISCC.exe',
    [string]$BundleDir = (Join-Path $PSScriptRoot 'dist\FanqiePublisher'),
    [string]$OutputDir = (Join-Path $PSScriptRoot 'dist'),
    [string]$LangFile = ''
)
$ErrorActionPreference = 'Stop'
$BundleDir = (Resolve-Path -LiteralPath $BundleDir).Path
$OutputDir = [IO.Path]::GetFullPath($OutputDir)
[IO.Directory]::CreateDirectory($OutputDir) | Out-Null
foreach ($file in @('FanqiePublisher.exe','FanqieUpdateWorker.exe','_internal\app\static\index.html')) {
    if (-not (Test-Path -LiteralPath (Join-Path $BundleDir $file) -PathType Leaf)) { throw "Incomplete bundle: $file" }
}
if (-not $LangFile) {
    $LangFile = Join-Path $OutputDir 'ChineseSimplified.isl'
    Invoke-WebRequest -UseBasicParsing 'https://raw.githubusercontent.com/jrsoftware/issrc/is-6_7_4/Files/Languages/Unofficial/ChineseSimplified.isl' -OutFile $LangFile
}
$LangFile = (Resolve-Path -LiteralPath $LangFile).Path
if ((Get-FileHash $LangFile).Hash -ne '7D544B9BB1D142CFA11F2E5D3CC8ABE2E55F8E066C5124E3772675AA236E1278') { throw 'Unexpected language file hash' }
$version = [regex]::Match((Get-Content "$PSScriptRoot\app\version.py" -Raw), 'VERSION\s*=\s*"(\d+\.\d+\.\d+)"').Groups[1].Value
if (-not $version) {throw 'Missing version'}
& $Iscc /Qp "/DProductVersion=$version" "/DBundleDir=$BundleDir" "/DLangFile=$LangFile" "/O$OutputDir" "$PSScriptRoot\installer\FanqiePublisher.iss"
if ($LASTEXITCODE -ne 0) { throw "ISCC failed ($LASTEXITCODE)" }
$f = Get-Item "$OutputDir\FanqiePublisher-$version-Windows-x64.exe"
if ($f.VersionInfo.ProductName.TrimEnd() -ne 'FanqiePublisher.Desktop' -or $f.VersionInfo.ProductVersion.TrimEnd() -ne $version) {throw 'Incorrect installer identity'}
$f.FullName
