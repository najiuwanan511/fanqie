@echo off
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_portable.ps1"
if errorlevel 1 (
    echo Build failed. See the output above.
    pause
    exit /b 1
)
explorer "%~dp0dist"
