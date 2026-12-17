"""只读作品信息和草稿列表的归一化。"""

import re
import unicodedata

from .parser import chinese_to_int


def nonnegative_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and re.fullmatch(r"(?:\d+|\d{1,3}(?:,\d{3})+)", value.strip()):
        return int(value.strip().replace(",", ""))
    return None


def publication_count(record):
    for key in ("published_chapter_count", "publishedChapterCount", "publish_chapter_count",
                "publishChapterCount", "published_count", "publishedCount", "published_item_count", "publishedItemCount"):
        value = nonnegative_int(record.get(key))
        if value is not None:
            return value
    return None


_NUM = r"([0-9][0-9,]*)"
_PUBLISHED = (rf"(?:累计|共)?已发布(?:章节|章数)?[ :：(（]*{_NUM}[ ]*(?:章|[)）])",
              rf"(?:已发布章节数|已发布章数)[ :：]+{_NUM}(?![\d,])",
              rf"{_NUM}[ ]*章[ ]*[，,、]?[ ]*已发布")


def published_from_text(text, *, selected_published=False):
    """只有在已发布视图中才把通用分页总数当成发布章数。"""
    text = unicodedata.normalize("NFKC", text or "")
    patterns = _PUBLISHED + ((rf"共[ ]*{_NUM}[ ]*(?:章|条|项|篇)",) if selected_published else ())
    values = {nonnegative_int(match) for pattern in patterns for match in re.findall(pattern, text)}
    values.discard(None)
    return next(iter(values)) if len(values) == 1 else None


_PREFIX = re.compile(r"^\s*第\s*([0-9零〇一二两三四五六七八九十百千万]+)\s*章[\s:：、.\-—]*")


def draft_title_parts(title):
    text = unicodedata.normalize("NFKC", str(title or "")).strip()
    match = _PREFIX.match(text)
    if match:
        raw = match.group(1)
        try:
            number = int(raw) if raw.isdecimal() else chinese_to_int(raw)
        except (TypeError, ValueError):
            number = None
        return number, re.sub(r"\s+", "", text[match.end():]).casefold()
    return None, re.sub(r"\s+", "", text).casefold()


def merge_drafts(rows):
    """同稿件 ID 优先；再合并同章同标题的重复采集。不按章号单独合并。"""
    result = []
    fingerprints = {}
    by_id = {}
    by_url = {}
    for entry in rows:
        row = dict(entry)
        draft_id = str(row.get("draft_id") or "")
        url = str(row.get("edit_url") or "").partition("#")[0]
        if not draft_id or not str(row.get("title") or "").strip():
            continue
        row["draft_id"] = draft_id
        number, title = draft_title_parts(row["title"])
        number = number if number is not None else nonnegative_int(row.get("chapter_num"))
        if number is not None:
            row["chapter_num"] = number
        words = nonnegative_int(row.get("word_count")) or 0
        row["word_count"] = words
        key = (number, title)
        index = by_id.get(draft_id, by_url.get(url) if url else None)
        if index is None:
            # Fingerprints can identify duplicate views, never override two distinct real draft IDs.
            candidates = [i for i in fingerprints.get(key, [])
                          if not (draft_id.isdigit() and str(result[i]["draft_id"]).isdigit() and draft_id != result[i]["draft_id"])]
            exact = [i for i in candidates if result[i]["word_count"] == words]
            compatible = [i for i in candidates if not result[i]["word_count"] or not words]
            index = exact[0] if exact else compatible[0] if len(compatible) == 1 else None
        if index is None:
            index = len(result)
            result.append(row)
            fingerprints.setdefault(key, []).append(index)
        else:
            old = result[index]
            rank = lambda r: (bool(r.get("edit_url")), str(r["draft_id"]).isdigit(), bool(r.get("word_count")))
            preferred, other = (row, old) if rank(row) > rank(old) else (old, row)
            merged = {**other, **preferred}
            for field in ("chapter_num", "word_count", "edit_url", "publish_date", "publish_time"):
                if not merged.get(field) and other.get(field):
                    merged[field] = other[field]
            result[index] = merged
        by_id[draft_id] = index
        if url:
            by_url[url] = index
    return result


def plan_titles(chapters, drafts, records, published, *, existing=False):
    """Keep original input/order. Allocate titles in chapter order, only within one book."""
    selected = {str(c["draft_id"]) for c in chapters} if existing else set()
    def key(title):
        return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(title)).strip()).casefold()

    def label(title):
        return key(_PREFIX.sub("", unicodedata.normalize("NFKC", str(title)), count=1))

    taken = {label(t) for t in published}
    for d in drafts:
        if str(d["draft_id"]) not in selected:
            taken.add(label(d["title"]))
    selected_nums = {c.get("chapter_num") for c in chapters}
    for n, rec in records.items():
        if rec.get("status") not in ("success", "in_review", "uncertain"):
            continue
        if existing and rec.get("mode") == "draft" and nonnegative_int(n) in selected_nums:
            continue  # local save record may be this exact draft
        title = rec.get("title") or ""
        taken.add(label(title) if rec.get("mode") == "scheduled" and
                  draft_title_parts(title)[0] == nonnegative_int(n) else key(title))

    result = [dict(c) for c in chapters]
    names = [(label if existing else key)(c.get("title", "")) for c in result]
    reserved = set(names)
    numbers = set()
    for i in sorted(range(len(result)), key=lambda i: nonnegative_int(result[i].get("chapter_num")) or 0):
        ch = result[i]
        n = nonnegative_int(ch.get("chapter_num"))
        if n and n in numbers:
            raise ValueError(f"第 {n} 章重复，请只保留一份。改标题不会更改章号。")
        numbers.add(n)
        name = names[i]
        if name and name in taken:
            if not n:
                raise ValueError(f"《{ch['title']}》重名但未识别章号，请先补充章号。")
            if str(n) in taken or str(n) in reserved:
                raise ValueError(f"第 {n} 章重名，数字标题《{n}》也已占用，请手动改标题。")
            if existing:
                ch["rename_to"] = str(n)  # locate by the unmodified draft first
            else:
                ch["title"] = str(n)
            name = str(n)
        taken.add(name)
    return result
