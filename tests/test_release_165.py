import copy
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import test_release_163 as fixture
from app import storage, update_install
from app.automator import EditorNavigationError, FanqieAutomator


class ConcurrentTasks(unittest.TestCase):
    def test_publish_and_login_wait_for_concurrent_sync(self):
        auto = FanqieAutomator()
        entered, released = threading.Event(), threading.Event()

        def sync(*, headless):
            entered.set()
            self.assertTrue(released.wait(5))
            return {"logged_in": False}

        with patch.object(auto, "_run_book_sync_internal", side_effect=sync), patch.object(storage, "get_book", return_value=fixture.BOOK):
            auto.sync_books_async()
            try:
                self.assertTrue(entered.wait(3))
                with self.assertRaisesRegex(RuntimeError, "同步作品"):
                    auto.start_batch("fixture", [{"chapter_num": 1}], "draft", True, 0, 0)
                with self.assertRaisesRegex(RuntimeError, "同步作品"):
                    auto.open_login_browser()
                with self.assertRaisesRegex(RuntimeError, "同步作品"):
                    auto.fetch_drafts_async("fixture")
                self.assertTrue(auto.update_busy())
            finally:
                released.set()
                auto._sync_thread.join(5)
        self.assertFalse(auto.update_busy())

    def test_start_requests_are_serialized(self):
        auto = FanqieAutomator()
        entered, released = threading.Event(), threading.Event()

        def sync(*, headless):
            entered.set()
            released.wait(5)
            return {"logged_in": False}

        requests = [threading.Thread(target=auto.sync_books_async) for _ in range(2)]
        with patch.object(auto, "_run_book_sync_internal", side_effect=sync) as ran:
            try:
                for request in requests:
                    request.start()
                self.assertTrue(entered.wait(3))
                for request in requests:
                    request.join(3)
                self.assertEqual(ran.call_count, 1)
            finally:
                released.set()
                if auto._sync_thread:
                    auto._sync_thread.join(5)


class InstallerFeedback(unittest.TestCase):
    def test_quiet_install_does_not_treat_diagnostic_as_exit_result(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "install.log"
            exe = Path(directory) / update_install.APP_EXE
            log.write_text("Note: 1: 1926 2: 5 3: E:\\Config.Msi\\fixture.rbf", encoding="utf-16")
            with patch.object(update_install, "registered_install", return_value=(exe, "1.6.5")):
                ok = update_install._after_install(exe, "1.6.5", 0, log)
            self.assertEqual(ok[0], "ok")
            self.assertIn("警告", ok[1])
            self.assertIn("1926", update_install._after_install(exe, "1.6.5", 1603, log)[1])
            self.assertIn("1618", update_install._after_install(exe, "1.6.5", 1618, log)[1])


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class EditorAndSchedule(unittest.TestCase):
    setUpClass = classmethod(fixture.TestRelease163.setUpClass.__func__)
    tearDownClass = classmethod(fixture.TestRelease163.tearDownClass.__func__)
    setUp = fixture.TestRelease163.setUp
    tearDown = fixture.TestRelease163.tearDown
    fixture = fixture.TestRelease163.fixture

    def test_background_can_start_with_login_profile_held(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = Path(temp) / "profile"
            browser_state = Path(temp) / "browser.json"
            browser_state.write_text('{"cookies":[{"name":"fixture","value":"works","domain":"example.test","path":"/"}],"origins":[]}', encoding="utf-8")
            ctx = self.playwright.firefox.launch_persistent_context(str(profile), headless=True)
            try:
                with patch.object(storage, "ensure_dirs"), patch.object(storage, "BROWSER_PROFILE_DIR", profile), patch.object(storage, "STORAGE_STATE_FILE", browser_state):
                    bg = FanqieAutomator()._launch_persistent_context(self.playwright, headless=True)
                try:
                    self.assertEqual({x["value"] for x in bg.cookies("https://example.test")}, {"works"})
                    self.assertEqual(ctx.cookies("https://example.test"), [])
                finally:
                    browser = bg.browser
                    bg.close()
                    browser.close()
            finally:
                ctx.close()

    def test_scheduled_aria_radio_does_not_click_unrelated_no_or_publish(self):
        self.page.set_content("""<dialog open aria-label="发布设置"><h1>发布设置</h1>
          <div role=radiogroup aria-label="是否原创"><button role=radio aria-checked=false onclick="window.decoy=true">否</button></div>
          <div role=radiogroup aria-labelledby=ai><span id=ai>本章是否使用 AI 辅助创作？</span>
          <button role=radio aria-checked=true>是</button>
          <button id=chosen role=radio aria-checked=false onclick="this.setAttribute('aria-checked','true');this.previousElementSibling.setAttribute('aria-checked','false')">否</button></div>
          <label>定时发布 <input type=checkbox></label><input type=date><input type=time>
          <button onclick="window.sent=true">确认发布</button></dialog>""")
        chapter = {"chapter_num": 170, "title": "本地试跑", "publish_date": "2099-12-14", "publish_time": "00:01"}
        result = FanqieAutomator()._complete_publish_modal(self.page, fixture.BOOK, chapter, "scheduled", True, "", fixture.CONFIG)
        self.assertEqual(result, "dry_run")
        self.assertEqual(self.page.locator("#chosen").get_attribute("aria-checked"), "true")
        self.assertEqual(self.page.locator("input[type=date]").input_value(), chapter["publish_date"])
        self.assertIsNone(self.page.evaluate("window.sent || window.decoy"))

    def test_unknown_declaration_stops_before_any_click(self):
        self.page.set_content("""<dialog open><h1>发布设置</h1>
          <div role=radiogroup aria-label="是否原创"><button role=radio aria-checked=false onclick="window.clicked=true">否</button></div>
          <button onclick="window.clicked=true">确认发布</button></dialog>""")
        config = copy.deepcopy(fixture.CONFIG)
        config["timeouts_ms"]["modal_wait"] = 400
        with self.assertRaisesRegex(EditorNavigationError, "AI 声明"):
            FanqieAutomator()._complete_publish_modal(self.page, fixture.BOOK, {}, "publish_now", False, "", config)
        self.assertIsNone(self.page.evaluate("window.clicked"))

    def chapter(self, script, *, dry=True):
        self.html = f"""<button onclick="location.href='{fixture.EDIT_PATH}'">新建章节</button>"""
        self.routes["https://fanqienovel.com" + fixture.EDIT_PATH] = fixture.THREE_FIELDS + """
          <button onclick="window.sent=true">存草稿</button><script>""" + script + "</script>"
        self.body = "　第一段，含两个空格  保留。\\n\\n第二段【标点】\\n末段。".replace("\\n", "\n")
        return FanqieAutomator()._process_single_chapter(self.page, fixture.BOOK,
            {"chapter_num": 21, "title": "测试保留正文", "content": self.body}, "draft", dry, "", fixture.CONFIG)

    def test_controlled_rich_editor_paste_and_delayed_repaint(self):
        out = self.chapter("""
          const editor = document.querySelector('#bodyText');
          editor.addEventListener('paste', e => {
            e.preventDefault();
            const original = e.clipboardData.getData('text/plain');
            window.pasteReceived = original;
            setTimeout(() => editor.replaceChildren(...original.split('\\n').map(line => {
              const p = document.createElement('p'); p.textContent = line;
              if (!line) p.append(document.createElement('br')); return p;
            })), 260);
          });
        """)
        self.assertEqual(out, "dry_run")
        self.assertEqual(self.page.evaluate("window.pasteReceived"), self.body)
        self.assertIsNone(self.page.evaluate("window.sent"))

    def test_real_text_loss_blocks_saving(self):
        with self.assertRaisesRegex(EditorNavigationError, "正文.*本章未点击保存"):
            self.chapter("""
              document.querySelector('#bodyText').addEventListener('paste', e => {
                e.preventDefault(); e.target.textContent = e.clipboardData.getData('text/plain').slice(0,-2);
              });
            """, dry=False)
        self.assertIsNone(self.page.evaluate("window.sent"))
