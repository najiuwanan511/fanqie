"""Local-only TXT preview and draft import validation. No publication options."""
from __future__ import annotations

import re
from pathlib import Path

from . import parser, catalog


MAX_BYTES = 20 * 1024 * 1024
MAX_CHAPTERS = 500
_JOINED = re.compile(r"^第\s*([0-9零〇一二两三四五六七八九十百千万]+)\s*[章回节话集]([^\s，。；！？：、]{1,40})$")


def preview_file(filename, raw):
    if not filename or not filename.lower().endswith(".txt"):
        raise ValueError("请选择 .txt 格式的文件。")
    name = Path(filename).name
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
        except UnicodeError:
            raise ValueError(f"{name}：UTF-16 文件不完整。")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            try:
                text = raw.decode("gb18030")
            except UnicodeError:
                raise ValueError(f"{name}：编码异常，请另存为 UTF-8 文本。")
    if not text.strip() or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]", text):
        raise ValueError(f"{name}：文件为空、包含乱码或不是纯文本。")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    starts = []
    for i, line in enumerate(lines):
        heading = parser._parse_heading_line(line)
        if not heading:
            m = _JOINED.fullmatch(line.strip())
            if m:
                heading = parser.chinese_to_int(m[1]), m[2]
        if heading:
            if len(starts) >= MAX_CHAPTERS:
                raise ValueError(f"{name}：超过 {MAX_CHAPTERS} 章，请分批导入。")
            starts.append((i, *heading))
    if not starts:
        item = parser.parse_single_chapter_text(text, name, fallback_index=0)
        if item.chapter_num and Path(name).stem.strip() == item.title:
            item.title = ""
        starts = [(-1, item.chapter_num, item.title)]
    if starts[0][0] > 0 and any(line.strip() for line in lines[:starts[0][0]]):
        raise ValueError(f"{name}：第一章前还有文字，请先整理文件，避免漏掉开头。")
    result = []
    for idx, (i, num, title) in enumerate(starts):
        end = starts[idx+1][0] if idx+1 < len(starts) else len(lines)
        content = "\n".join(lines[i+1:end]).strip("\n")
        if not content.strip():
            raise ValueError(f"{name}：第 {num} 章正文为空，请检查分章。")
        result.append(dict(chapter_num=num or None, title=title, content=content,
                           word_count=parser.count_words(content), source_name=name))
    return result


def validate(chapters):
    if not 1 <= len(chapters) <= MAX_CHAPTERS:
        raise ValueError(f"每次请选择 1 至 {MAX_CHAPTERS} 章。")
    numbers = set()
    total = 0
    for ch in chapters:
        num = ch["chapter_num"]
        if type(num) is not int or not 1 <= num <= 999999:
            raise ValueError("章号需为 1 至 999999 的整数。")
        if num in numbers:
            raise ValueError(f"第 {num} 章重复，请修改章号或取消勾选重复项。")
        numbers.add(num)
        if not ch["title"].strip() or re.search(r"[\r\n\x00]", ch["title"]):
            raise ValueError(f"第 {num} 章需填写单行标题。")
        if not ch["content"].strip() or "\x00" in ch["content"]:
            raise ValueError(f"第 {num} 章正文无效。")
        total += len(ch["content"].encode("utf8"))
    if total > MAX_BYTES * 2:
        raise ValueError("正文过大，请分批导入。")


def check_conflicts(chapters, drafts, records):
    existing = {d.get("chapter_num") or catalog.draft_title_parts(d["title"])[0] for d in drafts}
    conflicts = []
    for ch in chapters:
        n = ch["chapter_num"]
        if n in existing or records.get(str(n), {}).get("status") in ("success", "in_review", "uncertain"):
            conflicts.append(str(n))
    if conflicts:
        raise ValueError("草稿箱或本地提交记录中已有章号 " + "、".join(conflicts[:12]) +
                         "，请取消勾选重复章后再导入；不会覆盖。")


def is_new_draft(chapter, before, after):
    num = chapter["chapter_num"]
    expected = catalog.draft_title_parts(f"第{num}章 " + chapter["title"])
    old = {row["draft_id"] for row in before}
    same = [row for row in after if row.get("chapter_num") == num]
    return (len(same) == 1 and same[0]["draft_id"] not in old
            and catalog.draft_title_parts(same[0]["title"]) == expected)
