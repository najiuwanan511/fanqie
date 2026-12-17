"""Windows 桌面入口：Qt 窗口呈现本地界面，Firefox 独立处理番茄网页。"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from pathlib import Path

from app.storage import APP_DIR, RESOURCE_DIR, ensure_dirs
from app import update_install
from app.updater import DownloadCancelled, check_update, download_update
from app.version import VERSION

EDIT_MENU_LABELS = ("撤销", "重做", "剪切", "复制", "粘贴", "全选")
PAGE_MENU_LABELS = ("复制", "重新加载界面")


def _configure_runtime() -> None:
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    if getattr(sys, "frozen", False):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(RESOURCE_DIR / "pw-browsers")


def _check_firefox() -> dict:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="fanqie-firefox-check-") as tmp:
        with sync_playwright() as playwright:
            executable = Path(playwright.firefox.executable_path).resolve()
            if getattr(sys, "frozen", False) and not executable.is_relative_to(RESOURCE_DIR / "pw-browsers"):
                raise RuntimeError(f"Unexpected Firefox binary: {executable}")
            context = playwright.firefox.launch_persistent_context(tmp, headless=True)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("data:text/html,<title>firefox-ok</title>")
                return {"firefox": str(executable), "firefox_title": page.title()}
            finally:
                context.close()


def main(report_path: Path | None = None, update_result: Path | None = None) -> int:
    import uvicorn
    from PySide6.QtCore import QLibraryInfo, QLocale, QObject, QTimer, QTranslator, QUrl, Signal, qVersion
    from PySide6.QtGui import QIcon
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMenu, QMessageBox

    from app.update_progress import DownloadMeter
    from app.automator import automator
    from app.main import app as api, update_gate

    ensure_dirs()
    updates = APP_DIR / "updates"
    executable = Path(sys.executable).resolve()
    helper = update_install.helper_path(executable, RESOURCE_DIR)

    def installed_updater_available():
        if sys.platform != "win32" or not getattr(sys, "frozen", False) or not helper.is_file():
            return False
        try:
            return update_install.registered_install() == (executable, VERSION)
        except (OSError, ValueError):
            return False

    address = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    address.bind(("127.0.0.1", 0))
    address.listen()
    port = address.getsockname()[1]
    start_url = QUrl(f"http://127.0.0.1:{port}/")
    quit_requested = threading.Event()
    api.state.desktop_shutdown = quit_requested.set
    server = uvicorn.Server(uvicorn.Config(api, log_config=None, access_log=False, timeout_graceful_shutdown=2))
    QLocale.setDefault(QLocale("zh_CN"))
    ui = QApplication([sys.argv[0]])
    translators = []
    translation_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    for prefix in ("qtbase", "qtwebengine", "qtdeclarative"):
        translator = QTranslator(ui)
        if translator.load(f"{prefix}_zh_CN", translation_dir):
            ui.installTranslator(translator)
            translators.append(translator)
    ui.setApplicationName("番茄小说自动发布工具")
    icon = QIcon(str(RESOURCE_DIR / "app" / "assets" / "fanqie.ico"))
    ui.setWindowIcon(icon)
    window = QMainWindow()
    window.setWindowIcon(icon)
    window.setWindowTitle(f"{ui.applicationName()} {VERSION}")
    window.resize(1360, 860)
    class ChineseWebView(QWebEngineView):
        def contextMenuEvent(self, event):
            request = self.lastContextMenuRequest()
            editable = bool(request and request.isContentEditable())
            action = QWebEnginePage.WebAction
            if editable:
                entries = zip(EDIT_MENU_LABELS, (action.Undo, action.Redo, action.Cut, action.Copy, action.Paste, action.SelectAll))
            else:
                entries = zip(PAGE_MENU_LABELS, (action.Copy, action.Reload))
            menu = QMenu(self)
            for label, kind in entries:
                item = menu.addAction(label)
                item.setEnabled(self.page().action(kind).isEnabled())
                item.triggered.connect(lambda _checked=False, target=kind: self.page().triggerAction(target))
            menu.exec(event.globalPos())
            menu.deleteLater()
            event.accept()

    view = ChineseWebView(window)

    class LocalPage(QWebEnginePage):
        def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
            return not is_main_frame or (url.scheme(), url.host(), url.port()) == ("http", "127.0.0.1", port)

    profile = QWebEngineProfile(window)
    profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9")
    page = LocalPage(profile, view)
    view.setPage(page)
    window.setCentralWidget(view)
    window.statusBar().showMessage("正在启动本地服务…")
    meter = DownloadMeter(window.statusBar())
    window.statusBar().addPermanentWidget(meter, 1)
    meter.hide()
    update_menu = window.menuBar().addMenu("软件更新")
    check_action = update_menu.addAction(f"检查更新（当前 {VERSION}）")
    cancel_update = update_menu.addAction("取消等待安装")
    cancel_update.setEnabled(False)
    pending = None
    updater_process = None
    updater_deadline = 0.0
    handoff = None
    update_timer = QTimer(window)
    update_timer.setInterval(350)

    class UpdateEvents(QObject):
        finished = Signal(str, object, str)

    update_events = UpdateEvents(window)

    def update_work(phase, call, size=None):
        check_action.setEnabled(False)
        if size is not None:
            window.statusBar().clearMessage()
            meter.begin(size)
        else:
            window.statusBar().showMessage("正在检查 GitHub 发行版本…")

        def task():
            try:
                value = call() if size is None else call(progress=meter.record, cancel=meter.cancelled)
            except DownloadCancelled:
                update_events.finished.emit("cancelled", None, "")
            except Exception as exc:
                update_events.finished.emit(phase, None, str(exc))
            else:
                update_events.finished.emit(phase, value, "")
        threading.Thread(target=task, name="github-update", daemon=True).start()

    def update_finished(phase, result, error):
        nonlocal pending
        meter.finish()
        if phase == "cancelled" or (meter.cancelled.is_set() and (phase == "auto" or (phase == "download" and error))):
            check_action.setEnabled(True)
            window.statusBar().showMessage("已取消更新，未启动安装。", 8000)
            return
        if not error and phase == "auto":
            pending = result
            cancel_update.setEnabled(True)
            update_timer.start()
            try_handoff()
            return
        check_action.setEnabled(True)
        window.statusBar().clearMessage()
        if error:
            QMessageBox.warning(window, "软件更新", f"软件更新未完成：{error}")
        elif phase == "download":
            QMessageBox.information(window, "下载并校验完成", f"安装包已保存：\n{result}\n\n请停止任务并关闭本软件后，双击安装包完成升级。")
        elif result is None:
            QMessageBox.information(window, "软件更新", f"当前已是最新公开稳定版（{VERSION}）。")
        else:
            prompt = QMessageBox(window)
            prompt.setWindowTitle("发现新版本")
            prompt.setText(f"发现 {result.version}（约 {result.size // (1024 * 1024)} MB）。")
            if installed_updater_available():
                prompt.setInformativeText("立即更新会后台下载并校验，等当前任务结束后在原位置安装并重开。")
                install = prompt.addButton("立即更新", QMessageBox.ButtonRole.AcceptRole)
            else:
                prompt.setInformativeText("当前运行的是未登记的副本，可下载安装包。")
                install = None
            save = prompt.addButton("仅下载安装包", QMessageBox.ButtonRole.ActionRole)
            prompt.addButton(QMessageBox.StandardButton.Cancel)
            prompt.exec()
            selected = prompt.clickedButton()
            if install is not None and selected is install:
                update_work("auto", lambda **kw: (result, update_install.prepare_update(result, updates, **kw)), result.size)
            elif selected is save:
                path, _ = QFileDialog.getSaveFileName(window, "保存并校验安装包", str(Path.home() / "Downloads" / result.filename), "Windows 独立安装包 (*.exe)")
                if path:
                    update_work("download", lambda **kw: download_update(result, path, **kw), result.size)

    def clear_pending(message=""):
        nonlocal pending, updater_process
        pending = updater_process = None
        update_timer.stop()
        update_gate.release()
        cancel_update.setEnabled(False)
        check_action.setEnabled(True)
        window.statusBar().showMessage(message, 7000)

    def try_handoff():
        nonlocal updater_process, updater_deadline, handoff
        if pending is None:
            return
        release, job = pending
        if updater_process is None:
            if not update_gate.reserve(automator.update_busy):
                window.statusBar().showMessage("更新已下载并校验，等待发布、同步或登录任务结束…")
                return
            cancel_update.setEnabled(False)
            window.statusBar().showMessage("正在准备退出并安装更新…")
            try:
                updater_process = update_install.begin_handoff(job, release, executable, helper)
                updater_deadline = time.monotonic() + 45
            except Exception as exc:
                clear_pending()
                QMessageBox.warning(window, "软件更新", f"未开始安装：{exc}")
        else:
            rc = updater_process.poll()
            if rc is None and (job / "ack").is_file():
                update_timer.stop()
                handoff = job
                window.close()
            elif rc is not None or time.monotonic() > updater_deadline:
                failure = job / "handoff-error.txt"
                message = failure.read_text(encoding="utf-8") if failure.is_file() else "更新程序未完成交接，原程序仍在运行。"
                clear_pending()
                QMessageBox.warning(window, "软件更新", message)

    from PySide6.QtCore import Qt
    update_events.finished.connect(update_finished, Qt.ConnectionType.QueuedConnection)
    update_timer.timeout.connect(try_handoff)
    cancel_update.triggered.connect(lambda: clear_pending("已取消等待安装。"))
    check_action.triggered.connect(lambda: update_work("check", check_update))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    checks: dict = {"qt": qVersion(), "locale": QLocale().name(), "page_context_menu": PAGE_MENU_LABELS,
                    "edit_context_menu": EDIT_MENU_LABELS, "version": VERSION, "update_menu": check_action.text(), "ok": False}
    if report_path is not None:
        checks["update_worker_bundled"] = helper.is_file()
    result = 0
    err: list[str] = []

    def serve() -> None:
        try:
            server.run(sockets=[address])
        except BaseException:
            err.append(traceback.format_exc())

    worker = threading.Thread(target=serve, name="local-api", daemon=True)
    startup_timer = QTimer(window)
    startup_timer.setInterval(120)
    quit_timer = QTimer(window)
    quit_timer.setInterval(150)
    started = time.monotonic()

    def fail(message: str) -> None:
        nonlocal result
        checks["error"] = message
        result = 1
        if report_path is None:
            QMessageBox.critical(window, "启动失败", message)
        window.close()

    def load_when_ready() -> None:
        if err or time.monotonic() - started >= 25:
            startup_timer.stop()
            fail(err[0] if err else "本地服务启动超时。")
            return
        if server.started:
            startup_timer.stop()
            view.setUrl(start_url)

    def loaded(ok: bool) -> None:
        nonlocal update_result
        if not ok:
            fail("桌面界面未能加载本地服务。")
            return
        window.statusBar().clearMessage()
        if report_path is not None:
            page.runJavaScript("document.title", finish_check)
        elif update_result is not None:
            report_file, update_result = update_result, None
            try:
                result_path = report_file.resolve(strict=True)
                if not result_path.is_relative_to(updates.resolve()) or result_path.name != "result.json":
                    return
                outcome = json.loads(result_path.read_text(encoding="utf-8"))
                if outcome["state"] == "ok":
                    window.statusBar().showMessage(outcome["message"], 15000)
                else:
                    QMessageBox.warning(window, "软件更新未完成", f"{outcome['message']}\n更新记录：{result_path.parent}")
            except (OSError, ValueError, KeyError):
                pass

    def finish_check(title: str) -> None:
        nonlocal result
        checks["desktop_title"] = title
        try:
            if not title or "番茄小说" not in title:
                raise RuntimeError(f"Unexpected embedded window title: {title!r}")
            with opener.open(start_url.toString() + "api/health", timeout=3) as response:
                checks["health"] = json.load(response)
            meter.begin(1024)
            meter.record(512, 1024)
            meter.refresh()
            checks["download_meter"] = meter.percent.text()
            meter.stop.click()
            if checks["download_meter"] != "50.0%" or not meter.cancelled.is_set():
                raise RuntimeError("更新进度条或取消按钮自检失败")
            meter.finish()
            checks.update(_check_firefox())
            checks["ok"] = checks["health"] == {"ok": True} and checks["firefox_title"] == "firefox-ok"
            result = 0 if checks["ok"] else 1
        except Exception:
            checks["error"] = traceback.format_exc()
            result = 1
        window.close()

    startup_timer.timeout.connect(load_when_ready)
    quit_timer.timeout.connect(lambda: window.close() if quit_requested.is_set() else None)
    view.loadFinished.connect(loaded)
    worker.start()
    window.show()
    startup_timer.start()
    quit_timer.start()
    ui.exec()
    startup_timer.stop()
    quit_timer.stop()
    update_timer.stop()
    meter.cancelled.set()
    server.should_exit = True
    worker.join(timeout=5)
    address.close()
    if handoff is not None and not worker.is_alive():
        # The separate updater still waits for this actual process to exit.
        (handoff / "released").touch()
    if report_path is not None:
        report_path.write_text(json.dumps(checks, ensure_ascii=False), encoding="utf-8")
        if not checks["ok"]:
            result = 1
    return result


if __name__ == "__main__":
    _configure_runtime()
    report = Path(sys.argv[2]) if len(sys.argv) == 3 and sys.argv[1] == "--self-test" else None
    update_result = Path(sys.argv[2]) if len(sys.argv) == 3 and sys.argv[1] == "--update-result" else None
    desktop_lock = None
    try:
        if sys.platform == "win32":
            import ctypes
            # Setup/uninstall check this mutex; never close an active publishing window.
            ctypes.windll.kernel32.CreateMutexW.restype = ctypes.c_void_p
            desktop_mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "FanqiePublisher.Desktop.Running")
            desktop_lock = update_install.acquire_lock(APP_DIR / "desktop.lock")
            installation_lock = update_install.acquire_lock(APP_DIR / "installing.lock")
            if installation_lock is not None:
                installation_lock.close()
            if desktop_lock is None or installation_lock is None:
                if report is not None:
                    report.write_text(json.dumps({"ok": False, "error": "desktop in use"}), encoding="utf-8")
                else:
                    ctypes_message = "软件已打开或正在安装更新，请稍后再打开。"
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(None, ctypes_message, "番茄小说自动发布工具", 0x40)
                raise SystemExit(2)
        exit_code = main(report, update_result)
    except Exception:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        (APP_DIR / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        if report is not None:
            report.write_text(json.dumps({"ok": False, "error": traceback.format_exc()}), encoding="utf-8")
        else:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"启动失败。日志：{APP_DIR / 'startup_error.log'}", "番茄小说自动发布工具", 0x10)
        exit_code = 1
    finally:
        if desktop_lock is not None:
            desktop_lock.close()
    raise SystemExit(exit_code)
