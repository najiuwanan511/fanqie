"""Windows updater handoff. No install command is accepted from the local web UI."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from .updater import Release, download_update, version_parts, ASSET_LIMIT
from .version import VERSION


REG_KEY = r"Software\FanqiePublisher\DesktopSetup"
UPGRADE_CODE = "{B63F330C-E55C-46AF-AD58-925969E063A3}"
APP_EXE = "FanqiePublisher.exe"
HELPER_EXE = "FanqieUpdateWorker.exe"


def registered_install():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
        folder = winreg.QueryValueEx(key, "InstallDir")[0]
        version = winreg.QueryValueEx(key, "Version")[0]
    if not Path(folder).is_absolute():
        raise ValueError("安装目录登记无效。")
    return (Path(folder) / APP_EXE).resolve(strict=True), version


def acquire_lock(path):
    """Return an owned Windows file lock, or None if another process owns it."""
    import msvcrt
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    stream = Path(path).open("a+b")
    try:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        stream.close()
        return None
    return stream


def helper_path(executable, resources):
    adjacent = executable.parent / HELPER_EXE
    return adjacent if adjacent.is_file() else resources / HELPER_EXE


def prepare_update(release: Release, updates: Path, *, progress=None, cancel=None):
    updates.mkdir(parents=True, exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix="job-", dir=updates))
    try:
        download_update(release, job / release.filename, progress=progress, cancel=cancel)
    except Exception:
        try:
            job.rmdir()  # Only our empty job; do not touch older updates.
        except OSError:
            pass
        raise
    return job


def begin_handoff(job, release, executable, helper):
    executable = executable.resolve(strict=True)
    if registered_install() != (executable, VERSION):
        raise ValueError("当前程序与独立安装版登记的路径或版本不符。")
    request = {"pid": os.getpid(), "exe": str(executable), "old_version": VERSION,
               "version": release.version, "size": release.size, "sha256": release.digest}
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    # No component being replaced by Windows Installer may stay open in the updater process.
    standalone = job / HELPER_EXE
    shutil.copy2(helper, standalone)
    return subprocess.Popen([str(standalone), str(job)], cwd=job,
                            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                            creationflags=subprocess.CREATE_NO_WINDOW)


def _verify_package(path, size, digest):
    if type(size) is not int or not 0 < size <= ASSET_LIMIT or path.stat().st_size != size:
        raise ValueError("更新安装包大小与记录不符。")
    with path.open("rb") as source:
        if sha256_file(source) != digest:
            raise ValueError("更新安装包 SHA-256 与记录不符。")


def sha256_file(source):
    digest = sha256()
    while chunk := source.read(1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def _msi_properties(path):
    msi = ctypes.WinDLL("msi", use_last_error=True)
    db, view, record = wintypes.UINT(), wintypes.UINT(), wintypes.UINT()
    try:
        if msi.MsiOpenDatabaseW(str(path), None, ctypes.byref(db)):
            raise ValueError("Windows 无法读取更新安装包。")
        sql = "SELECT `Property`, `Value` FROM `Property`"
        if msi.MsiDatabaseOpenViewW(db, sql, ctypes.byref(view)) or msi.MsiViewExecute(view, 0):
            raise ValueError("Windows 无法读取安装包属性。")
        properties = {}
        while not msi.MsiViewFetch(view, ctypes.byref(record)):
            try:
                row = []
                for i in (1, 2):
                    value = ctypes.create_unicode_buffer(4096)
                    length = wintypes.DWORD(len(value))
                    if msi.MsiRecordGetStringW(record, i, value, ctypes.byref(length)):
                        break
                    row.append(value.value)
                if len(row) == 2:
                    properties[row[0]] = row[1]
            finally:
                msi.MsiCloseHandle(record)
                record.value = 0
        return properties
    finally:
        if view.value:
            msi.MsiCloseHandle(view)
        if db.value:
            msi.MsiCloseHandle(db)


def _open_parent(pid, executable):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00101000, False, pid)
    if not handle:
        raise OSError("无法确认正在运行的旧版进程。")
    text = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(text))
    if not kernel.QueryFullProcessImageNameW(handle, 0, text, ctypes.byref(size)) or Path(text.value).resolve() != executable:
        kernel.CloseHandle(handle)
        raise OSError("待退出的程序不是登记的桌面程序。")
    return kernel, handle


def _verify_setup_identity(path, expected):
    """Check PE identity in addition to the pinned GitHub asset size and digest."""
    lib = ctypes.WinDLL("version", use_last_error=True)
    name = str(path)
    size = lib.GetFileVersionInfoSizeW(name, None)
    if not 0 < size <= 1024 * 1024:
        raise ValueError("安装程序缺少版本信息。")
    buf = ctypes.create_string_buffer(size)
    if not lib.GetFileVersionInfoW(name, 0, size, buf):
        raise ValueError("安装程序版本读取失败。")

    def query(key):
        ptr, n = ctypes.c_void_p(), wintypes.UINT()
        if not lib.VerQueryValueW(buf, key, ctypes.byref(ptr), ctypes.byref(n)) or not n.value:
            raise ValueError("安装程序标识不完整。")
        return ptr, n.value

    trans, n = query(r"\VarFileInfo\Translation")
    if n < 4:
        raise ValueError("安装程序语言无效。")
    language, codepage = (ctypes.c_ushort * 2).from_address(trans.value)
    prefix = f"\\StringFileInfo\\{language:04x}{codepage:04x}\\"
    def value(key):
        ptr, length = query(prefix + key)
        return ctypes.wstring_at(ptr, length).rstrip("\0 ")
    if value("ProductName") != "FanqiePublisher.Desktop" or value("ProductVersion") != expected:
        raise ValueError("独立安装包的产品或版本不符。")


def setup_command(setup, folder, log):
    return [str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
            "/NOCLOSEAPPLICATIONS", "/RESTARTEXITCODE=3010", f"/DIR={folder}", f"/LOG={log}"]


def _run_setup(setup, folder, log):
    ctypes.windll.kernel32.SetDllDirectoryW(None)
    return subprocess.run(setup_command(setup, folder, log), executable=str(setup),
                          cwd=log.parent, check=False, creationflags=subprocess.CREATE_NO_WINDOW).returncode


def _system_msiexec():
    buf = ctypes.create_unicode_buffer(32768)
    if not ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf)):
        raise OSError("无法定位 Windows 安装程序。")
    return Path(buf.value) / "msiexec.exe"


def installer_command(msiexec, msi, install_dir, log):
    # Windows Installer parses the property value itself. Quoting the whole
    # PROPERTY=value argument via list2cmdline returns MSI error 1639.
    folder = str(install_dir)
    if '"' in folder:
        raise ValueError("安装路径中含有无效引号。")
    return (subprocess.list2cmdline([str(msiexec), "/i", str(msi), "/qn", "/norestart",
                                    "MSIRESTARTMANAGERCONTROL=Disable", "/l*v", str(log)])
            + f' INSTALLFOLDER="{folder}"')


def _run_installer(msi, folder, log):
    ctypes.windll.kernel32.SetDllDirectoryW(None)
    msiexec = _system_msiexec()
    return subprocess.run(installer_command(msiexec, msi, folder, log), executable=str(msiexec), check=False,
                          cwd=log.parent, creationflags=subprocess.CREATE_NO_WINDOW).returncode


def _msi_reported_security_warning(log):
    if log is None:
        return False
    marker = "Note: 1: 1926 2: 5 3:"
    try:
        with log.open("rb") as stream:
            stream.seek(max(0, log.stat().st_size - 2 * 1024 * 1024))
            tail = stream.read()
        return marker.encode("ascii") in tail or marker.encode("utf-16-le") in tail
    except OSError:
        return False


def _after_install(exe, expected, code, log=None):
    if code == 3010 or code == 1641:
        return "reboot", "Windows 安装程序提示需重启 Windows 才能完成升级。"
    if code == 1618:
        return "failed", "Windows 正在运行另一笔安装或卸载（1618）。请等它结束再更新，不要重复启动安装包。"
    warning = _msi_reported_security_warning(log)
    if code != 0:
        if code == 1926 or warning:
            return "failed", f"升级未完成（{code}）。安装日志记录到 Windows 回滚文件权限错误（1926／拒绝访问）；未自动重复安装。"
        return "failed", f"Windows 安装程序返回 {code}。"
    if registered_install() != (exe, expected):
        return "failed", "安装程序已退出，但未确认原位置已升级到目标版本。"
    suffix = " Windows 安装日志记录了回滚文件权限警告；已核对新版本和原路径。" if warning else ""
    return "ok", f"已更新到 {expected}。{suffix}"


def _notify(message, failed=True):
    ctypes.windll.user32.MessageBoxW(None, message, "番茄小说自动发布工具 · 软件更新", 0x10 if failed else 0x40)


def run_helper(job: Path):
    old_closed = False
    exe = None
    lock = None
    package = None
    state, message = "failed", "更新未运行。"
    try:
        request = json.loads((job / "request.json").read_text(encoding="utf-8"))
        exe = Path(request["exe"]).resolve(strict=True)
        old = request["old_version"]
        new = request["version"]
        if old != VERSION or version_parts(new) <= version_parts(old) or registered_install() != (exe, old):
            raise ValueError("登记的程序位置或更新版本不符。")
        lock = acquire_lock(job.parent.parent / "installing.lock")
        if lock is None:
            raise RuntimeError("另一项更新正在运行。")
        kernel, handle = _open_parent(request["pid"], exe)
        try:
            (job / "ack").touch()
            status = kernel.WaitForSingleObject(handle, 90000)
            if status != 0 or not (job / "released").is_file():
                return 2
            old_closed = True
        finally:
            kernel.CloseHandle(handle)
        if registered_install() != (exe, old):
            raise ValueError("准备阶段的安装位置或版本已发生变化。")
        log = job / "install.log"
        if version_parts(new) >= (1, 6, 21):
            package = job / f"FanqiePublisher-{new}-Windows-x64.exe"
            _verify_package(package, request["size"], request["sha256"])
            _verify_setup_identity(package, new)
            code = _run_setup(package, exe.parent, log)
            if code == 3010:
                state, message = "reboot", "需重启 Windows 完成更新，未自动重启。"
            elif code:
                state, message = "failed", f"独立安装未完成（{code}），请查看安装日志。"
            elif registered_install() != (exe, new):
                state, message = "failed", "未确认新版已安装在原目录，请检查安装日志。"
            else:
                state, message = "ok", f"已在原目录更新到 {new}。"
        else:  # pre-1.6.21 fixtures only; a current worker rejects downgrades above
            package = job / f"FanqiePublisher-{new}-Windows-x64.msi"
            _verify_package(package, request["size"], request["sha256"])
            properties = _msi_properties(package)
            if properties.get("UpgradeCode", "").upper() != UPGRADE_CODE or properties.get("ProductVersion") != new:
                raise ValueError("安装包的产品标识或版本不符。")
            code = _run_installer(package, exe.parent, log)
            state, message = _after_install(exe, new, code, log)
    except Exception as exc:
        state, message = "failed", str(exc)
    finally:
        if lock is not None:
            lock.close()

    if not old_closed:
        (job / "handoff-error.txt").write_text(message, encoding="utf-8")
        return 1
    report = job / "result.json"
    report.write_text(json.dumps({"state": state, "message": message}, ensure_ascii=False), encoding="utf-8")
    if state == "ok" and package is not None:
        try:
            package.unlink()
        except OSError:
            pass
    if state != "reboot" and exe and exe.is_file():
        try:
            subprocess.Popen([str(exe), "--update-result", str(report)], cwd=exe.parent,
                             env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
            return 0 if state == "ok" else 1
        except OSError as exc:
            message += f"\n重新打开软件失败：{exc}"
    _notify(f"{message}\n更新记录：{job}", failed=state != "reboot")
    return 0 if state == "reboot" else 1
