"""Firefox fixture for the two distinct dialogs in the publish flow."""
import copy
import os
import unittest
from unittest.mock import patch

from app.automator import EditorNavigationError, FanqieAutomator, TaskStoppedError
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

    def run_modal(self, automator=None, **kwargs):
        bot = automator or FanqieAutomator()
        return bot._complete_publish_modal(self.page, BOOK, CHAPTER, "scheduled", True, "", self.cfg, **kwargs)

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

    def test_full_check_dialog_detaches_between_reads(self):
        """Site unmounts the visible check dialog before a second locator call."""
        from playwright.sync_api import Locator

        self.prepare(action="")
        is_visible, evaluate_all = Locator.is_visible, Locator.evaluate_all
        removed = []

        def transition():
            if not removed and self.page.evaluate("window.full === 1"):
                self.page.evaluate(
                    "const next = settings; checking.remove(); next.remove(); "
                    "setTimeout(() => { document.body.append(next); next.showModal(); }, 950)"
                )
                removed.append(True)

        def old_read(locator, *args, **kwargs):
            result = is_visible(locator, *args, **kwargs)
            if result and ".arco-modal, .byte-modal, .ant-modal" in str(locator):
                transition()
            return result

        def snapshot_read(locator, *args, **kwargs):
            result = evaluate_all(locator, *args, **kwargs)
            if ".arco-modal, .byte-modal, .ant-modal" in str(locator):
                transition()
            return result

        with patch.object(Locator, "is_visible", old_read), patch.object(Locator, "evaluate_all", snapshot_read):
            self.assertEqual(self.run_modal(allow_full_check=True), "dry_run")
        self.assertEqual(removed, [True])
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_full_check_never_falls_back_to_basic(self):
        self.prepare(attr="disabled")
        with self.assertRaisesRegex(EditorNavigationError, "全面检测.*不可用"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_content_check_timeout_does_not_repeat_full_click(self):
        self.prepare(action="")
        with self.assertRaisesRegex(EditorNavigationError, "已请求全面检测.*未出现唯一的发布设置.*未提交"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_unrelated_dialog_is_reported_without_click(self):
        self.prepare(title="官网拦截示例")
        with self.assertRaisesRegex(EditorNavigationError, "官网拦截示例"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [0, 0, 0])


    def test_spinner_and_overlap_wait_for_single_rebuilt_settings(self):
        self.prepare(action=(
            "checking.close(); checking.remove(); "
            "const spinner = document.createElement('div'); spinner.setAttribute('role','dialog'); "
            "spinner.innerHTML = '<h1>正在检测</h1>'; document.body.append(spinner); "
            "const next = settings.cloneNode(true); settings.remove(); document.body.append(next); "
            "setTimeout(() => next.show(), 300); setTimeout(() => spinner.remove(), 1050)"
        ))
        self.assertEqual(self.run_modal(allow_full_check=True), "dry_run")
        self.assertEqual(self.counts(), [1, 0, 0])
        self.assertEqual(self.page.locator("input[type=time]").input_value(), "00:01")

    def test_multiple_publish_settings_wait_then_stop(self):
        self.prepare(action=(
            "checking.remove(); settings.show(); const duplicate = settings.cloneNode(true); "
            "duplicate.id='duplicate'; document.body.append(duplicate)"
        ))
        with self.assertRaisesRegex(EditorNavigationError, "发布设置、发布设置.*未提交"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [1, 0, 0])
        self.assertEqual(self.page.locator("#settings input[type=date]").input_value(), "")

    def test_duplicate_detection_does_not_consume_a_check(self):
        self.prepare()
        self.page.evaluate("""() => {
            checking.show();
            const duplicate = checking.cloneNode(true);
            duplicate.id = 'duplicate-check';
            document.body.append(duplicate);
        }""")
        with self.assertRaisesRegex(EditorNavigationError, "请选择内容检测方式、请选择内容检测方式.*未提交"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_stop_during_detection_wait_never_confirms(self):
        self.prepare(action="checking.remove(); setTimeout(() => settings.show(), 450)")
        bot = FanqieAutomator()
        log = bot.emit_log

        def stop_after_full(level, message):
            log(level, message)
            if "已按本次授权请求" in message:
                bot.stop()

        with patch.object(bot, "emit_log", stop_after_full):
            with self.assertRaises(TaskStoppedError):
                self.run_modal(automator=bot, allow_full_check=True)
        self.assertEqual(self.counts(), [1, 0, 0])
        self.assertEqual(self.page.locator("input[type=date]").input_value(), "")

    def test_detection_in_editor_frame_settings_in_parent(self):
        self.page.set_content(
            "<script>window.submits=0;</script><iframe title=editor></iframe>" + SETTINGS
        )
        inner = self.page.locator("iframe").element_handle().content_frame()
        inner.set_content(
            "<script>window.full=0;window.basic=0;</script>"
            "<button onclick='checking.showModal()'>下一步</button>"
            + CHECK.replace("FULL_ATTR", "").replace(
                "FULL_ACTION", "checking.remove(); setTimeout(() => parent.settings.showModal(), 700)"
            )
        )
        self.assertEqual(self.run_modal(allow_full_check=True, editor_scope=inner), "dry_run")
        self.assertEqual(inner.evaluate("[window.full,window.basic]"), [1, 0])
        self.assertEqual(self.page.evaluate("window.submits"), 0)

    def test_replaced_settings_after_readback_stops(self):
        self.prepare()

        def replace_settings():
            self.page.evaluate("""() => {
                const next = settings.cloneNode(true);
                settings.remove();
                document.body.append(next);
            }""")

        with self.assertRaisesRegex(EditorNavigationError, "发布设置在核对后发生变化.*未提交"):
            self.run_modal(allow_full_check=True, verify_text=replace_settings)
        self.assertEqual(self.counts(), [1, 0, 0])

    def prepare_spelling(self, body="检测到你还有错别字未修改，是否确定提交？",
                         action="typo.close();checking.showModal()", extra=""):
        check = CHECK.replace("FULL_ATTR", "").replace("FULL_ACTION", "checking.close();settings.showModal()")
        self.page.set_content("""<script>window.full=window.basic=window.submits=window.notices=0</script>
          <button onclick="typo.showModal()">下一步</button>
          <dialog id=typo class="arco-modal auto-editor-error-modal publish-modal-confirm global-confirm-modal">
          <div class=arco-modal-title>发布提示</div><div>BODY</div>
          <button>取消</button><button onclick="window.notices++;ACTION">提交</button>EXTRA
          <button aria-label=Close></button></dialog>""".replace("BODY", body).replace(
              "ACTION", action).replace("EXTRA", extra) + check + SETTINGS)

    def test_spelling_then_full_check_and_settings_dry(self):
        self.prepare_spelling()
        self.assertEqual(self.run_modal(allow_typo_continue=True, allow_full_check=True), "dry_run")
        self.assertEqual(self.page.evaluate("window.notices"), 1)
        self.assertEqual(self.counts(), [1, 0, 0])

    def test_spelling_then_full_and_single_real_branch_confirmation(self):
        self.prepare_spelling()
        self.page.evaluate("""() => {
          const note = document.createElement('div');
          note.setAttribute('role','alert');
          document.body.appendChild(note);
          settings.lastElementChild.addEventListener('click',()=>note.innerText='定时发布成功');
        }""")
        self.cfg["timeouts_ms"]["scheduled_receipt_wait"] = 1500
        result = FanqieAutomator()._complete_publish_modal(
            self.page, BOOK, CHAPTER, "scheduled", False, "", self.cfg,
            allow_typo_continue=True, allow_full_check=True)
        self.assertEqual(result, "success")
        self.assertEqual(self.page.evaluate("window.notices"), 1)
        self.assertEqual(self.counts(), [1, 0, 1])

    def test_spelling_permission_independent_of_full_check(self):
        self.prepare_spelling()
        with self.assertRaisesRegex(EditorNavigationError, "错别字提示按原稿继续"):
            self.run_modal(allow_full_check=True)
        self.assertEqual(self.page.evaluate("window.notices"), 0)
        self.assertEqual(self.counts(), [0, 0, 0])
        self.prepare_spelling()
        with self.assertRaisesRegex(EditorNavigationError, "允许全面检测"):
            self.run_modal(allow_typo_continue=True)
        self.assertEqual(self.page.evaluate("window.notices"), 1)
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_other_notice_and_duplicate_submit_never_clicked(self):
        for options in (dict(body="检测到你还有错别字未修改，是否确定提交？另有内容风险。"),
                        dict(extra='<button onclick="window.notices++">提交</button>')):
            with self.subTest(options=options):
                self.prepare_spelling(**options)
                with self.assertRaisesRegex(EditorNavigationError, "发布提示"):
                    self.run_modal(allow_typo_continue=True, allow_full_check=True)
                self.assertEqual(self.page.evaluate("window.notices"), 0)
                self.assertEqual(self.counts(), [0, 0, 0])

    def test_repeated_spelling_dialog_not_clicked_twice(self):
        self.prepare_spelling(action="typo.close();typo.showModal()")
        with self.assertRaisesRegex(EditorNavigationError, "未重复点击"):
            self.run_modal(allow_typo_continue=True, allow_full_check=True)
        self.assertEqual(self.page.evaluate("window.notices"), 1)
        self.assertEqual(self.counts(), [0, 0, 0])

    def test_stale_spelling_dialog_not_clicked(self):
        self.prepare_spelling()
        self.page.evaluate("typo.showModal()")
        with self.assertRaisesRegex(EditorNavigationError, "发布提示"):
            self.run_modal(allow_typo_continue=True, allow_full_check=True)
        self.assertEqual(self.page.evaluate("window.notices"), 0)
        self.assertEqual(self.counts(), [0, 0, 0])
