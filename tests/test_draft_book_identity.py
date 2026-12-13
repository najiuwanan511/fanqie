"""Offline Firefox regression tests for the draft-list book identity check."""
from html import escape
import os
import unittest
from urllib.parse import quote

from app.automator import AntiMixupError, EditorNavigationError, FanqieAutomator
from test_release_163 import CONFIG, DRAFT_TAB, EDIT_PATH, THREE_FIELDS, URL


ORIGIN = "https://fanqienovel.com"
BOOK = {"id": "fixture", "writer_url": URL, "fanqie_book_id": "123456",
        "book_name": "长生：从摸尸百艺开始", "use_ai": False}
DRAFT = {"draft_id": "754322", "title": "第170章 幽冥蛟", "chapter_num": 170,
         "publish_date": "2099-12-14", "publish_time": "00:01"}
SECTION_HEADER = "<header class=chapter-header><h1 class=title>章节管理</h1></header>"
EDITOR = THREE_FIELDS.replace("本地测试", BOOK["book_name"]).replace(
    'id=num value="1"', 'id=num value="170"').replace('id=heading value="1"', 'id=heading value="幽冥蛟"')
SETTINGS = """<button onclick="document.querySelector('dialog').showModal()">下一步</button>
    <dialog><h1>发布设置</h1><div class=ai>是否使用 AI <label><input type=radio name=ai>否</label></div>
    <div>定时发布 <input type=checkbox></div><input type=date><input type=time>
    <button onclick="window.confirmClicks++">确认发布</button></dialog>"""


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class DraftBookIdentity(unittest.TestCase):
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
        self.addCleanup(self.context.close)
        self.editor_requests = 0
        self.routes = {}
        self.context.route("**/*", self.fixture)
        self.page = self.context.new_page()

    def fixture(self, route):
        url = route.request.url
        if "/publish/" in url:
            self.editor_requests += 1
        if url not in self.routes:
            return route.abort()
        return route.fulfill(content_type="text/html; charset=utf-8",
                             body="<meta charset=utf-8>" + self.routes[url])

    @staticmethod
    def row(draft_id="754322", edit_path=EDIT_PATH):
        return (f'<tr data-draft-id="{draft_id}"><td>第170章 幽冥蛟</td><td>2281</td>'
                f'<td><a href="{edit_path}">编辑</a></td></tr>')

    def setup_draft(self, *, header=SECTION_HEADER, tab=DRAFT_TAB, row=None,
                    pager="", editor=EDITOR, edit_path=EDIT_PATH):
        self.routes[URL] = (header + tab + '<section role=tabpanel id=mine hidden>'
                            '<table><tbody id=rows>' + (self.row() if row is None else row)
                            + '</tbody></table>' + pager + '</section>')
        self.routes[ORIGIN + edit_path] = '<script>window.confirmClicks=0</script>' + editor + SETTINGS

    def run_draft(self, book=BOOK):
        return FanqieAutomator()._process_existing_draft(self.page, book, DRAFT, True, "", CONFIG)

    def test_section_heading_is_not_a_book_and_trial_never_confirms(self):
        self.setup_draft()
        self.assertEqual(self.run_draft(), "dry_run")
        self.assertEqual(self.editor_requests, 1)
        self.assertEqual(self.page.locator("input[type=date]").input_value(), "2099-12-14")
        self.assertEqual(self.page.locator("input[type=time]").input_value(), "00:01")
        self.assertEqual(self.page.locator("#bodyText").inner_text(), "a")
        self.assertEqual(self.page.evaluate("window.confirmClicks"), 0)

    def test_explicit_wrong_book_or_similar_title_stops_before_edit(self):
        for title in ("另一本小说", BOOK["book_name"] + "续篇"):
            with self.subTest(title=title):
                self.setup_draft(header=SECTION_HEADER + f'<div class=book-name>{title}</div>')
                with self.assertRaisesRegex(AntiMixupError, "页面书名不一致"):
                    self.run_draft()
                self.assertEqual(self.editor_requests, 0)

    def test_wrong_book_route_stops_despite_correct_visible_book(self):
        self.setup_draft(header=f'<div class=book-name>{BOOK["book_name"]}</div>')
        wrong_url = URL.replace("123456", "654321")
        self.routes[wrong_url] = self.routes[URL]
        with self.assertRaisesRegex(EditorNavigationError, "作品不一致"):
            self.run_draft({**BOOK, "writer_url": wrong_url})
        self.assertEqual(self.editor_requests, 0)

    def test_draft_tab_switching_books_stops_before_edit(self):
        tab = DRAFT_TAB.replace('hidden=false"', "hidden=false;history.pushState({},'',"
                                "'/main/writer/chapter-manage/654321')\"")
        self.setup_draft(tab=tab)
        with self.assertRaisesRegex(EditorNavigationError, "作品不一致"):
            self.run_draft()
        self.assertEqual(self.editor_requests, 0)

    def test_site_draft_tab_canonical_url_keeps_book_identity(self):
        tab = DRAFT_TAB.replace('hidden=false"', "hidden=false;history.replaceState({},'',"
                                f"'/main/writer/chapter-manage/123456&{quote(BOOK['book_name'])}')\"")
        self.setup_draft(tab=tab)
        self.assertEqual(self.run_draft(), "dry_run")
        self.assertEqual(self.editor_requests, 1)
        self.assertEqual(self.page.evaluate("window.confirmClicks"), 0)

    def test_canonical_url_with_wrong_id_or_title_stops_before_edit(self):
        for book_id, title in (("123457", BOOK["book_name"]), ("123456", "另一本小说")):
            with self.subTest(book_id=book_id, title=title):
                path = f"/main/writer/chapter-manage/{book_id}&{quote(title)}"
                tab = DRAFT_TAB.replace('hidden=false"', f"hidden=false;history.replaceState({{}},'','{path}')\"")
                self.setup_draft(tab=tab)
                with self.assertRaisesRegex(EditorNavigationError, "作品不一致"):
                    self.run_draft()
                self.assertEqual(self.editor_requests, 0)

    def test_pagination_switching_books_stops_before_edit(self):
        script = ("history.pushState({},'', '/main/writer/chapter-manage/654321');"
                  "rows.innerHTML=" + repr(self.row()) + ";this.disabled=true")
        self.setup_draft(row=self.row("754323"), pager=(f'<button onclick="{escape(script, quote=True)}">'
                                                       "下一页</button>"))
        with self.assertRaisesRegex(EditorNavigationError, "作品不一致"):
            self.run_draft()
        self.assertEqual(self.editor_requests, 0)

    def test_wrong_draft_link_stops_before_edit(self):
        wrong = EDIT_PATH.replace("754322", "754323")
        self.setup_draft(row=self.row(edit_path=wrong), edit_path=wrong)
        with self.assertRaisesRegex(AntiMixupError, "草稿编号"):
            self.run_draft()
        self.assertEqual(self.editor_requests, 0)

    def test_section_heading_cannot_replace_missing_editor_book(self):
        self.setup_draft(editor=EDITOR.replace("<header>", "<header class=editor-header>").replace(
            f'<span class=book-name>{BOOK["book_name"]}</span>', '<span class=title>章节管理</span>'))
        with self.assertRaisesRegex(AntiMixupError, "未能.*读取到书名"):
            self.run_draft()
        self.assertEqual(self.editor_requests, 1)
        self.assertFalse(self.page.locator("dialog").is_visible())
        self.assertEqual(self.page.evaluate("window.confirmClicks"), 0)
