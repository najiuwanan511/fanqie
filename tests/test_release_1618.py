"""Offline picker tests. Only the simulated form can receive a submit click."""
import copy
import os
import unittest

from app.automator import EditorNavigationError, FanqieAutomator, TaskStoppedError
from test_content_check import SETTINGS
from test_release_163 import BOOK, CONFIG


CHAPTER = dict(chapter_num=49, title="测试章", publish_date="2026-12-16", publish_time="00:01")
CLOCK = """
<div class="arco-picker">
  <input readonly placeholder="请选择时间" id="clock" value="01:00" onclick="picker.hidden=false">
</div>
<div class="arco-timepicker-container" id="picker" hidden>
  <div class="arco-timepicker-list"><ul>
    <li class="arco-timepicker-cell" onclick="pickHour()">00</li>
    <li class="arco-timepicker-cell" onclick="window.wrong++">01</li>
  </ul></div>
  <div class="arco-timepicker-list"><ul id="minutes">
    <li class="arco-timepicker-cell arco-timepicker-cell-disabled">01</li>
  </ul></div>
  <button type=button onclick="commit()">确定</button>
</div>
<script>
  function pickHour(){
    window.actions.push('h00');
    minutes.innerHTML='<li class="arco-timepicker-cell" onclick="window.wrong++">10</li>'+
      '<li class="arco-timepicker-cell TARGET" onclick="window.actions.push(1)">01</li>';
  }
  function commit(){
    window.commits++;
    clock.value='00:01';
    picker.hidden=true;
    RESET
  }
</script>
"""


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires bundled Firefox")
class SchedulePicker(unittest.TestCase):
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
        self.cfg = copy.deepcopy(CONFIG)
        self.cfg["timeouts_ms"].update(modal_wait=1500, scheduled_receipt_wait=1500)
        self.bot = FanqieAutomator()

    def setup_form(self, control=CLOCK):
        form = SETTINGS.replace("<input type=time>", control)
        form = form.replace("window.submits++", "window.submits++;note.textContent='定时发布成功'")
        self.page.set_content("""<div id=note role=status></div><script>
            window.actions=[];window.submits=0;window.wrong=0;window.commits=0;
            </script>""" + form.replace("RESET", "").replace("TARGET", "") +
            "<script>settings.showModal()</script>")

    def submit(self, dry=False):
        return self.bot._complete_publish_modal(
            self.page, BOOK, CHAPTER, "scheduled", dry, "", self.cfg)

    def check_counts(self, picks, submits):
        self.assertEqual(self.page.evaluate("[window.commits,window.submits,window.wrong]"),
                         [picks, submits, 0])

    def test_midnight_rebuild_and_reset_then_one_submit(self):
        self.setup_form(CLOCK.replace("RESET", "if(window.commits===1)setTimeout(()=>clock.value='01:00',180)"))
        self.assertEqual(self.submit(), "success")
        self.assertEqual(self.page.evaluate("window.actions"), ["h00", 1, "h00", 1])
        self.assertEqual(self.page.locator("#clock").input_value(), "00:01")
        self.check_counts(2, 1)

    def test_persistent_reset_stops_after_second_selection(self):
        self.setup_form(CLOCK.replace("RESET", "setTimeout(()=>clock.value='01:00',140)"))
        with self.assertRaisesRegex(EditorNavigationError, "00:01.*01:00.*未提交"):
            self.submit()
        self.check_counts(2, 0)

    def test_disabled_after_hour_rebuild_is_never_selected(self):
        self.setup_form(CLOCK.replace("TARGET", "arco-timepicker-cell-disabled"))
        with self.assertRaisesRegex(EditorNavigationError, "禁用分钟选项 01"):
            self.submit()
        self.assertEqual(self.page.evaluate("window.actions"), ["h00"])
        self.check_counts(0, 0)

    def test_dry_run_selects_but_never_publishes(self):
        self.setup_form()
        self.assertEqual(self.submit(dry=True), "dry_run")
        self.check_counts(1, 0)

    def test_changed_date_repairs_only_date(self):
        self.setup_form(CLOCK.replace("RESET", "document.querySelector('input[type=date]').value='2026-12-17';"))
        self.assertEqual(self.submit(), "success")
        self.assertEqual(self.page.locator("input[type=date]").input_value(), CHAPTER["publish_date"])
        self.check_counts(1, 1)

    def test_explicit_restriction_reported(self):
        self.setup_form('<input type=time><div class="arco-form-message">定时发布至少提前两小时</div>')
        with self.assertRaisesRegex(EditorNavigationError, "至少提前两小时"):
            self.submit()
        self.check_counts(0, 0)

    def test_native_min_and_step(self):
        for attr, msg in [('min="01:00"', "下限 01:00"), ('step="300"', "可选间隔")]:
            with self.subTest(attr=attr):
                self.setup_form(f'<input type=time {attr}>')
                with self.assertRaisesRegex(EditorNavigationError, msg):
                    self.submit()
                self.check_counts(0, 0)

    def test_native_reset_retry(self):
        self.setup_form("""<input type=time onblur="if(!window.once){
            window.once=1;setTimeout(()=>this.value='01:00',120)}">""")
        self.assertEqual(self.submit(), "success")
        self.check_counts(0, 1)

    def test_stop_requested_during_retry(self):
        self.setup_form(CLOCK.replace("RESET", "clock.value='01:00'"))
        log = self.bot.emit_log

        def stop_on_warning(level, message):
            log(level, message)
            if "自动重选" in message:
                self.bot.stop()

        self.bot.emit_log = stop_on_warning
        with self.assertRaises(TaskStoppedError):
            self.submit()
        self.check_counts(1, 0)
