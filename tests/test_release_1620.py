"""Offline only. Every browser request is intercepted, including the delete simulation."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import catalog, main, storage
from app.automator import FanqieAutomator
from test_release_163 import CONFIG, DRAFT_TAB, EDIT_PATH, THREE_FIELDS, URL, BOOK

B = dict(BOOK, id="fixture", can_create_chapter=True)
CH = dict(chapter_num=204, title="雷海伏杀", content="第一段\n第二段")
A = dict(draft_id="754322", chapter_num=204, title="第204章 雷海伏杀", word_count=200)
Z = dict(draft_id="754323", chapter_num=205, title="第205章 秋水", word_count=210)


class Titles(unittest.TestCase):
    def test_order_body_and_input(self):
        rows = [CH, dict(CH, chapter_num=203, title="  雷海伏杀 ")]
        result = catalog.plan_titles(rows, [], {}, [])
        self.assertEqual(result, [dict(CH, title="204"), rows[1]])
        self.assertEqual(CH["title"], "雷海伏杀")

    def test_history_draft_and_progress(self):
        for sources in [([], {}, ["第203章 雷海伏杀"]), ([A], {}, []),
                        ([], {"12":dict(status="in_review",title="雷海伏杀")}, [])]:
            self.assertEqual(catalog.plan_titles([CH], *sources)[0]["title"], "204")

    def test_excludes_self(self):
        rec = {"204":dict(status="success",mode="draft",title="雷海伏杀")}
        self.assertEqual(catalog.plan_titles([A], [A], rec, [], existing=True), [A])

    def test_block_number_repeat_or_occupied_replacement(self):
        for rows in ([CH, CH], [CH, dict(CH,chapter_num=205,title="２０４")]):
            with self.assertRaises(ValueError):
                catalog.plan_titles(rows, [], {}, ["第2章 雷海伏杀"])

    def test_refuse_unconfirmed_delete(self):
        req = main.DeleteDraftsRequest(book_id="fixture",fanqie_book_id="123456",book_name=B["book_name"],
                                       confirmed=False,drafts=[A])
        with patch.object(main.automator,"start_draft_delete") as job, self.assertRaises(main.HTTPException):
            main.delete_drafts(req)
        job.assert_not_called()

    def test_stale_and_busy(self):
        bot = FanqieAutomator()
        bot._draft_cache["fixture"] = [A]
        with patch.object(storage,"get_book",return_value=B):
            for rows in ([Z],[dict(A,word_count=1)],[A,A]):
                with self.assertRaises(ValueError):
                    bot.start_draft_delete("fixture","123456",B["book_name"],rows)
            with self.assertRaises(ValueError):
                bot.start_draft_delete("fixture","654321",B["book_name"],[A])
            bot._status.state = "running"
            with self.assertRaises(RuntimeError):
                bot.start_draft_delete("fixture","123456",B["book_name"],[A])


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires bundled browser")
class Browser(unittest.TestCase):
    def setUp(self):
        self.bot = FanqieAutomator()
        self.rows = [A,Z]
        self.removed, self.saved = [], []
        self.prompt = "确定删除该草稿吗？"
        self.extra = ""
        self.stuck = False
        self.heading = B["book_name"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj,key,val in [(storage,"PROGRESS_DIR",Path(tmp.name)),(storage,"get_book",lambda _:B),
                            (storage,"get_selectors",lambda:CONFIG),(self.bot,"_launch_persistent_context",self.launch)]:
            self.enterContext(patch.object(obj,key,val))

    def launch(self,p,headless):
        ctx = p.firefox.launch(headless=True).new_context(locale="zh-CN")
        def remove(key):
            self.removed.append(key)
            if not self.stuck:
                self.rows = [d for d in self.rows if d["draft_id"] != key]

        def save(n,t,body):
            self.saved.append((n,t,body))
            self.rows.append(dict(A,draft_id=str(800000+int(n)),title=f"第{n}章 {t}"))
        ctx.expose_function("removeOne",remove)
        ctx.expose_function("reportSave",save)
        def visit(route):
            if route.request.url == URL:
                html = f'<div class=book-name>{self.heading}</div>'
                html += '<table><tr><td>第203章 雷海伏杀</td><td>审核中</td></tr></table>'
                html += f'<button onclick="location.href=\'{EDIT_PATH}\'">新建章节</button>'
                html += DRAFT_TAB + '<section role=tabpanel id=mine hidden>'
                if self.rows:
                    html += "<table><tbody>"
                    for row in self.rows:
                        k = row["draft_id"]
                        path = EDIT_PATH.replace(A["draft_id"], k)
                        html += f"""<tr data-draft-id="{k}"><td>{row['title']}</td><td>{row['word_count']}</td>
                            <td><a href="{path}">编辑</a>
                            <button onclick="window.key='{k}';confirmBox.showModal()"><span>删除</span></button></td>
                            {self.extra}</tr>"""
                    html += "</tbody></table>"
                else:
                    html += "<p>草稿箱为空</p>"
                html += f"""</section><dialog id=confirmBox>{self.prompt}
                    <button onclick="removeOne(window.key).then(()=>confirmBox.close())">确认</button>
                    <button>取消</button></dialog>"""
            elif route.request.url.endswith(EDIT_PATH):
                html = THREE_FIELDS.replace('id=num value="1"','id=num value="204"').replace(
                    'id=heading value="1"','id=heading value="雷海伏杀"')
                html += """<div role=status id=receipt></div>
                   <button onclick="reportSave(num.value,heading.value,bodyText.innerText).then(()=>receipt.innerText='保存草稿成功')">存草稿</button>"""
            else:
                return route.abort()
            route.fulfill(content_type="text/html; charset=utf-8",body=html)
        ctx.route("**/*",visit)
        return ctx

    def finish(self,state):
        self.bot._worker_thread.join(50)
        self.assertFalse(self.bot._worker_thread.is_alive())
        self.assertEqual(self.bot.get_status()["state"],state,self.bot.get_logs())

    def delete(self,rows,state="error"):
        self.bot._draft_cache["fixture"] = [dict(d,edit_url="") for d in (A,Z)]
        self.bot.start_draft_delete("fixture","123456",B["book_name"],rows)
        self.finish(state)

    def test_batch_delete_preserves_public_record(self):
        storage.record_chapter_result("fixture",204,"雷海伏杀","draft","success")
        storage.record_chapter_result("fixture",205,"秋水","publish_now","success")
        self.delete([A,Z],"completed")
        self.assertEqual(self.removed,[A["draft_id"],Z["draft_id"]])
        self.assertEqual(self.bot.get_cached_drafts("fixture"),[])
        self.assertEqual(list(storage.get_book_progress("fixture")["records"]),["205"])

    def test_single(self):
        self.delete([Z],"completed")
        self.assertEqual(self.removed,[Z["draft_id"]])
        self.assertEqual(self.bot.get_cached_drafts("fixture"),[dict(A,edit_url="")])

    def test_wrong_book(self):
        self.heading = "其他作品"
        self.delete([A])
        self.assertEqual(self.removed,[])

    def test_wrong_dialog(self):
        self.prompt = "确认删除草稿《第205章 秋水》？"
        self.delete([A])
        self.assertEqual(self.removed,[])

    def test_moved_to_scheduled(self):
        self.extra = "<td>待发布 2026-12-20</td>"
        self.delete([A])
        self.assertEqual(self.removed,[])

    def test_ambiguous(self):
        self.rows = [A,A]
        self.delete([A])
        self.assertEqual(self.removed,[])

    def test_missed_receipt_no_repeat(self):
        self.stuck = True
        self.delete([A,Z])
        self.assertEqual(self.removed,[A["draft_id"]])

    def test_local_publish_final_title_and_progress(self):
        self.rows = []
        sent = []
        def publish(chapter, **kwargs):
            sent.append(chapter)
            return "success"
        with patch.object(self.bot, "_process_single_chapter", side_effect=publish):
            self.bot.start_batch("fixture",[CH],"publish_now",False,0,0)
            self.finish("completed")
        self.assertEqual(sent,[dict(CH,title="204")])
        self.assertEqual(storage.get_book_progress("fixture")["records"]["204"]["title"],"204")

    def test_txt_new_title_and_readback(self):
        self.rows = []
        self.bot.start_batch("fixture",[CH],"draft",False,0,0,import_target=("123456",B["book_name"]))
        self.finish("completed")
        self.assertEqual(self.saved[0][:2],("204","204"))
        self.assertEqual(self.saved[0][2].split(),CH["content"].split())
        self.assertEqual(storage.get_book_progress("fixture")["records"]["204"]["title"],"204")

    def schedule(self,trial):
        checked = []
        def modal(page,chapter,**kwargs):
            checked.append((page.locator("#heading").input_value(),chapter["title"],page.locator("#bodyText").inner_text()))
            return "dry_run" if trial else "success"
        self.bot._draft_cache["fixture"] = [A,Z]
        with patch.object(self.bot,"_complete_publish_modal",side_effect=modal):
            self.bot.start_draft_schedule_batch("fixture",[A],trial,0,0)
            self.finish("completed")
        self.assertEqual(checked,[("雷海伏杀",A["title"],"a") if trial else ("204","第204章 204","a")])

    def test_draft_rename_after_original_verified(self):
        self.schedule(False)
        self.assertEqual(storage.get_book_progress("fixture")["records"]["204"]["title"],"第204章 204")

    def test_dry_does_not_rename(self):
        self.schedule(True)
