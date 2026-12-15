import copy
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from app.automator import (AntiMixupError, EditorNavigationError, FanqieAutomator, SubmissionUncertainError, TaskStoppedError,
                          _draft_pages, _open_verified_drafts, _probe_book_chapters, _wait_draft_rows)
from app import catalog, scheduler

CONFIG = json.loads((Path(__file__).resolve().parents[1] / "config" / "selectors.json").read_text(encoding="utf-8"))
URL = "https://fanqienovel.com/main/writer/chapter-manage/123456"
BOOK = {"writer_url": URL, "fanqie_book_id": "123456", "book_name": "本地测试", "use_ai": False}
DRAFT_TAB = """<button role=tab aria-selected=false aria-controls=mine
 onclick="this.setAttribute('aria-selected','true');document.querySelector('#mine').hidden=false">草稿箱 (1篇)</button>"""
EDIT_PATH = "/main/writer/123456/publish/754322?enter_from=newchapter_1"
THREE_FIELDS = """<header><span class=book-name>本地测试</span><input type=search aria-label=搜索></header>
<section style="padding:40px"><div style="display:flex;align-items:center;gap:10px">
<span>第</span><input id=num value="1" style="width:48px"><span>章</span>
<input id=heading value="1" style="width:350px"></div>
<article id=bodyText contenteditable=true style="min-height:180px;margin-top:20px;padding:6px">a</article></section>"""


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class TestRelease163(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.firefox.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.context = self.browser.new_context(locale="zh-CN")
        self.html = ""
        self.routes = {}
        self.context.route("**/*", self.fixture)
        self.page = self.context.new_page()

    def tearDown(self):
        self.context.close()

    def fixture(self, route):
        html = self.html if route.request.url == URL else self.routes.get(route.request.url)
        if html is None:
            return route.abort()
        return route.fulfill(content_type="text/html; charset=utf-8", body="<meta charset=utf-8>" + html)

    def test_new_chapter_three_unlabelled_fields_with_a_as_body(self):
        origin = "https://fanqienovel.com"
        self.html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
        self.routes[origin + EDIT_PATH] = THREE_FIELDS + """<button onclick="window.sent=true">存草稿</button>"""
        worker = FanqieAutomator()
        chapter = dict(chapter_num=11, title="乱石坡", content="第一段\n\n第二段")
        self.assertEqual(worker._process_single_chapter(self.page, BOOK, chapter, "draft", True, "", CONFIG), "dry_run")
        self.assertEqual(self.page.locator("#num").input_value(), "11")
        self.assertEqual(self.page.locator("#heading").input_value(), "乱石坡")
        self.assertIn("第一段", self.page.locator("#bodyText").inner_text())
        self.assertIn("第二段", self.page.locator("#bodyText").inner_text())
        self.assertEqual(self.page.locator("[type=search]").input_value(), "")
        self.assertIsNone(self.page.evaluate("window.sent"))

    def test_panel_titles_do_not_block_verified_new_chapter(self):
        self.html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
        tip = '<div class="idea-header"><span class="title">想要更准确的卡文灵感？试试添加更多设定</span></div>'
        original = '<span class=book-name>本地测试</span>'
        for header in (tip, tip.replace("卡文灵感", "剧情建议"), tip + original,
                       tip.replace('class="title"', 'class="book-name"')):
            with self.subTest(header=header):
                self.routes["https://fanqienovel.com" + EDIT_PATH] = THREE_FIELDS.replace(original, header) + (
                    '<button onclick="window.sent=true">存草稿</button>')
                result = FanqieAutomator()._process_single_chapter(
                    self.page, BOOK, dict(chapter_num=21, title="测试", content="测试正文"), "draft", True, "", CONFIG)
                self.assertEqual(result, "dry_run")
                self.assertEqual(self.page.evaluate("[num.value,heading.value,bodyText.innerText,!!window.sent]"),
                                 ["21", "测试", "测试正文", False])

    def test_matching_id_does_not_override_conflicting_explicit_name(self):
        self.html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
        self.routes["https://fanqienovel.com" + EDIT_PATH] = THREE_FIELDS + (
            '<span data-book-name="另一本书">作品</span><button onclick="window.sent=true">存草稿</button>')
        with self.assertRaisesRegex(AntiMixupError, "页面书名不一致"):
            FanqieAutomator()._process_single_chapter(
                self.page, BOOK, dict(chapter_num=21, title="测试", content="测试正文"), "draft", False, "", CONFIG)
        self.assertEqual(self.page.evaluate("[num.value,heading.value,bodyText.innerText,!!window.sent]"),
                         ["1", "1", "a", False])

    def test_unverified_editor_with_only_an_unrelated_heading_stops(self):
        path = "/main/writer/unknown"
        self.html = f"""<button onclick="location.href='{path}'">新建章节</button>"""
        self.routes["https://fanqienovel.com" + path] = THREE_FIELDS.replace(
            '<span class=book-name>本地测试</span>', '<div class=idea-header><span class=title>提示</span></div>')
        with self.assertRaisesRegex(AntiMixupError, "未能.*读取到书名"):
            FanqieAutomator()._process_single_chapter(
                self.page, BOOK, dict(chapter_num=21, title="测试", content="测试正文"), "draft", False, "", CONFIG)
        self.assertEqual(self.page.locator("#bodyText").inner_text(), "a")

    def test_book_changes_after_fill_stops_before_save(self):
        self.html = f"""<button onclick="location.href='{EDIT_PATH}'">新建章节</button>"""
        self.routes["https://fanqienovel.com" + EDIT_PATH] = THREE_FIELDS + """
            <script>bodyText.onblur=()=>document.querySelector('.book-name').innerText='另一本书'</script>
            <button onclick="window.sent=true">存草稿</button>"""
        with self.assertRaisesRegex(AntiMixupError, "提交前.*页面书名不一致"):
            FanqieAutomator()._process_single_chapter(
                self.page, BOOK, dict(chapter_num=21, title="测试", content="测试正文"), "draft", False, "", CONFIG)
        self.assertIsNone(self.page.evaluate("window.sent"))

    def test_mismatched_book_on_observed_route_stops_before_filling(self):
        wrong = EDIT_PATH.replace("123456", "654321")
        self.html = f"""<button onclick="location.href='{wrong}'">新建章节</button>"""
        self.routes["https://fanqienovel.com" + wrong] = THREE_FIELDS
        with self.assertRaisesRegex(AntiMixupError, "作品编号"):
            FanqieAutomator()._process_single_chapter(
                self.page, BOOK, dict(chapter_num=11, title="测试", content="不应被写入"), "draft", True, "", CONFIG)
        self.assertEqual(self.page.locator("#num").input_value(), "1")
        self.assertEqual(self.page.locator("#heading").input_value(), "1")
        self.assertEqual(self.page.locator("#bodyText").inner_text(), "a")

    def test_numeric_title_and_distinct_draft_ids_on_new_route(self):
        self.html = DRAFT_TAB + f"""<div class=book-name>本地测试</div><section role=tabpanel id=mine hidden>
          <table><thead><tr><th>文章标题</th><th>字数</th><th>操作</th></tr></thead><tbody>
          <tr><td>1</td><td>1</td><td><a href="{EDIT_PATH}">1</a></td></tr>
          <tr><td>1</td><td>1</td><td><a href="{EDIT_PATH.replace('754322', '754323')}">1</a></td></tr>
          </tbody></table></section>"""
        self.routes["https://fanqienovel.com" + EDIT_PATH] = THREE_FIELDS + """
          <button onclick="document.querySelector('dialog').showModal()">下一步</button>
          <dialog><h1>发布设置</h1><div class=ai>是否使用 AI <label><input type=radio name=ai>否</label></div>
          <div>定时发布 <input type=checkbox></div><input type=date><input type=time>
          <button onclick="window.sent=true">确认发布</button></dialog>"""
        self.page.goto(URL)
        panel, evidence = _open_verified_drafts(self.page, BOOK["fanqie_book_id"], CONFIG["draft_box"])
        drafts = catalog.merge_drafts(row for rows in _draft_pages(
            self.page, panel, CONFIG["draft_box"], evidence, book_id=BOOK["fanqie_book_id"]) for row,_ in rows)
        self.assertEqual([(d["draft_id"],d["title"]) for d in drafts], [("754322","1"),("754323","1")])
        draft = {**drafts[0], "publish_date":"2099-12-14", "publish_time":"00:01"}
        self.assertEqual(FanqieAutomator()._process_existing_draft(self.page, BOOK, draft, True, "", CONFIG), "dry_run")
        self.assertEqual(self.page.locator("#num").input_value(), "1")
        self.assertEqual(self.page.locator("#heading").input_value(), "1")
        self.assertEqual(self.page.locator("#bodyText").inner_text(), "a")
        self.assertEqual(self.page.locator("input[type=date]").input_value(), "2099-12-14")
        self.assertIsNone(self.page.evaluate("window.sent"))

    def test_delayed_create_button_published_error_does_not_hide_book(self):
        self.html = "<div id=a></div><script>setTimeout(()=>a.innerHTML='<button>新建章节</button>',3100)</script>"
        with patch("app.automator._probe_published_count", side_effect=RuntimeError("发生计数故障")):
            self.assertEqual(_probe_book_chapters(self.page,BOOK,CONFIG),(True,None))
        self.html = "<button disabled>新建章节</button>"
        self.assertEqual(_probe_book_chapters(self.page, BOOK, CONFIG), (False, None))

    def test_delayed_drafts_no_number_icon_edit_and_pagination(self):
        self.html = """<div>章节管理</div><table><tbody><tr>
        <td>第 168 章 已发布内容</td><td>已发布</td><td><button>编辑</button></td></tr></tbody></table>
        <section role=tabpanel id=mine hidden><table><tbody id=rows></tbody></table>
        <button id=next disabled aria-label="下一页" onclick="rows.innerHTML='<tr data-draft-id=754322><td>续写标题</td><td>218</td><td><button title=编辑></button></td></tr>';this.disabled=true">→</button>
        </section><div id=tabs></div>"""
        self.html += "<script>setTimeout(()=>tabs.innerHTML=" + json.dumps(DRAFT_TAB,ensure_ascii=False) + ",700);"
        self.html += """setTimeout(()=>{rows.innerHTML='<tr data-draft-id=754321><td>没有章号的存稿标题</td><td>0</td><td><button title=编辑></button></td></tr><tr><td>第168章 已发</td><td>已发布</td><td><button>编辑</button></td></tr>';next.disabled=false},1250)</script>"""
        self.page.goto(URL, wait_until="domcontentloaded")
        panel, evidence = _open_verified_drafts(self.page, BOOK["fanqie_book_id"], CONFIG["draft_box"])
        self.assertFalse(evidence)
        pages = list(_draft_pages(self.page, panel, CONFIG["draft_box"], evidence, book_id=BOOK["fanqie_book_id"]))
        self.assertEqual([[d["title"] for d,_ in rows] for rows in pages],[["没有章号的存稿标题"],["续写标题"]])
        self.assertIsNone(pages[0][0][0]["chapter_num"])
        preview = scheduler.generate_schedule_preview([pages[0][0][0]], "2099-12-14", 1, "00:01")
        self.assertIsNone(preview[0]["chapter_num"])

    def test_unscoped_table_requires_positive_draft_evidence(self):
        self.html = """<button role=tab aria-selected=true>章节管理</button>
        <button role=tab aria-selected=false onclick="this.setAttribute('aria-selected','true');this.previousElementSibling.setAttribute('aria-selected','false')">草稿箱</button>
        <table><tbody><tr><td>第168章 普通未核实行</td><td><button title=编辑></button></td></tr>
          <tr data-draft-id=754322><td>未编号存稿</td><td><button title=编辑></button></td></tr></tbody></table>"""
        self.page.goto(URL)
        scope,evidence = _open_verified_drafts(self.page, BOOK["fanqie_book_id"], CONFIG["draft_box"])
        self.assertTrue(evidence)
        rows = _wait_draft_rows(self.page,scope,CONFIG["draft_box"],evidence)
        self.assertEqual([d["draft_id"] for d,_ in rows],["754322"])

    def test_explicit_empty_not_treated_as_failed_pull(self):
        self.html = DRAFT_TAB + "<section role=tabpanel id=mine hidden>草稿箱为空</section>"
        self.page.goto(URL)
        scope,evidence = _open_verified_drafts(self.page, BOOK["fanqie_book_id"], CONFIG["draft_box"])
        self.assertEqual(list(_draft_pages(self.page, scope, CONFIG["draft_box"], evidence,
                                           book_id=BOOK["fanqie_book_id"])), [[]])

    def publish(self, behavior="", *, old=False, switch="aria-checked='false'", mode="scheduled", stop=False, dry=False):
        html = """<meta charset=utf-8><script>window.clicks=0</script>
        <div id=old role=status>OLD</div><div role=status id=fresh></div>
        <dialog open aria-label="发布设置"><h1>发布设置</h1>
        <div class=ai>是否使用 AI <label><input type=radio name=ai>否</label></div>
        <div>定时发布 <button type=button role=switch class=arco-switch SWITCH
          onclick="this.setAttribute('aria-checked',this.getAttribute('aria-checked')==='true'?'false':'true')">切换</button></div>
        <input type=date><input type=time><button onclick="window.clicks++;EVENT">确认发布</button></dialog>"""
        self.page.set_content(html.replace("OLD","定时发布成功" if old else "").replace("SWITCH",switch).replace("EVENT",behavior))
        worker = FanqieAutomator()
        if stop:
            start = worker._start_receipt_observer
            def start_and_stop(*args):
                start(*args)
                worker.stop()
            worker._start_receipt_observer = start_and_stop
        cfg = copy.deepcopy(CONFIG)
        cfg["timeouts_ms"].update(modal_wait=900, after_submit_wait=400)
        data = dict(chapter_num=170,title="第170章 测试",publish_date="2099-12-14",publish_time="00:01")
        return worker._complete_publish_modal(self.page,BOOK,data,mode,dry,"",cfg)

    def test_publish_dry_run_native_inputs(self):
        self.assertEqual(self.publish(dry=True),"dry_run")
        self.assertEqual(self.page.evaluate("window.clicks"),0)
        self.assertEqual(self.page.locator("input[type=date]").input_value(),"2099-12-14")
        self.assertEqual(self.page.locator("input[type=time]").input_value(),"00:01")

    def test_publish_stop_before_confirm(self):
        with self.assertRaises(TaskStoppedError):
            self.publish(stop=True)
        self.assertEqual(self.page.evaluate("window.clicks"),0)

    def test_no_false_success_from_stale_receipt(self):
        with self.assertRaises(SubmissionUncertainError):
            self.publish(old=True)
        self.assertEqual(self.page.evaluate("window.clicks"),1)

    def test_short_new_receipt_not_lost(self):
        self.assertEqual(self.publish("fresh.textContent='定时发布成功';setTimeout(()=>fresh.textContent='',60)"),"success")
        self.assertEqual(self.page.evaluate("window.clicks"),1)

    def test_scheduled_cannot_use_generic_publish_success(self):
        with self.assertRaises(SubmissionUncertainError):
            self.publish("fresh.textContent='发布成功'")
        self.assertEqual(self.page.evaluate("window.clicks"),1)

    def test_unknown_switch_is_not_off_for_immediate(self):
        with self.assertRaisesRegex(EditorNavigationError,"开关当前状态"):
            self.publish(switch="data-state='unrecognized'",mode="publish_now")
        self.assertEqual(self.page.evaluate("window.clicks"),0)
