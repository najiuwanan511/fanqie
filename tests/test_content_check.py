"""Firefox fixture for the two distinct dialogs in the publish flow."""
import copy
import os
import unittest

from app.automator import EditorNavigationError, FanqieAutomator
from test_release_163 import BOOK, CONFIG


SETTINGS = """<dialog id=settings aria-label='发布设置'><h1>发布设置</h1>
  <div>是否使用AI <label><input type=radio name=ai>否</label></div>
  <div>定时发布 <button type=button role=switch aria-checked=false
    onclick="this.setAttribute('aria-checked','true')">开关</button></div>
  <input type=date><input type=time>
  <button onclick="window.submits++">确认发布</button></dialog>"""
CHECK = """<dialog id=checking class=global-confirm-modal>
  <div class=arco-modal-title>请选择内容检测方式</div>
  <p>全面检测（本章节剩余次数：2/2次）</p>
  <button onclick="window.basic++">仅基础检测</button>
  <button FULL_ATTR onclick="window.full++; FULL_ACTION">全面检测</button>
</dialog>"""
CHAPTER = dict(chapter_num=175, title="测试草稿", publish_date="2099-12-14", publish_time="00:01")


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class TestContentCheck(unittest.TestCase):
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
        self.page = self.browser.new_page(locale="zh-CN")
        self.addCleanup(self.page.close)
        self.cfg = copy.deepcopy(CONFIG)
        self.cfg["timeouts_ms"].update(modal_wait=750, content_check_wait=1600)

    def prepare(self, action="checking.close();setTimeout(()=>settings.showModal(),900)", attr="", title=None):
        check = CHECK.replace("FULL_ATTR", attr).replace("FULL_ACTION", action)
        if title:
            check = check.replace("请选择内容检测方式", title)
        self.page.set_content("""<script>window.full=0;window.basic=0;window.submits=0;</script>
          <button onclick="checking.showModal()">下一步</button>
          <button onclick="window.full+=100">全面检测</button>""" + check + SETTINGS)

    def run_modal(self, **kwargs):
        return FanqieAutomator()._complete_publish_modal(self.page, BOOK, CHAPTER, "scheduled", True, "", self.cfg, **kwargs)

    def counts(self):
        return self.page.evaluate("[window.full,window.basic,window.submits]")

    def test_old_missing_stage_repro_reports_content_check(self):
        self.prepare()
        with self.assertRaisesRegex(EditorNavigationError, "允许全面检测"):
            self.run_modal()
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_explicit_full_check_then_schedule_dry_run(self):
        self.prepare()
        self.assertEqual(self.run_modal(allow_full_check=True), "dry_run")
        self.assertEqual(self.counts(), [1, 0, 0])
        self.assertEqual(self.page.locator("input[type=date]").input_value(), "2099-12-14")
        self.assertEqual(self.page.locator("input[type=time]").input_value(), "00:01")

    def test_full_check_never_falls_back_to_basic(self):
        self.prepare(attr="disabled")
        with self.assertRaisesRegex(EditorNavigationError, "全面检测.*不可用"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_content_check_timeout_does_not_repeat_full_click(self):
        self.prepare(action="")
        with self.assertRaisesRegex(EditorNavigationError, "已请求全面检测.*未出现发布设置"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_unrelated_dialog_is_reported_without_click(self):
        self.prepare(title="官网拦截示例")
        with self.assertRaisesRegex(EditorNavigationError, "官网拦截示例"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [0, 0, 0])
