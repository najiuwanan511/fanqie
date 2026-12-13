# -*- mode: python ; coding: utf-8 -*-
# Windows 桌面目录构建：Qt WebEngine、Python、Playwright 与 Firefox。

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, copy_metadata

root = Path(SPECPATH)
browser_setting = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
if not browser_setting or browser_setting == '0':
    raise SystemExit('Use build_portable.ps1 to stage the bundled Firefox browser.')
browser_root = Path(browser_setting).resolve()
browser_groups = []
for pattern in ('firefox-*', 'ffmpeg-*'):
    groups = [p for p in browser_root.glob(pattern) if p.is_dir() and (p / 'INSTALLATION_COMPLETE').is_file()]
    if len(groups) != 1:
        raise SystemExit(f'Expected one complete {pattern} under {browser_root}; found {len(groups)}.')
    browser_groups.append(groups[0])
if not (browser_groups[0] / 'firefox' / 'firefox.exe').is_file():
    raise SystemExit('Packaged Windows Firefox files are incomplete.')

datas = [
    (str(root / 'app' / 'static'), 'app/static'),
    (str(root / 'app' / 'assets' / 'fanqie.ico'), 'app/assets'),
    (str(root / 'config' / 'selectors.json'), 'config'),
]
datas += [(str(group), f'pw-browsers/{group.name}') for group in browser_groups]
for package in ('playwright', 'fastapi', 'uvicorn', 'python-multipart', 'PySide6', 'PySide6-Addons', 'PySide6-Essentials', 'shiboken6'):
    datas += copy_metadata(package, recursive=True)
binaries = []
hiddenimports = [
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "python_multipart",
    "tkinter",
    "tkinter.filedialog",
    "tkinter.messagebox",
]

for pkg in ("playwright", "fastapi", "starlette", "pydantic"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

a = Analysis(
    [str(root / 'run.py')],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FanqiePublisher",
    icon=str(root / 'app' / 'assets' / 'fanqie.ico'),
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,  # 无黑框独立桌面窗口模式
)
worker_analysis = Analysis(
    [str(root / 'update_worker.py')],
    pathex=[str(root)],
    excludes=['PySide6', 'playwright', 'fastapi', 'uvicorn'],
    noarchive=False,
)
worker = EXE(
    PYZ(worker_analysis.pure),
    worker_analysis.scripts,
    worker_analysis.binaries,
    worker_analysis.datas,
    name="FanqieUpdateWorker",
    console=False,
    upx=False,
)
bundle = COLLECT(exe, worker, a.binaries, a.datas, strip=False, upx=False, name='FanqiePublisher')
