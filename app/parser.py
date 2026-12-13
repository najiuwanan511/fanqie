"""稿件解析模块：支持单个合并 .txt 自动切分与按章文件夹 .txt 批量导入。"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}

# 匹配常见章节标题行，要求「章/回/节/话/集」后必须换行结束或紧跟分隔符（空格/冒号/顿号等），避免误切正文段落
CHAPTER_HEADING_RE = re.compile(
    r"^\s*(?:第\s*([0-9零〇一二两三四五六七八九十百千万]+)\s*[章回节话集]"
    r"|Chapter\s*([0-9]+))"
    r"(?:\s*$|[\s:：\-—_、\.·]+(.*)$)",
    re.IGNORECASE,
)

# 文件名中提取章节号，例如 001_第一章_开端.txt / 第12章 标题.txt / 12.txt
FILENAME_CHAPTER_RE = re.compile(
    r"(?:第\s*([0-9零〇一二两三四五六七八九十百千万]+)\s*[章回节话集]"
    r"|Chapter\s*([0-9]+)"
    r"|^([0-9]+))",
    re.IGNORECASE,
)


@dataclass
class ChapterItem:
    chapter_num: int
    title: str
    content: str
    word_count: int
    source_name: str = ""

    def to_dict(self) -> Dict:
        return asdict(self)


def chinese_to_int(text: str) -> Optional[int]:
    """将中文数字或阿拉伯数字转换为正整数。"""
    s = text.strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)

    total = 0
    section = 0
    num = 0
    for ch in s:
        if ch in CN_DIGITS:
            num = CN_DIGITS[ch]
        elif ch in CN_UNITS:
            unit = CN_UNITS[ch]
            if unit == 10000:
                section = (section + num) * unit
                total += section
                section = 0
            else:
                if num == 0 and unit == 10 and section == 0 and total == 0:
                    num = 1
                section += num * unit
            num = 0
        else:
            return None
    result = total + section + num
    return result if result > 0 else None


def read_text_auto_encoding(raw_bytes: bytes) -> str:
    """自动识别 UTF-8 / UTF-8-SIG / GB18030 / GBK 编码。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "utf-16"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def read_file_text(path: Path) -> str:
    return read_text_auto_encoding(path.read_bytes())


def count_words(content: str) -> int:
    """统计正文有效字数（去除空白符，贴近网文平台统计口径）。"""
    return len(re.sub(r"\s+", "", content))


def clean_body_text(lines: List[str]) -> str:
    """清理首尾多余空行，保留自然段结构。"""
    text = "\n".join(line.rstrip() for line in lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _parse_heading_line(line: str) -> Optional[Tuple[int, str]]:
    stripped = line.strip()
    if not stripped or len(stripped) > 80:
        return None
    match = CHAPTER_HEADING_RE.match(stripped)
    if not match:
        return None
    raw_num = match.group(1) or match.group(2) or ""
    num = chinese_to_int(raw_num)
    if num is None:
        return None
    title = (match.group(3) or "").strip()
    return num, title


def parse_merged_text(text: str, source_name: str = "merged.txt") -> List[ChapterItem]:
    """解析单个合并 .txt 文本，自动按章节标题切分。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    chapters: List[ChapterItem] = []

    current_num: Optional[int] = None
    current_title: str = ""
    current_lines: List[str] = []

    for line in lines:
        parsed = _parse_heading_line(line)
        if parsed is not None:
            if current_num is not None:
                body = clean_body_text(current_lines)
                chapters.append(
                    ChapterItem(
                        chapter_num=current_num,
                        title=current_title or f"第{current_num}章",
                        content=body,
                        word_count=count_words(body),
                        source_name=source_name,
                    )
                )
            current_num, current_title = parsed
            current_lines = []
        else:
            if current_num is not None:
                current_lines.append(line)

    if current_num is not None:
        body = clean_body_text(current_lines)
        chapters.append(
            ChapterItem(
                chapter_num=current_num,
                title=current_title or f"第{current_num}章",
                content=body,
                word_count=count_words(body),
                source_name=source_name,
            )
        )

    return chapters


def parse_single_chapter_text(
    text: str, filename: str, fallback_index: int = 1
) -> ChapterItem:
    """解析单章 .txt（优先识别首行标题，其次从文件名提取章号与标题）。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    first_non_empty_idx = next(
        (i for i, ln in enumerate(lines) if ln.strip()), None
    )

    chapter_num: Optional[int] = None
    title: str = ""
    body_lines = lines

    if first_non_empty_idx is not None:
        parsed = _parse_heading_line(lines[first_non_empty_idx])
        if parsed is not None:
            chapter_num, title = parsed
            body_lines = lines[first_non_empty_idx + 1 :]

    stem = Path(filename).stem.strip()
    if chapter_num is None:
        fn_match = FILENAME_CHAPTER_RE.search(stem)
        if fn_match:
            raw_num = fn_match.group(1) or fn_match.group(2) or fn_match.group(3) or ""
            chapter_num = chinese_to_int(raw_num)
            rest = stem[fn_match.end() :].lstrip("：:_-—、. ")
            if not title and rest:
                title = rest

    if chapter_num is None:
        chapter_num = fallback_index
    if not title:
        title = stem or f"第{chapter_num}章"

    body = clean_body_text(body_lines)
    return ChapterItem(
        chapter_num=chapter_num,
        title=title,
        content=body,
        word_count=count_words(body),
        source_name=filename,
    )


def parse_manuscript_path(path_str: str) -> List[ChapterItem]:
    """根据本地路径（单个 .txt 或文件夹）解析章节列表。"""
    path = Path(path_str).expanduser().resolve()
    if not path.exists():
        raise FileNotFoundError(f"未找到稿件路径：{path}")

    if path.is_file():
        if path.suffix.lower() != ".txt":
            raise ValueError("仅支持 .txt 格式稿件文件")
        text = read_file_text(path)
        chapters = parse_merged_text(text, source_name=path.name)
        if not chapters:
            chapters = [parse_single_chapter_text(text, path.name, fallback_index=1)]
        return chapters

    if path.is_dir():
        txt_files = sorted(
            [p for p in path.iterdir() if p.is_file() and p.suffix.lower() == ".txt"],
            key=lambda p: p.name,
        )
        if not txt_files:
            raise ValueError(f"文件夹中未找到任何 .txt 文件：{path}")
        chapters = []
        for idx, fp in enumerate(txt_files, start=1):
            text = read_file_text(fp)
            multi = parse_merged_text(text, source_name=fp.name)
            if len(multi) > 1:
                chapters.extend(multi)
            else:
                chapters.append(parse_single_chapter_text(text, fp.name, fallback_index=idx))
        chapters.sort(key=lambda c: (c.chapter_num, c.source_name))
        return chapters

    raise ValueError(f"不支持的路径类型：{path}")
