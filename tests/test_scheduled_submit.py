"""Offline Firefox: exercise the real confirmation branch, not just dry runs."""
import copy
import os
import unittest

from app.automator import EditorNavigationError, FanqieAutomator, SubmissionUncertainError
from test_release_163 import BOOK, CONFIG
from test_content_check import CHAPTER, SETTINGS


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "fixture browser required")
class ScheduledSubmit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.firefox.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        context = self.browser.new_context(locale="zh-CN", offline=True)
        self.addCleanup(context.close)
        self.page = context.new_page()
        self.cfg = copy.deepcopy(CONFIG)
        self.cfg["timeouts_ms"].update(modal_wait=1100, scheduled_receipt_wait=1300)
        self.bot = FanqieAutomator()

    def setup_form(self, action="", extra="", changes=()):
        form = SETTINGS.replace("window.submits++", "window.submits++;" + action)
        for before, after in changes:
            form = form.replace(before, after)
        self.page.set_content("""<script>window.submits=0;window.secondary=0;window.downs=0;</script>
            <div role=alert id=note></div>""" + extra + form + """
            <script>settings.showModal();settings.lastElementChild.addEventListener('pointerdown',
              () => window.downs++);</script>""")

    def submit(self, dry=False, **kw):
        return self.bot._complete_publish_modal(self.page, BOOK, CHAPTER, "scheduled", dry, "", self.cfg, **kw)

    def counts(self):
        return self.page.evaluate("[window.submits,window.secondary]")

    def test_pointer_sequence_then_delayed_scheduled_receipt(self):
        self.cfg["timeouts_ms"].pop("scheduled_receipt_wait")
        self.setup_form("if(window.downs===1)setTimeout(()=>note.textContent='定时发布设置成功！',3600)")
        self.assertEqual(self.submit(), "success")
        self.assertEqual(self.counts(), [1, 0])

    def test_transient_negative_feedback_reported(self):
        self.setup_form("note.textContent='定时发布时间必须晚于当前时间';setTimeout(()=>note.remove(),65)")
        with self.assertRaisesRegex(SubmissionUncertainError, "定时发布时间必须晚于当前时间"):
            self.submit()
        self.assertEqual(self.counts(), [1, 0])

    def test_followup_is_not_confirmed(self):
        self.setup_form("settings.close();follow.showModal()",
                        "<dialog id=follow><h2>发布前检查</h2><button onclick='window.secondary++'>确定</button></dialog>")
        with self.assertRaisesRegex(SubmissionUncertainError, "发布前检查"):
            self.submit()
        self.assertEqual(self.counts(), [1, 0])

    def test_no_feedback_reports_unchanged_settings(self):
        self.setup_form()
        with self.assertRaisesRegex(SubmissionUncertainError, "发布设置.*仍|仍.*发布设置"):
            self.submit()
        self.assertEqual(self.counts(), [1, 0])

    def test_late_picker_reset_prevents_click(self):
        self.setup_form(changes=[("input type=time", """input type=time onblur="setTimeout(()=>this.value='01:00',120)" """)])
        with self.assertRaisesRegex(EditorNavigationError, "时间.*未提交"):
            self.submit()
        self.assertEqual(self.counts(), [0, 0])

    def test_dry_run_rejects_disabled_confirmation(self):
        self.setup_form(changes=[("<button onclick=", "<button disabled onclick=")])
        with self.assertRaisesRegex(EditorNavigationError, "确认.*未提交"):
            self.submit(dry=True)
        self.assertEqual(self.counts(), [0, 0])

    def test_only_time_picker_ok_can_commit_value(self):
        self.setup_form("if(window.picked==='00:01')note.textContent='定时发布成功'",
                        changes=[("<input type=time>", """<div class=arco-picker>
                        <input placeholder=请选择时间 onfocus="panel.hidden=false" id=clock></div>
                        <div id=panel class=arco-timepicker-container hidden>
                        <button type=button onclick="window.picked=clock.value;panel.hidden=true">确定</button></div>""")])
        self.assertEqual(self.submit(), "success")
        self.assertEqual(self.counts(), [1, 0])
        self.assertEqual(self.page.evaluate("window.picked"), "00:01")

    def test_ambiguous_confirmation_never_dispatches(self):
        self.setup_form(changes=[("</dialog>", "<button onclick='window.secondary++'>确认发布</button></dialog>")])
        with self.assertRaisesRegex(EditorNavigationError, "确认.*未提交"):
            self.submit()
        self.assertEqual(self.counts(), [0, 0])


    def test_dry_run_does_not_dispatch_picker_or_publish_button_twice(self):
        self.setup_form(changes=[("<input type=time>", """<div class=arco-picker>
            <input placeholder=请选择时间 onfocus="panel.hidden=false"></div>
            <div id=panel class=arco-timepicker-container hidden>
            <button type=button onclick="window.secondary++;panel.hidden=true">确定</button></div>""")])
        self.assertEqual(self.submit(dry=True), "dry_run")
        self.assertEqual(self.counts(), [0, 1])

    def test_draft_submit_without_receipt_refreshes_list_but_never_resubmits(self):
        from test_draft_book_identity import BOOK as B, DRAFT, EDITOR, SETTINGS as FORM, DraftBookIdentity
        from test_release_163 import URL, EDIT_PATH, DRAFT_TAB
        # Fulfil only synthetic route bodies. Never connect to the writer site.
        hits = []
        def fixture(route):
            url = route.request.url
            hits.append(url)
            if url == URL:
                html = '<div class=book-name>' + B["book_name"] + '</div>' + DRAFT_TAB + '<section role=tabpanel id=mine hidden><table><tbody>' + DraftBookIdentity.row() + '</tbody></table></section>'
            elif url.endswith(EDIT_PATH):
                html = '<script>window.confirmClicks=0;</script>' + EDITOR + FORM
            else:
                return route.abort()
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

        self.page.context.route("**/*", fixture)
        self.page.context.set_offline(False)  # Firefox needs navigation enabled even for route.fulfill.
        with self.assertRaisesRegex(SubmissionUncertainError, "仍在草稿箱"):
            self.bot._process_existing_draft(self.page, B, DRAFT, False, "", self.cfg)
        self.assertEqual(hits.count(URL), 2)
        self.assertEqual(sum(u.endswith(EDIT_PATH) for u in hits), 1)
        self.assertEqual(self.page.evaluate("window.confirmClicks"), 1)
        self.assertEqual(len(self.page.context.pages), 1)

    def test_missing_from_list_is_not_success(self):
        from test_release_163 import DRAFT_TAB
        self.page.context.route("**/*", lambda r: r.fulfill(
            content_type="text/html; charset=utf-8",
            body=DRAFT_TAB + '<section role=tabpanel id=mine hidden><div>草稿箱为空</div></section>'))
        self.page.context.set_offline(False)  # All requests are fulfilled by the fixture above.
        detail = self.bot._read_back_draft(self.page.context, BOOK, dict(CHAPTER, draft_id="123456"), {})
        self.assertIn("不据此判断发布成功", detail)
        self.assertEqual(len(self.page.context.pages), 1)

    def test_no_footer_date_accepts_enter_and_closes_on_title_only(self):
        self.setup_form(changes=[
            ("<dialog id=settings", "<dialog class=arco-modal id=settings"),
            ("<h1>", "<h1 class=arco-modal-title onclick='popup.hidden=true'>"),
            ("<input type=date>", """<div class=arco-picker>
            <input placeholder=请选择日期 onfocus="popup.hidden=false"
              onkeydown="if(event.key==='Enter')window.chosen=this.value"></div>
            <div class=arco-picker-container id=popup hidden>今天</div>""")])
        self.assertEqual(self.submit(dry=True), "dry_run")
        self.assertEqual(self.page.evaluate("window.chosen"), CHAPTER["publish_date"])
        self.assertTrue(self.page.evaluate("popup.hidden"))
        self.assertEqual(self.counts(), [0, 0])

    def test_date_in_form_does_not_trigger_implicit_submit(self):
        self.page.set_content("""<div class=arco-modal>
            <h1 class=arco-modal-title onclick="popup.hidden=true">发布设置</h1>
            <form onsubmit="window.sent=true;return false">
            <div class=arco-picker><input onfocus="popup.hidden=false"></div>
            <div class=arco-picker-container id=popup hidden>今天</div>
            <button>确认发布</button></form></div>""")
        self.bot._fill_schedule_field(self.page, self.page, self.page.locator("input"), "2099-12-14")
        self.assertFalse(self.page.evaluate("!!window.sent"))
        self.assertTrue(self.page.evaluate("popup.hidden"))

    def test_schedule_requires_same_book_unique_title_status_and_time(self):
        from test_release_163 import URL
        ctx = self.page.context
        ctx.set_offline(False)
        row = "<tr><td>第175章 测试草稿</td><td>待发布</td><td>2099-12-14 00:01</td></tr>"
        draft = dict(CHAPTER, title="第175章 测试草稿")
        def respond(route):
            html = f"<div class=book-name>{name}</div><table>{rows}</table>"
            if wrong_id:
                html += "<script>history.replaceState(null,'','" + URL + "7')</script>"
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        ctx.route("**/*", respond)
        for name, rows, wrong_id, expected in (
            ("本地测试", row, False, ("待发布", "2099-12-14 00:01")),
            ("本地测试", row.replace("待发布", "审核中"), False, ("审核中", "2099-12-14 00:01")),
            ("本地测试", row.replace("待发布", "审核中").replace("00:01", "00:02"), False, None),
            ("本地测试", row, True, ""),
            ("本地测试续集", row, False, ""),
            ("本地测试", row * 2, False, ""),
            ("本地测试", row.replace("待发布", "待审核"), False, ""),
            ("本地测试", row.replace("00:01", "00:010"), False, ""),
        ):
            with self.subTest(name=name, rows=rows, wrong_id=wrong_id):
                self.assertEqual(self.bot._verify_scheduled_in_chapter_list(ctx, BOOK, draft), expected or None)
                self.assertEqual(len(ctx.pages), 1)


class SelectorUpgrade(unittest.TestCase):
    def test_backup_then_keep_customizations_on_next_start(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from unittest.mock import patch
        from app import storage
        with TemporaryDirectory() as folder:
            root = Path(folder)
            current, default, marker = root/"selectors.json", root/"bundled.json", root/"marker"
            current.write_bytes(b"custom")
            default.write_bytes(b"default")
            with patch.multiple(storage, SELECTORS_FILE=current, BUNDLED_SELECTORS_FILE=default,
                                SELECTORS_MARKER=marker):
                storage._refresh_stale_selectors()
                self.assertEqual(current.read_bytes(), b"default")
                self.assertEqual(marker.read_text(), storage._file_sha(default))
                current.write_bytes(b"new edits")
                storage._refresh_stale_selectors()
                self.assertEqual(current.read_bytes(), b"new edits")
                self.assertEqual([p.read_bytes() for p in root.glob("selectors.backup-*.json")], [b"custom"])
