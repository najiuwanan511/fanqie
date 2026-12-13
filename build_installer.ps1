param(
    [string]$Wix = 'wix',
    [string]$BundleDir = (Join-Path $PSScriptRoot 'dist\FanqiePublisher'),
    [string]$OutputFile = (Join-Path $PSScriptRoot 'dist\FanqiePublisher-Windows-x64.msi')
)
$ErrorActionPreference = 'Stop'
$BundleDir = (Resolve-Path -LiteralPath $BundleDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $BundleDir 'FanqiePublisher.exe') -PathType Leaf)) {
    throw 'Run build_portable.ps1 to build the desktop bundle before packaging.'
}
$icon = Join-Path $PSScriptRoot 'app\assets\fanqie.ico'
$wxs = Join-Path $PSScriptRoot 'installer\FanqiePublisher.wxs'
$notice = Join-Path $PSScriptRoot 'installer\SetupNotice.rtf'
if ($Wix -match '[\\/]') { $Wix = (Resolve-Path -LiteralPath $Wix).Path }
$OutputFile = [IO.Path]::GetFullPath($OutputFile)
Push-Location $PSScriptRoot
try {
    & $Wix extension add WixToolset.UI.wixext/5.0.2
    if ($LASTEXITCODE -ne 0) { throw "WiX UI extension failed ($LASTEXITCODE)." }
    & $Wix build -arch x64 -culture zh-CN -ext WixToolset.UI.wixext -pdbtype none -d "BundleDir=$BundleDir" -d "AppIcon=$icon" -d "SetupNotice=$notice" -o $OutputFile $wxs
    if ($LASTEXITCODE -ne 0) { throw "WiX failed ($LASTEXITCODE)." }
} finally { Pop-Location }
