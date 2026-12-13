@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ========================================================
echo   番茄小说自动发布工具 - 一键清理刚才安装的依赖与缓存
echo ========================================================
echo.
echo 将检查并清理以下内容：
echo   1. 本目录下的虚拟环境 .venv（包含刚才安装的 fastapi / uvicorn / playwright / pyinstaller 等全部依赖）
echo   2. 本目录下的打包临时目录 build 与 __pycache__
echo   3. 可选：Playwright 下载的 Chromium 浏览器缓存（%LOCALAPPDATA%\ms-playwright）
echo.
echo 注意：不会卸载你电脑原有的 Python，也不会删除你的小说稿件。
echo.
set /p CONFIRM="确认开始清理本目录下的 .venv 与编译缓存吗？(Y/N): "
if /i not "%CONFIRM%"=="Y" (
    echo 已取消清理。
    pause
    exit /b 0
)

echo.
if exist ".venv" (
    echo [正在删除] .venv 虚拟环境...
    rmdir /s /q ".venv"
    echo [完成] 已删除 .venv
) else (
    echo [跳过] 未找到 .venv 目录
)

if exist "build" (
    echo [正在删除] build 打包临时目录...
    rmdir /s /q "build"
    echo [完成] 已删除 build
)

for /d /r . %%d in (__pycache__) do (
    if exist "%%d" rmdir /s /q "%%d"
)
echo [完成] 已清理 __pycache__ 缓存

echo.
set /p DEL_PW="是否同时删除 Playwright 下载的 Chromium 浏览器内核缓存 (%LOCALAPPDATA%\ms-playwright)？(Y/N): "
if /i "%DEL_PW%"=="Y" (
    if exist "%LOCALAPPDATA%\ms-playwright" (
        echo [正在删除] %LOCALAPPDATA%\ms-playwright ...
        rmdir /s /q "%LOCALAPPDATA%\ms-playwright"
        echo [完成] 已删除 Playwright Chromium 缓存
    ) else (
        echo [跳过] 未找到 %LOCALAPPDATA%\ms-playwright
    )
)

echo.
set /p DEL_PIP="是否顺便清空 pip 下载缓存 (%LOCALAPPDATA%\pip\cache)？(Y/N): "
if /i "%DEL_PIP%"=="Y" (
    if exist "%LOCALAPPDATA%\pip\cache" (
        rmdir /s /q "%LOCALAPPDATA%\pip\cache"
        echo [完成] 已清空 pip 下载缓存
    ) else (
        echo [跳过] 未找到 pip 缓存目录
    )
)

echo.
echo ========================================================
echo   清理完成！dist 目录中的成品 .exe 已保留（如需删除可手动删）。
echo ========================================================
pause
