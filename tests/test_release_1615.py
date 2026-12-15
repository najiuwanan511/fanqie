"""Offline regression checks: no real manuscripts, submissions or downloads."""
import hashlib
import io
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import main, storage, update_install, updater
from app.automator import EditorNavigationError, FanqieAutomator
from app.update_progress import transfer_label
from test_release_163 import BOOK, CONFIG, EDIT_PATH, THREE_FIELDS, URL


BODY = "\n".join(["　　" + "甲" * 79] * 29 + ["　　" + "乙" * 89])


class BodyChecks(unittest.TestCase):
    def verify(self, expected, observed, num="36", title="测试"):
        with patch("app.automator._read_editor_value", side_effect=lambda v: v):
            FanqieAutomator()._verify_written_chapter(
                None, lambda: (num, title, observed), "36", "测试", expected)

    def test_sixty_indent_chars(self):
        actual = BODY.replace("　　", "")
        self.assertEqual((len(BODY), len(actual)), (2469, 2409))
        self.verify(BODY, actual)

    def test_blank_lines_and_editor_artifacts(self):
        self.verify("\ufeff  第一段\r\n　　\r\n第二段 A B。\t", "第一段\u2029第二段\u00a0A B。\u200b")

    def test_text_loss_or_reorder_is_not_format(self):
        for actual in ["丙\n乙。", "甲乙。", "甲\n乙", "甲\n乙！", "乙。\n甲", "甲\n乙。\n乙。"]:
            with self.subTest(actual=actual), self.assertRaisesRegex(EditorNavigationError, "非空段"):
                self.verify("甲\n乙。", actual)
        with self.assertRaisesRegex(EditorNavigationError, "第 1 个非空段第 2 字符"):
            self.verify("a b", "ab")

    def test_heading_and_empty_body(self):
        with self.assertRaisesRegex(EditorNavigationError, "章号"):
            self.verify("甲", "甲", num="35")
        with self.assertRaisesRegex(EditorNavigationError, "标题"):
            self.verify("甲", "甲", title="另一篇")
        with self.assertRaisesRegex(EditorNavigationError, "正文为空"):
            self.verify("  ", "\n")

    @unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
    def test_full_editor_trim_paste_dry_run(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.firefox.launch(headless=True)
            page = browser.new_page()
            def route(r):
                if r.request.url == URL:
                    html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
                elif r.request.url == "https://fanqienovel.com" + EDIT_PATH:
                    html = THREE_FIELDS + r"""
                    <button onclick="window.saved=true">存草稿</button>
                    <script>bodyText.onpaste=e=>{
                      e.preventDefault();
                      const text=e.clipboardData.getData('text/plain');
                      window.inputLength=text.length;
                      bodyText.replaceChildren(...text.split('\n').map(line=>{
                        const p=document.createElement('p'); p.textContent=line.trim();return p;
                      }));
                    }</script>"""
                else:
                    return r.abort()
                r.fulfill(content_type="text/html; charset=utf-8",body=html)
            page.route("**/*", route)
            result = FanqieAutomator()._process_single_chapter(page, BOOK,
                dict(chapter_num=36,title="测试",content=BODY),"draft",True,"",CONFIG)
            self.assertEqual(result, "dry_run")
            self.assertEqual(page.evaluate("[window.inputLength, bodyText.children.length, !!window.saved]"),
                             [2469, 30, False])
            browser.close()


class TransferTests(unittest.TestCase):
    data = b"abc" * 100000

    def setUp(self):
        self.release = updater.Release("1.6.15","sample.msi","https://github.com/",len(self.data),
                                       hashlib.sha256(self.data).hexdigest())

    def test_incremental_verified(self):
        increments = []
        with tempfile.TemporaryDirectory() as folder, patch.object(updater,"_open",return_value=io.BytesIO(self.data)):
            path = update_install.prepare_update(self.release,Path(folder),
                progress=lambda n,total: increments.append((n,total)))
            self.assertEqual((path / self.release.filename).read_bytes(),self.data)
        self.assertGreater(len(increments),1)
        self.assertEqual(sorted(set(increments)),increments)
        self.assertEqual(increments[-1],(len(self.data),len(self.data)))

    def test_cancel_automatic_and_manual(self):
        for auto in (True,False):
            with self.subTest(auto=auto), tempfile.TemporaryDirectory() as folder, \
                    patch.object(updater,"_open",return_value=io.BytesIO(self.data)):
                path = Path(folder) / self.release.filename
                path.write_bytes(b"old")
                event = threading.Event()
                with self.assertRaises(updater.DownloadCancelled):
                    f = update_install.prepare_update if auto else updater.download_update
                    f(self.release,Path(folder) if auto else path,cancel=event,progress=lambda *_:event.set())
                self.assertEqual(list(Path(folder).iterdir()),[path])
                self.assertEqual(path.read_bytes(),b"old")

    def test_stall_speed_and_verification(self):
        self.assertIn("未收到数据",transfer_label(0,5000,0,6))
        self.assertIn("预计剩余 2 秒",transfer_label(1000,5000,2000,0))
        self.assertIn("SHA-256",transfer_label(5000,5000,2000,0))


class DisplayTests(unittest.TestCase):
    def test_prefs_roundtrip_and_invalid_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage,"DATA_DIR",Path(tmp)):
            self.assertEqual(main.display_settings()["settings"]["start"],"workspace")
            req=main.DisplaySettings(start="drafts",accent="jade",follow_logs=False,log_size=16)
            main.save_display_settings(req)
            self.assertEqual(main.display_settings()["settings"],req.model_dump())
            (Path(tmp)/"display.json").write_text("{","utf8")
            self.assertEqual(main.display_settings()["settings"],main.DisplaySettings().model_dump())
            with self.assertRaises(ValueError):
                main.DisplaySettings(dry_run=False)
