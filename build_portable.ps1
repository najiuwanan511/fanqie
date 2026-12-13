param(
    [string]$Python = 'py',
    [string]$WorkRoot = (Join-Path $PSScriptRoot '.desktop-build'),
    [string]$OutputDir = (Join-Path $PSScriptRoot 'dist')
)

$ErrorActionPreference = 'Stop'
$WorkRoot = [IO.Path]::GetFullPath($WorkRoot)
$OutputDir = [IO.Path]::GetFullPath($OutputDir)
$venv = Join-Path $WorkRoot '.build-venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$launcherArgs = @(if ($Python -eq 'py') { '-3.12' })
$checkPython = "import sys, platform; assert sys.version_info[:2] == (3, 12) and platform.machine().upper() == 'AMD64', 'Python 3.12 x64 is required for this build'"

function Invoke-Checked([string]$Exe, [string[]]$Arguments) {
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Exe $($Arguments -join ' ') failed ($LASTEXITCODE)."
    }
}

if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
    Invoke-Checked $Python ($launcherArgs + @('-c', $checkPython))
    Invoke-Checked $Python ($launcherArgs + @('-m', 'venv', $venv))
}
Invoke-Checked $venvPython @('-c', $checkPython)
Invoke-Checked $venvPython @('-m', 'pip', 'install', '-r', (Join-Path $PSScriptRoot 'requirements-build.lock.txt'))
Invoke-Checked $venvPython @('-m', 'pip', 'check')

$oldBrowserPath = $env:PLAYWRIGHT_BROWSERS_PATH
try {
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $WorkRoot '.build-browsers'
    Invoke-Checked $venvPython @('-m', 'playwright', 'install', 'firefox')
    Invoke-Checked $venvPython @('-m', 'PyInstaller', '--noconfirm', '--clean', '--distpath', $OutputDir,
        '--workpath', (Join-Path $WorkRoot '.build-work'), (Join-Path $PSScriptRoot 'build_exe.spec'))
} finally {
    $env:PLAYWRIGHT_BROWSERS_PATH = $oldBrowserPath
}
