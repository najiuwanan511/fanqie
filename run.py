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
from app.updater import check_update, download_update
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


def main(report_path: Path | None = None) -> int:
    import uvicorn
    from PySide6.QtCore import QLibraryInfo, QLocale, QObject, QTimer, QTranslator, QUrl, Signal, qVersion
    from PySide6.QtGui import QIcon
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
    from PySide6.QtWebEngineWidgets import QWebEngineView
    from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMenu, QMessageBox

    from app.main import app as api

    ensure_dirs()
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
    update_menu = window.menuBar().addMenu("软件更新")
    check_action = update_menu.addAction(f"检查更新（当前 {VERSION}）")

    class UpdateEvents(QObject):
        finished = Signal(str, object, str)

    update_events = UpdateEvents(window)

    def update_work(phase, call):
        check_action.setEnabled(False)
        window.statusBar().showMessage("正在检查 GitHub 发行版本…" if phase == "check" else "正在下载安装包并核验 SHA-256…")

        def task():
            try:
                value = call()
            except Exception as exc:
                update_events.finished.emit(phase, None, str(exc))
            else:
                update_events.finished.emit(phase, value, "")
        threading.Thread(target=task, name="github-update", daemon=True).start()

    def update_finished(phase, result, error):
        check_action.setEnabled(True)
        window.statusBar().clearMessage()
        if error:
            QMessageBox.warning(window, "软件更新", f"软件更新未完成：{error}")
        elif phase == "download":
            QMessageBox.information(window, "下载并校验完成", f"安装包已保存：\n{result}\n\n请停止任务并关闭本软件后，双击安装包完成升级。")
        elif result is None:
            QMessageBox.information(window, "软件更新", f"当前已是最新公开稳定版（{VERSION}）。")
        elif QMessageBox.question(window, "发现新版本", f"发现 {result.version}，是否下载安装包（约 {result.size // (1024 * 1024)} MB）？") == QMessageBox.StandardButton.Yes:
            path, _ = QFileDialog.getSaveFileName(window, "保存并校验安装包", str(Path.home() / "Downloads" / result.filename), "Windows 安装包 (*.msi)")
            if path:
                update_work("download", lambda: download_update(result, path))

    update_events.finished.connect(update_finished)
    check_action.triggered.connect(lambda: update_work("check", check_update))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    checks: dict = {"qt": qVersion(), "locale": QLocale().name(), "page_context_menu": PAGE_MENU_LABELS,
                    "edit_context_menu": EDIT_MENU_LABELS, "version": VERSION, "update_menu": check_action.text(), "ok": False}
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
        if not ok:
            fail("桌面界面未能加载本地服务。")
            return
        window.statusBar().clearMessage()
        if report_path is not None:
            page.runJavaScript("document.title", finish_check)

    def finish_check(title: str) -> None:
        nonlocal result
        checks["desktop_title"] = title
        try:
            if not title or "番茄小说" not in title:
                raise RuntimeError(f"Unexpected embedded window title: {title!r}")
            with opener.open(start_url.toString() + "api/health", timeout=3) as response:
                checks["health"] = json.load(response)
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
    server.should_exit = True
    worker.join(timeout=5)
    address.close()
    if report_path is not None:
        report_path.write_text(json.dumps(checks, ensure_ascii=False), encoding="utf-8")
        if not checks["ok"]:
            result = 1
    return result


if __name__ == "__main__":
    _configure_runtime()
    report = Path(sys.argv[2]) if len(sys.argv) == 3 and sys.argv[1] == "--self-test" else None
    try:
        exit_code = main(report)
    except Exception:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        (APP_DIR / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        if report is not None:
            report.write_text(json.dumps({"ok": False, "error": traceback.format_exc()}), encoding="utf-8")
        else:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, f"启动失败。日志：{APP_DIR / 'startup_error.log'}", "番茄小说自动发布工具", 0x10)
        exit_code = 1
    raise SystemExit(exit_code)
