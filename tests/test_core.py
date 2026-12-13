"""核心模块单元测试：稿件解析、章号筛选、排期计算、防发串比对、多书与进度存储。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app import parser, scheduler, storage
from app.automator import check_book_name_match, extract_chapter_number_from_text


class TestParser(unittest.TestCase):
    def test_merged_txt_chinese_and_arabic(self):
        sample = """
第一章：乱世开端
这是第一章的正文内容。
第二段内容。

第2章 荒村夜话
第二章正文。

第003章、暗流涌动
第三章内容！
"""
        chapters = parser.parse_merged_text(sample)
        self.assertEqual(len(chapters), 3)
        self.assertEqual(chapters[0].chapter_num, 1)
        self.assertEqual(chapters[0].title, "乱世开端")
        self.assertEqual(chapters[1].chapter_num, 2)
        self.assertEqual(chapters[1].title, "荒村夜话")
        self.assertEqual(chapters[2].chapter_num, 3)
        self.assertEqual(chapters[2].title, "暗流涌动")
        self.assertGreater(chapters[0].word_count, 5)

    def test_folder_txt_import_and_gbk(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "第10章 破局.txt").write_bytes("第10章 破局\n正文十。".encode("gbk"))
            (p / "第2章 试探.txt").write_text("第2章 试探\n正文二。", encoding="utf-8")
            chapters = parser.parse_manuscript_path(str(p))
            self.assertEqual([c.chapter_num for c in chapters], [2, 10])
            self.assertEqual(chapters[1].title, "破局")


class TestScheduler(unittest.TestCase):
    def test_range_expr(self):
        nums = scheduler.parse_chapter_range_expr("1-3, 5, 10-12")
        self.assertEqual(sorted(nums), [1, 2, 3, 5, 10, 11, 12])

    def test_schedule_preview(self):
        chapters = [
            {"chapter_num": 1, "title": "一", "word_count": 2000},
            {"chapter_num": 2, "title": "二", "word_count": 2100},
            {"chapter_num": 3, "title": "三", "word_count": 2200},
        ]
        preview = scheduler.generate_schedule_preview(
            chapters=chapters,
            start_date_str="2026-12-15",
            chapters_per_day=2,
            time_slots="00:01, 12:00",
        )
        self.assertEqual(preview[0]["scheduled_at"], "2026-12-15 00:01")
        self.assertEqual(preview[1]["scheduled_at"], "2026-12-15 12:00")
        self.assertEqual(preview[2]["scheduled_at"], "2026-12-16 00:01")


class TestAntiMixup(unittest.TestCase):
    def test_book_name_match(self):
        self.assertTrue(check_book_name_match("苟在乱世肝成武圣", "《苟在乱世肝成武圣》"))
        self.assertFalse(check_book_name_match("苟在乱世肝成武圣", "另一本小说"))

    def test_extract_last_chapter(self):
        self.assertEqual(extract_chapter_number_from_text("上次提交：第78章"), 78)
        self.assertEqual(extract_chapter_number_from_text("第 12 章"), 12)


class TestStorage(unittest.TestCase):
    def test_book_crud_and_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            orig_data = storage.DATA_DIR
            orig_prog = storage.PROGRESS_DIR
            orig_books = storage.BOOKS_FILE
            try:
                storage.DATA_DIR = Path(tmp)
                storage.PROGRESS_DIR = Path(tmp) / "progress"
                storage.BOOKS_FILE = Path(tmp) / "books.json"

                saved = storage.save_book(
                    {
                        "book_name": "测试连载",
                        "writer_url": "https://fanqienovel.com/main/writer/123",
                        "default_volume": "第一卷",
                        "use_ai": False,
                    }
                )
                self.assertEqual(len(storage.list_books()), 1)

                storage.record_chapter_result(
                    book_id=saved["id"],
                    chapter_num=5,
                    title="第五章测试",
                    mode="draft",
                    status="success",
                )
                prog = storage.get_book_progress(saved["id"])
                self.assertEqual(prog["last_submitted_chapter"], 5)
                self.assertTrue(storage.delete_book(saved["id"]))
            finally:
                storage.DATA_DIR = orig_data
                storage.PROGRESS_DIR = orig_prog
                storage.BOOKS_FILE = orig_books


if __name__ == "__main__":
    unittest.main()
