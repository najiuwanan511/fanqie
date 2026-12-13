import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from app import catalog, storage
from app.automator import _extract_drafts_from_dom, _extract_drafts_from_json_payload, _probe_book_chapters, automator


class TestReleaseCatalog(unittest.TestCase):
    def test_published_count_never_uses_total_or_invents_zero(self):
        self.assertIsNone(catalog.publication_count({"chapterCount": 152, "draft_count": 40}))
        self.assertEqual(catalog.publication_count({"publishedChapterCount": 0}), 0)
        self.assertEqual(catalog.published_from_text("已发布（112）\n草稿箱(15)"), 112)
        self.assertIsNone(catalog.published_from_text("共 152 条"))
        self.assertEqual(catalog.published_from_text("共 112 条", selected_published=True), 112)

    def test_draft_duplicates_keep_real_link_and_distinct_versions(self):
        raw = [{"draft_id":"dom_1", "title":"第 113 章：遗迹入口", "word_count":3277},
               {"draft_id":"654321", "title":"第113章 遗迹入口", "word_count":3277, "edit_url":"/edit/654321"},
               {"draft_id":"654322", "title":"第113章 另一标题", "word_count":3277},
               {"draft_id":"654323", "title":"第113章 遗迹入口", "word_count":6100}]
        self.assertEqual([d["draft_id"] for d in catalog.merge_drafts(raw)], ["654321", "654322", "654323"])

    def test_api_counts_and_filter_metadata_are_separate_from_local_success(self):
        from app.main import api_list_books

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            for field, path in {"BOOKS_FILE":root / "books.json", "DATA_DIR":root, "PROGRESS_DIR":root / "progress",
                                "CONFIG_DIR":root / "config", "SELECTORS_FILE":root / "config" / "selectors.json",
                                "BROWSER_PROFILE_DIR":root / "profile"}.items():
                stack.enter_context(patch.object(storage, field, path))
            books = [dict(fanqie_book_id="123456", book_name="同名作品", writer_url="https://fanqienovel.com/main/writer/chapter-manage/123456",
                          published_count=112, can_create_chapter=True),
                     dict(fanqie_book_id="987654", book_name="同名作品", writer_url="https://fanqienovel.com/main/writer/chapter-manage/987654",
                          published_count=None, can_create_chapter=False)]
            storage.upsert_synced_books(books, refresh_catalog=True)
            storage.record_chapter_result("book_987654", 5, "样章", "draft", "success")
            before = api_list_books()["books"]
            self.assertEqual([(b["can_create_chapter"], b["published_count"]) for b in before], [(True, 112), (False, None)])
            storage.upsert_synced_books(books[:1], refresh_catalog=True)
            after = api_list_books()["books"]
            self.assertIsNone(after[1]["can_create_chapter"])


@unittest.skipUnless(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"), "requires fixture browser")
class TestBrowserFixture(unittest.TestCase):
    def test_read_only_catalog_drafts_and_popup_editor_frame(self):
        from playwright.sync_api import sync_playwright

        website = "https://fanqienovel.com"
        manage = website + "/main/writer/chapter-manage/123456"
        read_only = website + "/main/writer/chapter-manage/987654"
        opened = []
        responses = {
            "/main/writer/chapter-manage/123456": """<button onclick="window.open('/main/writer/publish/123456')">新建章节</button>
                <button role='tab' aria-selected='false' onclick="this.setAttribute('aria-selected','true');document.querySelector('.pagination-total').textContent='共 112 条'">已发布</button>
                <div class='pagination-total'>共 150 条</div>""",
            "/main/writer/chapter-manage/987654": "<button disabled>新建章节</button><p>已发布 0 章</p>",
            "/main/writer/publish/123456": "<header><span class='book-name'>本地测试小说</span></header><iframe src='/editor-form'></iframe>",
            "/editor-form": "<input aria-label='章号'><textarea aria-label='标题'></textarea><textarea placeholder='正文'></textarea><button onclick='window.sent=true'>存草稿</button>",
            "/drafts": """<table><tbody><tr><td>第113章 遗迹入口</td><td>3277</td><td><button>编辑</button></td></tr>
                <tr style='display:none'><td>第999章 隐藏样本</td><td>3277</td></tr></tbody></table>""",
        }

        def fixture(route):
            url = route.request.url
            if not url.startswith(website + "/") or url[len(website):] not in responses:
                return route.abort()
            path = url[len(website):]
            opened.append(path)
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<meta charset='utf-8'>" + responses[path])

        book = dict(id="fixture", book_name="本地测试小说", fanqie_book_id="123456", writer_url=manage)
        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(headless=True)
            context = browser.new_context(locale="zh-CN")
            context.route("**/*", fixture)
            page = context.new_page()
            self.assertEqual(_probe_book_chapters(page, book, {}), (True, 112))
            self.assertEqual(_probe_book_chapters(page, {"fanqie_book_id":"987654", "writer_url":read_only}, {}), (False, 0))
            self.assertNotIn("/main/writer/publish/123456", opened)  # 核对阶段从未点新建。
            page.goto(website + "/drafts")
            found = {}
            _extract_drafts_from_json_payload([{"book_id":"123456", "item_id":"654321", "title":"第 113 章 遗迹入口", "word_count":3277}], "123456", found)
            _extract_drafts_from_dom(page, found)
            self.assertEqual([d["draft_id"] for d in catalog.merge_drafts(found.values())], ["654321"])
            config = {"navigation":{"new_chapter_button":["button:has-text('新建章节')"]},
                      "editor":{"chapter_number_input":["input[aria-label='章号']"],
                                "chapter_title_input":["textarea[aria-label='标题']"], "content_editor":["textarea[placeholder='正文']"],
                                "save_draft_button":["button:has-text('存草稿')"]},
                      "anti_mixup":{"book_title_selectors":["header .book-name"]}}
            chapter = {"chapter_num":11, "title":"本地标题", "content":"模拟正文。"}
            self.assertEqual(automator._process_single_chapter(page, book, chapter, "draft", True, "", config), "dry_run")
            self.assertEqual(len(context.pages), 2)
            frame = next(f for f in context.pages[-1].frames if f.url.endswith("/editor-form"))
            self.assertEqual(frame.locator("textarea").first.input_value(), "本地标题")
            self.assertIsNone(frame.evaluate("window.sent || null"))
            context.close()
            browser.close()
