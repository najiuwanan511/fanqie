"""Offline chapters table: never submit a second time on a missed receipt."""
import copy
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import storage
from app.automator import FanqieAutomator, _published_row, _china_now
from test_release_163 import BOOK, CONFIG, URL, EDIT_PATH, THREE_FIELDS
from test_draft_book_identity import SETTINGS

NOW = datetime(2026, 12, 15, 21, 45, 25)
ROW = ["第37章 三更", "2312", "0", "已发布", "2026-12-15 21:45", "编辑"]
TARGET = dict(BOOK, id="fixture")
CH = dict(chapter_num=37, title="三更", content="仅供离线测试。")


class RowChecks(unittest.TestCase):
    def test_unique_visible_result(self):
        for title in ("第37章 三更", "第 37 章\n三更", "第37章三更"):
            row = [title, *ROW[1:]]
            self.assertEqual(_published_row([row], 37, "三更", NOW, NOW), ("已发布", ROW[4]))

    def test_no_guessing_on_missing_duplicate_partial_or_wrong_state(self):
        for rows in ([], [ROW, ROW], [ROW, ["第37章 另一篇", *ROW[1:]]],
                     [["第137章 三更", *ROW[1:]]], [["第37章 三更续", *ROW[1:]]],
                     [[ROW[0], "审核失败", ROW[4]], ["第36章 前章", "已发布", ROW[4]]],
                     [[ROW[0], "待发布", ROW[4]]], [[ROW[0], "已发布", "2026-12-15 21:46"]],
                     [[ROW[0], "已发布", "2026-12-15 21:44"]], [[ROW[0], "已发布", "—"]]):
            with self.subTest(rows=rows):
                self.assertIsNone(_published_row(rows,37,"三更",NOW,NOW))

    def test_manual_can_confirm_historical_result(self):
        self.assertEqual(_published_row([ROW],37,"三更",None,NOW.replace(day=16)),("已发布", ROW[4]))

    def test_reject_previously_published_or_uncertain_before_start(self):
        bot = FanqieAutomator()
        for state in ("success","uncertain","in_review"):
            saved = {"records":{"37":dict(status=state,mode="publish_now")}}
            with patch.object(storage,"get_book",return_value=TARGET), \
                    patch.object(storage,"get_book_progress",return_value=saved), self.assertRaises(ValueError):
                bot.start_batch("fixture",[CH],"publish_now",False)
            self.assertIsNone(bot._worker_thread)


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires bundled browser")
class ChapterList(unittest.TestCase):
    def exercise(self, case):
        bot=FanqieAutomator()
        clicks=[]
        visits=[]
        opened=[]
        cfg=copy.deepcopy(CONFIG)
        cfg["timeouts_ms"]["after_submit_wait"]=200
        def launch(p,headless):
            browser=p.firefox.launch(headless=True)
            ctx=browser.new_context(locale="zh-CN")
            ctx.expose_function("reportClick",lambda n: clicks.append(n))
            def fixture(route):
                if route.request.url==URL:
                    visits.append(1)
                    html=f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
                    if clicks and len(visits)>2:
                        ts=_china_now().strftime("%Y-%m-%d %H:%M")
                        html+=f"<table><tr><td>第37章 三更</td><td>2312</td><td>0</td><td>已发布</td><td>{ts}</td><td>编辑</td></tr></table>"
                        if case=="wrong_name":
                            html+="<div class=book-name>其他作品</div>"
                        if case=="wrong_id":
                            html+="<script>history.replaceState({},'', '/main/writer/chapter-manage/654321')</script>"
                    elif case=="missing":
                        html+="<div>暂无章节</div>"
                elif route.request.url=="https://fanqienovel.com"+EDIT_PATH:
                    opened.append(1)
                    script="reportClick(num.value);if(num.value==='38') notice.textContent='发布成功'"
                    html=THREE_FIELDS+"<div id=notice role=status></div>"+SETTINGS.replace("window.confirmClicks++",script)
                else:
                    return route.abort()
                route.fulfill(content_type="text/html; charset=utf-8",body=html)
            ctx.route("**/*",fixture)
            return ctx
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage,"PROGRESS_DIR",Path(tmp)), \
                patch.object(storage,"get_book",return_value=TARGET), \
                patch.object(storage,"get_selectors",return_value=cfg), \
                patch.object(bot,"_launch_persistent_context",side_effect=launch):
            bot.start_batch("fixture",[CH,dict(CH,chapter_num=38,title="下一章")],"publish_now",False,0,0)
            bot._worker_thread.join(50)
            self.assertFalse(bot._worker_thread.is_alive())
            st=bot.get_status()
            prog=storage.get_book_progress("fixture")
            if case=="ok":
                self.assertEqual((st["state"],st["succeeded"],clicks),("completed",2,["37","38"]),bot.get_logs())
                self.assertEqual(prog["last_submitted_chapter"],38)
                self.assertEqual(prog["records"]["37"]["status"],"success")
                self.assertEqual((len(opened),len(visits)),(2,4))
            else:
                self.assertEqual((st["state"],clicks,len(opened)),("uncertain",["37"],1),bot.get_logs())
                self.assertIsNone(prog["last_submitted_chapter"])
                self.assertEqual(prog["records"]["37"]["status"],"uncertain")
                self.assertNotIn("38",prog["records"])

    def test_refresh_then_continue_one_confirmation_per_chapter(self):
        self.exercise("ok")

    def test_wrong_book_name_stops_batch(self):
        self.exercise("wrong_name")

    def test_wrong_book_id_stops_batch(self):
        self.exercise("wrong_id")
