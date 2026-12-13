@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [提示] 尚未安装依赖，请先双击运行「1_一键安装依赖.bat」。
    echo.
    pause
    exit /b 1
)

call ".venv\Scripts\activate.bat"
python run.py
pause
