"""Offline regression: a date selection can reset when a time is committed."""
import copy
import os
import unittest

from app.automator import EditorNavigationError, FanqieAutomator, TaskStoppedError
from test_content_check import SETTINGS
from test_release_163 import BOOK, CONFIG


DAY = "2026-12-20"
CALENDAR = """
<div class="arco-picker">
  <input id="day" placeholder="请选择日期" readonly value="2026-12-17" onclick="panel.hidden=false">
</div>
<div class="arco-picker-container" id="panel" hidden>
  <div class="arco-picker-header-value"><span>2026年</span><span>12月</span></div>
  <div class="arco-picker-cell" onclick="window.wrong++">20</div>
  <div class="arco-picker-cell arco-picker-cell-in-view EXTRA"
       onclick="window.picks++;day.value='2026-12-20';panel.hidden=true;AFTER">20</div>
</div>
"""


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "needs bundled Firefox")
class Calendar(unittest.TestCase):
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
        self.page = self.browser.new_page(offline=True, locale="zh-CN")
        self.addCleanup(self.page.close)
        self.bot = FanqieAutomator()
        self.cfg = copy.deepcopy(CONFIG)
        self.cfg["timeouts_ms"].update(modal_wait=1600, scheduled_receipt_wait=1400)

    def prepare(self, after="", blur="", calendar=CALENDAR):
        calendar = calendar.replace("AFTER", after)
        html = SETTINGS.replace("<input type=date>", calendar)
        html = html.replace("<input type=time>", f'<input type=time id=clock onblur="{blur}">')
        html = html.replace("window.submits++",
                            "window.sent.push([day.value,clock.value]);note.textContent='定时发布成功'")
        self.page.set_content("<div id=note role=status></div>" + html + """
            <script>window.wrong=0;window.picks=0;window.sent=[];settings.showModal();</script>""")

    def submit(self, dry=False, **kw):
        chapter = dict(chapter_num=203, title="测试章", publish_date=DAY, publish_time="00:01")
        return self.bot._complete_publish_modal(self.page, BOOK, chapter, "scheduled", dry, "", self.cfg, **kw)

    def check(self, picks, sent=False):
        self.assertEqual(self.page.evaluate("[window.wrong,window.picks,window.sent]"),
                         [0, picks, [[DAY, "00:01"]] if sent else []])

    def test_calendar_ignores_adjacent_month(self):
        self.prepare()
        self.assertEqual(self.submit(dry=True), "dry_run")
        self.check(1)

    def test_date_reverts_before_time(self):
        self.prepare(after="if(window.picks===1)setTimeout(()=>day.value='2026-12-17',100)")
        self.assertEqual(self.submit(), "success")
        self.check(2, True)

    def test_date_reverts_after_time(self):
        self.prepare(blur="setTimeout(()=>day.value='2026-12-18',150)")
        self.assertEqual(self.submit(), "success")
        self.check(2, True)

    def test_restoring_date_resets_time(self):
        self.prepare(after="clock.value='01:00'", blur="if(window.picks===1)day.value='2026-12-18'")
        self.assertEqual(self.submit(), "success")
        self.check(2, True)

    def test_persistent_reset_never_submits(self):
        self.prepare(after="day.value='2026-12-18'")
        with self.assertRaisesRegex(EditorNavigationError, "多次重选.*2026-12-18.*未提交"):
            self.submit()
        self.check(3)

    def test_disabled_day_never_selected(self):
        self.prepare(calendar=CALENDAR.replace("EXTRA", "arco-picker-cell-disabled"))
        with self.assertRaisesRegex(EditorNavigationError, "已禁用"):
            self.submit()
        self.check(0)

    def test_native_date_bound(self):
        self.prepare(calendar='<input id=day type=date max="2026-12-18">')
        with self.assertRaisesRegex(EditorNavigationError, "最晚可选日期"):
            self.submit()
        self.check(0)

    def test_disabled_switch_not_reenabled(self):
        self.prepare(blur="document.querySelector('[role=switch]').setAttribute('aria-checked','false')")
        with self.assertRaisesRegex(EditorNavigationError, "定时开关"):
            self.submit()
        self.check(1)

    def test_stop_between_attempts(self):
        self.prepare(after="day.value='2026-12-17'")
        log = self.bot.emit_log

        def stop(level, msg):
            log(level, msg)
            if "自动重选日期" in msg:
                self.bot.stop()

        self.bot.emit_log = stop
        with self.assertRaises(TaskStoppedError):
            self.submit()
        self.check(1)

    def test_final_guard_after_body_check(self):
        self.prepare()
        with self.assertRaisesRegex(EditorNavigationError, "定时日期已变化"):
            self.submit(verify_text=lambda: self.page.evaluate("day.value='2026-12-17'"))
        self.check(1)
