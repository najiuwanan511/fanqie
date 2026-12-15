"""Offline immediate publication: acceptance is not the same as public visibility."""
import copy
from datetime import datetime
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from app import storage
from app.automator import FanqieAutomator, SubmissionUncertainError, _china_now, _published_row
from test_draft_book_identity import SETTINGS
from test_release_163 import BOOK, CONFIG, EDIT_PATH, THREE_FIELDS, URL


RECEIPT = "已提交，预计1小时内完成审核"
BOOK_FIXTURE = dict(BOOK, id="fixture")
CHAPTER = dict(chapter_num=39, title="三连箭", content="本地模拟。")


class ReviewRows(unittest.TestCase):
    def test_review_with_no_word_count(self):
        now = datetime(2026, 12, 15, 22, 17, 32)
        stamp = "2026-12-15 22:17"
        row = ["第39章 三连箭", "-", "0", "审核中", stamp, ""]
        prev = ["第38章 西厢屋顶", "2103", "0", "已发布", "2026-12-15 22:14", "编辑"]
        self.assertEqual(_published_row([row, prev], 39, "三连箭", now, now), ("审核中", stamp))
        for rows in ([row, row], [row + ["已发布"]], [prev], [["第39章 别篇", *row[1:]]],
                     [[row[0], "审核中", prev[4]]], [[row[0], "审核中", "2026-12-15 22:18"]],
                     [[row[0], "审核中", "-"]], [[row[0], "审核未通过", stamp]],
                     [[row[0], "待发布", stamp]], [[row[0], "待审核", stamp]]):
            with self.subTest(rows=rows):
                self.assertIsNone(_published_row(rows, 39, "三连箭", now, now))

    def test_stop_during_delay_is_not_retryable(self):
        bot = FanqieAutomator()
        with patch.object(storage, "record_chapter_result"), \
                patch.object(bot, "_sleep_with_control", side_effect=lambda _: bot.stop()), \
                patch.object(bot, "_launch_persistent_context") as launch:
            with self.assertRaisesRegex(SubmissionUncertainError, "停止自动核对"):
                bot._recheck_submission(None, "fixture", BOOK_FIXTURE, CHAPTER, _china_now())
            launch.assert_not_called()


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires bundled browser")
class ReviewBrowser(unittest.TestCase):
    def test_stale_error_and_non_immediate_receipts_do_not_count(self):
        from playwright.sync_api import sync_playwright
        bot = FanqieAutomator()
        with sync_playwright() as pw:
            browser = pw.firefox.launch(headless=True)
            page = browser.new_page()
            for mode, before, text, cls in (
                ("scheduled", "", RECEIPT, ""), ("draft", "", RECEIPT, ""),
                ("publish_now", RECEIPT, RECEIPT, ""), ("publish_now", "", RECEIPT, "arco-message-error"),
                ("publish_now", "", RECEIPT + "失败", ""), ("publish_now", "", "审核中", ""),
                ("publish_now", "", "已提交", "")):
                with self.subTest(mode=mode, text=text, cls=cls):
                    page.set_content(f'<div role="status" class="{cls}">{before}</div>')
                    bot._start_receipt_observer(page, mode)
                    page.evaluate("() => window.__fpReceipt.arm()")
                    page.locator("div").evaluate("(el,t) => el.textContent=t", text)
                    self.assertEqual(page.evaluate("() => window.__fpReceipt.receipt"), "")
            browser.close()

    def exercise(self, case):
        bot = FanqieAutomator()
        real_delay = case == "delayed" and os.getenv("FANQIE_REAL_DELAY") == "1"
        if not real_delay:
            bot._RECHECK_OFFSETS = (0, 0)
        cfg = copy.deepcopy(CONFIG)
        cfg["timeouts_ms"]["after_submit_wait"] = 200
        clicks, reads, launches = [], [], []

        def launch(p, headless):
            launches.append(1)
            independent = len(launches) == 2
            ctx = p.firefox.launch(headless=True).new_context(locale="zh-CN")
            ctx.expose_function("clicked", lambda n: clicks.append((n, time.monotonic())))

            def fixture(route):
                if route.request.method != "GET":
                    return route.abort()
                if route.request.url == URL:
                    html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
                    if clicks and len(clicks) == 1:
                        elapsed = time.monotonic() - clicks[0][1]
                        reads.append((independent, elapsed))
                        if case == "row" or (case == "delayed" and independent and
                                             (elapsed >= 55 if real_delay else len(reads) >= 5)):
                            ts = _china_now().strftime("%Y-%m-%d %H:%M")
                            html += ("<table><tr><td>第39章 三连箭</td><td>-</td><td>0</td>"
                                     f"<td>审核中</td><td>{ts}</td><td></td></tr></table>")
                elif route.request.url == "https://fanqienovel.com" + EDIT_PATH and not independent:
                    event = "clicked(num.value);if(num.value==='40') notice.textContent='发布成功';"
                    if case == "toast":
                        event += f"else {{notice.textContent='{RECEIPT}';setTimeout(()=>notice.remove(),60)}}"
                    html = THREE_FIELDS + "<div class=arco-message id=notice></div>"
                    html += SETTINGS.replace("window.confirmClicks++", event)
                else:
                    return route.abort()
                route.fulfill(content_type="text/html; charset=utf-8", body=html)
            ctx.route("**/*", fixture)
            return ctx

        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, "PROGRESS_DIR", Path(tmp)), \
                patch.object(storage, "get_book", return_value=BOOK_FIXTURE), \
                patch.object(storage, "get_selectors", return_value=cfg), \
                patch.object(bot, "_launch_persistent_context", side_effect=launch):
            bot.start_batch("fixture", [CHAPTER, dict(CHAPTER, chapter_num=40, title="下一章")],
                            "publish_now", False, 0, 0)
            bot._worker_thread.join(125 if real_delay else 55)
            self.assertFalse(bot._worker_thread.is_alive())
            status = bot.get_status()
            prog = storage.get_book_progress("fixture")
            if real_delay:
                print("Read offsets (independent, seconds):", [(v, round(t, 1)) for v, t in reads])
                print("Confirmations:", [n for n, _ in clicks], "state:", status["state"])
            nums = [n for n, _ in clicks]
            if case == "missing":
                self.assertEqual((status["state"], nums), ("uncertain", ["39"]), bot.get_logs())
                self.assertIsNone(prog["last_submitted_chapter"])
                self.assertEqual(prog["records"]["39"]["status"], "uncertain")
                self.assertNotIn("40", prog["records"])
                self.assertEqual(len(reads), 5)
                return
            self.assertEqual((status["state"], status["succeeded"], nums),
                             ("completed", 2, ["39", "40"]), bot.get_logs())
            self.assertEqual(prog["records"]["39"]["status"], "in_review")
            self.assertEqual(prog["records"]["40"]["status"], "success")
            self.assertEqual(prog["last_submitted_chapter"], 40)
            if case == "delayed":
                self.assertEqual(len(launches), 2)
                self.assertTrue(reads[-2][0])
                if real_delay:
                    self.assertGreaterEqual(reads[-2][1], 55)
            else:
                self.assertEqual(len(launches), 1)
                # One additional visit opens the next editor.
                self.assertEqual(len(reads), 1 if case == "toast" else 2)

    def test_short_review_toast_continues(self):
        self.exercise("toast")

    def test_review_row_continues(self):
        self.exercise("row")

    def test_independent_context_after_delayed_sync(self):
        self.exercise("delayed")

    def test_exhausted_delays_never_resubmit(self):
        self.exercise("missing")
