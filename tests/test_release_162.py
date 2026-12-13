import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import updater
from app.automator import (AntiMixupError, EditorNavigationError, FanqieAutomator,
                          _open_verified_drafts, _probe_book_chapters, _verified_draft_rows)


class TestUpdater(unittest.TestCase):
    def asset(self, payload):
        return {"draft": False, "prerelease": False, "tag_name": "v1.6.10",
                "assets": [{"name": "FanqiePublisher-1.6.10-Windows-x64.msi", "state": "uploaded",
                            "size": len(payload), "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                            "browser_download_url": "https://github.com/najiuwanan511/fanqie/releases/download/v1.6.10/FanqiePublisher-1.6.10-Windows-x64.msi"}]}

    def test_github_release_pinned_and_numeric(self):
        payload = self.asset(b"sample")
        self.assertEqual(updater.installable_release(payload, "1.6.9").version, "1.6.10")
        self.assertIsNone(updater.installable_release(payload, "1.6.10"))
        self.assertIsNone(updater.installable_release({**payload, "prerelease": True}, "1.6.9"))
        payload["assets"][0]["browser_download_url"] = "https://example.org/app.msi"
        with self.assertRaises(ValueError):
            updater.installable_release(payload, "1.6.9")

    def test_verified_download_leaves_existing_file_on_bad_digest(self):
        data = b"fixture installer"
        release = updater.installable_release(self.asset(data), "1.6.9")
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / release.filename
            with patch.object(updater, "_open", return_value=io.BytesIO(data)):
                self.assertEqual(updater.download_update(release, target).read_bytes(), data)
            with patch.object(updater, "_open", return_value=io.BytesIO(b"X" * len(data))):
                with self.assertRaisesRegex(ValueError, "SHA-256"):
                    updater.download_update(release, target)
            self.assertEqual(target.read_bytes(), data)
            self.assertEqual(list(Path(folder).iterdir()), [target])


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class TestDraftRevision(unittest.TestCase):
    def test_status_select_real_drafts_popup_iframe_and_no_submit(self):
        from playwright.sync_api import sync_playwright

        origin = "https://fanqienovel.com"
        manage = "/main/writer/chapter-manage/123456"
        book = {"id": "book1", "fanqie_book_id": "123456", "book_name": "测试小说", "writer_url": origin + manage}
        html = """<div class="book-name">测试小说</div>
            <button>新建章节</button>
            <div>审核状态 <select onchange="document.querySelector('.pagination-total').textContent='共 168 条'"><option>全部</option><option>已发布</option></select></div>
            <div class="pagination-total">共 302 条</div>
            <div role=tablist>
              <button role="tab" aria-selected="true" aria-controls="chapters">章节管理</button>
              <button role="tab" aria-selected="false" aria-controls="drafts" onclick="this.setAttribute('aria-selected','true');this.previousElementSibling.setAttribute('aria-selected','false');document.querySelector('#drafts').hidden=false">草稿箱</button>
            </div>
            <div role=tabpanel id=chapters><table><tbody>
              <tr><td>第168章 已发A</td><td>2200</td><td>已发布</td><td><button>编辑</button></td></tr>
            </tbody></table></div>
            <div hidden role=tabpanel id=drafts><table><tbody>
              <tr data-draft-id="234568"><td>第169章 已发B</td><td>2000</td><td>已发布</td><td><button>编辑</button></td></tr>
              <tr data-draft-id="234569"><td>第170章 幽冥蛟</td><td>2281</td><td><button onclick="window.open('/edit')">编辑</button></td></tr>
            </tbody></table></div>"""
        edit = """<div class="book-name">测试小说</div><iframe src="/editor-frame"></iframe>"""
        editor_frame = """<textarea aria-label="标题">第170章 幽冥蛟</textarea><textarea aria-label="正文">不应被修改</textarea>
            <button onclick="document.querySelector('dialog').showModal()">发布设置</button>
            <button onclick="window.directClicked=true">发布</button>
            <dialog><h1>发布设置</h1>
              <div role=radiogroup aria-label="是否使用 AI"><button class=no-ai role=radio aria-checked=false
                onclick="this.setAttribute('aria-checked','true')">否</button></div>
              <input type=checkbox class=schedule><input type=date><input type=time>
              <button class=confirm onclick="window.confirmClicked=true">确认发布</button></dialog>"""
        routes = {manage: html, "/edit": edit, "/editor-frame": editor_frame}
        config = {"draft_box":{"draft_tab_button":["[role=tab]"],"draft_edit_button":["button:has-text('编辑')"]},
                  "editor":{"chapter_title_input":["textarea[aria-label='标题']"],"content_editor":["textarea[aria-label='正文']"]},
                  "publish_modal":{"ai_no_radio":[".no-ai"],"scheduled_switch":[".schedule"],"schedule_date_input":["input[type=date]"],
                                   "schedule_time_input":["input[type=time]"],"confirm_publish_button":[".confirm"]},
                  "anti_mixup":{"book_title_selectors":[".book-name"]}, "timeouts_ms":{"element_wait":400,"modal_wait":1200}}
        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(headless=True)
            context = browser.new_context()
            def route(r):
                relative = r.request.url[len(origin):] if r.request.url.startswith(origin + "/") else ""
                if relative in routes:
                    r.fulfill(content_type="text/html; charset=utf-8", body="<meta charset=utf-8>" + routes[relative])
                else:
                    r.abort()
            context.route("**/*", route)
            page = context.new_page()
            self.assertEqual(_probe_book_chapters(page, book, config), (True, 168))
            panel, require_evidence = _open_verified_drafts(page, book["fanqie_book_id"], config["draft_box"])
            rows = _verified_draft_rows(panel, config["draft_box"], require_row_evidence=require_evidence)
            self.assertEqual([(d["draft_id"],d["chapter_num"]) for d, _ in rows], [("234569",170)])
            draft = {**rows[0][0], "publish_date":"2026-12-14","publish_time":"00:01"}
            worker = FanqieAutomator()
            self.assertEqual(worker._process_existing_draft(page, book, draft, True, "", config), "dry_run")
            popup = context.pages[-1]
            frame = next(f for f in popup.frames if f.url.endswith("/editor-frame"))
            self.assertEqual(frame.locator("textarea").last.input_value(), "不应被修改")
            self.assertEqual(frame.locator("input[type=date]").input_value(), "2026-12-14")
            self.assertEqual(frame.locator("input[type=time]").input_value(), "00:01")
            self.assertIsNone(frame.evaluate("window.directClicked || window.confirmClicked || null"))
            self.assertEqual(len(context.pages), 2)
            routes["/editor-frame"] = editor_frame.replace("发布设置</button>", "不相关</button>", 1)
            with self.assertRaisesRegex(EditorNavigationError, "没有可靠"):
                worker._process_existing_draft(page, book, draft, True, "", config)
            blocked = next(f for f in context.pages[-1].frames if f.url.endswith("/editor-frame"))
            self.assertIsNone(blocked.evaluate("window.directClicked || window.confirmClicked || null"))
            self.assertTrue(blocked.get_by_role("button", name="发布", exact=True).is_visible())
            page.goto(origin + manage)
            with self.assertRaises(EditorNavigationError):
                _open_verified_drafts(page, "123457", config["draft_box"])
            browser.close()
