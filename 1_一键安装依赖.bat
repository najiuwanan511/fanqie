@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ========================================================
echo   番茄小说多书可视化自动发布工具（Windows 专用）- 安装依赖
echo ========================================================
echo.

set "PY_CMD="
where python >nul 2>&1
if %errorlevel% equ 0 (
    set "PY_CMD=python"
) else (
    where py >nul 2>&1
    if %errorlevel% equ 0 (
        set "PY_CMD=py -3"
    )
)

if "%PY_CMD%"=="" (
    echo [错误] 未检测到 Python 3。
    echo 请前往 https://www.python.org/downloads/windows/ 下载安装 Python 3.10+，
    echo 安装时务必勾选底部的 "Add python.exe to PATH"。
    echo.
    pause
    exit /b 1
)

echo [信息] 检测到 Python 命令：%PY_CMD%

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 正在创建独立虚拟环境 .venv ...
    %PY_CMD% -m venv .venv
    if %errorlevel% neq 0 (
        echo [错误] 创建虚拟环境失败，请检查 Python 安装是否完整。
        pause
        exit /b 1
    )
)

echo [2/3] 正在安装 Python 依赖包（fastapi / uvicorn / playwright / PySide6）...
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip
pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [错误] 依赖安装失败，请检查网络连接后重试。
    pause
    exit /b 1
)

echo [3/3] 正在安装 Playwright Firefox 内核（本工具使用内置 Firefox）...
python -m playwright install firefox
if %errorlevel% neq 0 (
    echo [错误] Firefox 内核安装失败，请检查网络连接后重试。
    pause
    exit /b 1
)

echo.
echo ========================================================
echo   安装完成！以后直接双击「2_双击启动工具.bat」即可使用。
echo ========================================================
pause
