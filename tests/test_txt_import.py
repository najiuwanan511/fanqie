"""Draft-only TXT workflow. Files and writer pages are local fixtures only."""
import asyncio
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import UploadFile, HTTPException
from pydantic import ValidationError
from app import main, storage, txt_import
from app.automator import FanqieAutomator
from test_release_163 import BOOK, CONFIG, DRAFT_TAB, EDIT_PATH, THREE_FIELDS, URL

BOOK_INFO = dict(BOOK, id="fixture", can_create_chapter=True)
TARGET = dict(book_id="fixture", book_name=BOOK["book_name"], fanqie_book_id=BOOK["fanqie_book_id"])
CH = dict(chapter_num=181, title="渡口", content="第一段\n\n第二段")


class TxtTests(unittest.TestCase):
    def test_merged_encodings_preserve_text(self):
        for enc in ("utf8","utf-8-sig","gbk","gb18030","utf-16"):
            with self.subTest(enc=enc):
                data = "第一百八十一章 渡口\r\n第一段\r\n\r\n第二段\r\n第182章风起\r\n　　甲。\r\n"
                found = txt_import.preview_file("稿件.TXT", data.encode(enc))
                self.assertEqual([{k:r[k] for k in CH} for r in found],
                                 [CH,dict(chapter_num=182,title="风起",content="　　甲。")])

    def test_multiple_files_numeric_order(self):
        def file(name,data):
            return UploadFile(file=io.BytesIO(data.encode()),filename=name)
        rows = asyncio.run(main.preview_txt([file("12-甲.txt","甲"),file("第2章 乙.txt","乙")]))
        self.assertEqual([(r["chapter_num"],r["title"]) for r in rows["chapters"]],[(2,"乙"),(12,"甲")])

    def test_missing_number_requires_manual_entry(self):
        r = txt_import.preview_file("渡口.txt","正文".encode())[0]
        self.assertIsNone(r["chapter_num"])
        with self.assertRaises(ValueError):
            txt_import.validate([r])
        self.assertEqual(txt_import.preview_file("182.txt",b"a")[0]["title"],"")

    def test_bad_input(self):
        for name,raw in (("a.pdf",b"text"),("a.txt",b"\0"),("a.txt",b""),
                         ("a.txt","第2章 空章".encode()),("a.txt","前文\n第1章 甲\n乙".encode())):
            with self.subTest(name=name, raw=raw), self.assertRaises(ValueError):
                txt_import.preview_file(name,raw)

    def test_not_a_publish_endpoint(self):
        for extra in ({"mode":"publish_now"},{"dry_run":False},{"scheduled_at":"2099-01-01"}):
            with self.assertRaises(ValidationError):
                main.TxtDraftRequest(**TARGET,chapters=[CH],**extra)
        with patch.object(main.automator,"start_batch",return_value={}) as start:
            main.import_txt(main.TxtDraftRequest(**TARGET,chapters=[dict(CH,chapter_num=182),CH]))
            self.assertEqual(start.call_args.kwargs["mode"],"draft")
            self.assertFalse(start.call_args.kwargs["dry_run"])
            self.assertEqual(start.call_args.kwargs["chapters"][0],CH)

    def test_target_and_invalid_rows_block_before_start(self):
        for seq in ([CH,CH],[dict(CH,title=" ")],[dict(CH,content="\n")]):
            with patch.object(main.automator,"start_batch") as start, self.assertRaises(HTTPException):
                main.import_txt(main.TxtDraftRequest(**TARGET,chapters=seq))
            start.assert_not_called()
        with patch.object(storage,"get_book",return_value=BOOK_INFO):
            for target in (("12",BOOK["book_name"]),("123456","另一本")):
                with self.assertRaises(ValueError):
                    FanqieAutomator().start_batch("fixture",[CH],"draft",False,import_target=target)

    def test_conflicts_and_false_matches(self):
        row=dict(chapter_num=181,title="第181章 渡口",draft_id="654321")
        for drafts,records in (([row],{}),([],{"181":{"status":"in_review"}}),([],{"181":{"status":"success"}})):
            with self.assertRaises(ValueError):
                txt_import.check_conflicts([CH],drafts,records)
        self.assertTrue(txt_import.is_new_draft(CH,[],[row]))
        for after in ([],[row,row],[dict(row,title="第181章 另一稿")]):
            self.assertFalse(txt_import.is_new_draft(CH,[],after))
        self.assertFalse(txt_import.is_new_draft(CH,[row],[row]))


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires bundled browser")
class TxtDraftFlow(unittest.TestCase):
    def exercise(self, case):
        bot=FanqieAutomator()
        saved=[]
        opened=[]
        publish=[]
        def launch(p,headless):
            browser=p.firefox.launch(headless=True)
            ctx=browser.new_context(locale="zh-CN")
            def save(num, title, body):
                saved.append((num,title,body))
            ctx.expose_function("reportSaved",save)
            ctx.expose_function("reportPublished",lambda:publish.append(1))
            def fixture(route):
                url=route.request.url
                if url==URL:
                    rows = list(saved) if case != "missing" else []
                    if case == "existing": rows=[("181","已存在","正文")]
                    panel = "<div>草稿箱为空</div>"
                    if rows:
                        panel = "<table><tbody>"+"".join(
                            f'<tr data-draft-id="{750000+i}"><td>第{n}章 {t}</td><td>10</td><td><button>编辑</button></td></tr>'
                            for i,(n,t,_) in enumerate(rows))+"</tbody></table>"
                    html=(f'<button onclick="location.href=\'{EDIT_PATH}\'">新建章节</button>'+DRAFT_TAB+
                          '<section role=tabpanel id=mine hidden>'+panel+'</section>')
                elif url.endswith(EDIT_PATH):
                    opened.append(1)
                    html=THREE_FIELDS+"""<div role=status id=receipt></div>
                    <button onclick="reportSaved(num.value,heading.value,bodyText.innerText).then(()=>receipt.innerText='保存草稿成功')">存草稿</button>
                    <button onclick="reportPublished()">下一步</button>"""
                    if case=="no_receipt":
                        html=html.replace("保存草稿成功","")
                else:
                    return route.abort()
                route.fulfill(content_type="text/html; charset=utf-8",body=html)
            ctx.route("**/*",fixture)
            return ctx
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage,"PROGRESS_DIR",Path(tmp)), \
                patch.object(storage,"get_book",return_value=BOOK_INFO), \
                patch.object(storage,"get_selectors",return_value=CONFIG), \
                patch.object(bot,"_launch_persistent_context",side_effect=launch):
            bot.start_batch("fixture",[CH,dict(CH,chapter_num=182,title="江南")],"draft",False,0,0,
                            import_target=("123456",BOOK["book_name"]))
            bot._worker_thread.join(55)
            self.assertFalse(bot._worker_thread.is_alive())
            st=bot.get_status()
            self.assertEqual(publish,[])
            if case=="existing":
                self.assertEqual((st["state"],opened,saved),("error",[],[]),bot.get_logs())
                self.assertIn("已有章号",st["alarm_message"])
            elif case=="missing":
                self.assertEqual((st["state"],len(saved),st["succeeded"]),("uncertain",1,0),bot.get_logs())
            else:
                self.assertEqual((st["state"],st["succeeded"]),("completed",2),bot.get_logs())
                self.assertEqual([s[:2] for s in saved],[("181","渡口"),("182","江南")])
                self.assertEqual(len(bot.get_cached_drafts("fixture")),2)
                progress=storage.get_book_progress("fixture")
                self.assertEqual(progress["records"]["181"]["mode"],"draft")
                self.assertIsNone(progress["last_submitted_chapter"])

    def test_two_chapters(self):
        self.exercise("normal")

    def test_conflict_stops_before_editor(self):
        self.exercise("existing")

    def test_no_receipt_uses_readback_not_second_save(self):
        self.exercise("no_receipt")

    def test_missing_draft_stops_batch(self):
        self.exercise("missing")
