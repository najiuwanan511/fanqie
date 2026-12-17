"""Playwright 持久化浏览器自动化引擎（内置 Firefox）：
- 登录阶段：用应用自带的 Firefox 手动登录，登录后同步书籍；
- 草稿箱定时发布：拉取指定书籍的草稿箱列表，按设定每日/每次发布章数与排期表批量定时发布；
- 稿件自动发布：防发串双校验、仅存草稿/立即发布/定时发布三大模式与试跑保护。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from hashlib import sha256
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import catalog, storage, txt_import


class AntiMixupError(RuntimeError):
    """防发串校验失败时抛出，立即中止整批任务。"""


class EditorNavigationError(RuntimeError):
    """编辑器未就绪时停止本批次，而不是将后续章节逐个记作失败。"""


class _DraftIncomplete(EditorNavigationError):
    """Retryable read only; never retry an edit, delete, or submission."""

    def __init__(self, message, *, nonempty=False, zero_only=False, expected=None):
        super().__init__(message)
        self.expected = expected
        self.nonempty = nonempty
        self.zero_only = zero_only


class SubmissionUncertainError(EditorNavigationError):
    """Confirmation may have been sent; never record this as a failed attempt to retry."""


class _AwaitingChapterList(SubmissionUncertainError):
    """A single immediate submission is pending read-only reconciliation."""

    def __init__(self, started):
        super().__init__("章节管理尚未唯一确认本次提交，请勿重发。")
        self.started = started


class TaskStoppedError(RuntimeError):
    """用户主动停止任务时抛出。"""


def _serialized_start(method):
    """Guard the preflight and thread.start() together, across all browser jobs."""
    @wraps(method)
    def start(self, *args, **kwargs):
        with self._start_lock:
            return method(self, *args, **kwargs)
    return start


def normalize_book_name(name: str) -> str:
    s = (name or "").strip()
    s = re.sub(r"[《》〈〉<>【】\[\]「」『』\s]+", "", s)
    return s.lower()


def extract_chapter_number_from_text(text: str) -> Optional[int]:
    if not text:
        return None
    m = re.search(r"第\s*(\d+)\s*章", text)
    if m:
        return int(m.group(1))
    m2 = re.search(r"(\d+)", text)
    return int(m2.group(1)) if m2 else None


def check_book_name_match(expected_book_name: str, observed_text: str) -> bool:
    exp = normalize_book_name(expected_book_name)
    obs = normalize_book_name(observed_text)
    if not exp or not obs:
        return False
    return exp == obs


def _has_fanqie_auth_cookies(ctx: Any) -> bool:
    try:
        cookies = ctx.cookies(["https://fanqienovel.com"])
        auth_names = {"sessionid", "sessionid_ss", "sid_tt", "uid_tt", "sid_guard"}
        for c in cookies:
            if (c.get("name") or "") in auth_names and (c.get("value") or "").strip():
                return True
    except Exception:
        pass
    return False


def _save_context_cookies(ctx: Any) -> None:
    try:
        storage.ensure_dirs()
        storage.save_browser_state(ctx.storage_state())
    except Exception:
        pass


def _restore_saved_cookies_if_needed(ctx: Any) -> bool:
    if _has_fanqie_auth_cookies(ctx):
        return False
    if not storage.STORAGE_STATE_FILE.exists():
        return False
    try:
        raw = json.loads(storage.STORAGE_STATE_FILE.read_text(encoding="utf-8"))
        cookies = raw.get("cookies") if isinstance(raw, dict) else None
        if cookies:
            ctx.add_cookies(cookies)
            return True
    except Exception:
        pass
    return False


def _extract_books_from_json_payload(payload: Any, found: Dict[str, Dict[str, Any]]) -> None:
    if isinstance(payload, dict):
        bid = payload.get("book_id") or payload.get("bookId")
        bname = payload.get("book_name") or payload.get("bookName")
        if bid and bname and str(bid).isdigit() and len(str(bid)) >= 6:
            bid_str = str(bid).strip()
            name_str = str(bname).strip()
            if name_str:
                item = found.setdefault(bid_str, {
                    "fanqie_book_id": bid_str,
                    "book_name": name_str,
                    "writer_url": f"https://fanqienovel.com/main/writer/chapter-manage/{bid_str}",
                })
                count = catalog.publication_count(payload)
                if count is not None:
                    item["published_count"] = count
        for val in payload.values():
            _extract_books_from_json_payload(val, found)
    elif isinstance(payload, list):
        for item in payload:
            _extract_books_from_json_payload(item, found)


def _extract_drafts_from_json_payload(
    payload: Any, fanqie_book_id: str, found: Dict[str, Dict[str, Any]]
) -> None:
    """递归扫描番茄草稿箱接口 JSON，提取草稿 ID、标题、字数与编辑链接。"""
    if isinstance(payload, dict):
        item_id = payload.get("item_id") or payload.get("itemId") or payload.get("chapter_id") or payload.get("article_id")
        title = payload.get("title") or payload.get("chapter_title") or payload.get("article_title")
        owner_id = payload.get("book_id") or payload.get("bookId")
        status = str(payload.get("status_text") or payload.get("status_name") or "").strip()
        allowed = (not owner_id or str(owner_id) == fanqie_book_id) and status not in {"已发布", "审核中", "定时发布", "待发布"}
        if allowed and item_id and title and str(item_id).isdigit() and len(str(item_id)) >= 6:
            iid = str(item_id).strip()
            t = str(title).strip()
            if t and iid not in found:
                ch_num = catalog.draft_title_parts(t)[0]
                if ch_num is None:
                    ch_num = catalog.nonnegative_int(payload.get("chapter_num"))
                wc = payload.get("word_number") or payload.get("word_count") or payload.get("words") or 0
                try:
                    wc_int = int(wc)
                except Exception:
                    wc_int = 0
                edit_url = (
                    f"https://fanqienovel.com/main/writer/{fanqie_book_id}/publish/{iid}"
                    if fanqie_book_id
                    else ""
                )
                found[iid] = {
                    "draft_id": iid,
                    "chapter_num": ch_num,
                    "title": t,
                    "word_count": wc_int,
                    "edit_url": edit_url,
                }
        for val in payload.values():
            _extract_drafts_from_json_payload(val, fanqie_book_id, found)
    elif isinstance(payload, list):
        for item in payload:
            _extract_drafts_from_json_payload(item, fanqie_book_id, found)


def _extract_drafts_from_dom(page: Any, found: Dict[str, Dict[str, Any]]) -> None:
    """从草稿箱页面 DOM 表格/列表中提取草稿标题、字数与编辑链接（兜底）。"""
    try:
        rows = page.evaluate(
            """() => {
                const results = [];
                const rows = document.querySelectorAll("tbody tr, [class*='draft-item'], [class*='chapter-item']");
                let idx = 1;
                for (const row of rows) {
                    if (!row.getClientRects().length || getComputedStyle(row).visibility !== 'visible') continue;
                    const text = (row.innerText || '').trim();
                    if (!text) continue;
                    const editLink = row.querySelector("a[href*='publish'], a[href*='editor'], a[href*='draft']");
                    const href = editLink ? editLink.href : '';
                    const cells = Array.from(row.querySelectorAll('td')).map(td => (td.innerText || '').trim());
                    const titleCell = cells.find(c => /^第\\s*[\\d零〇一二两三四五六七八九十百千万]+\\s*章\\s*\\S/.test(c));
                    let title = titleCell || cells[0] || text.split('\\n')[0].trim();
                    if (!title || ['章节名', '标题', '操作'].includes(title)) continue;
                    let wordCount = 0;
                    for (const c of cells) {
                        if (/^\\d{2,6}$/.test(c.replace(/,/g, ''))) {
                            wordCount = parseInt(c.replace(/,/g, ''), 10);
                            break;
                        }
                    }
                    const path = href ? new URL(href).pathname : '';
                    const idMatch = path.match(/\\/(?:publish|editor|draft)\\/\\d{6,}\\/(\\d{6,})\\/?$/)
                        || href.match(/[?&](?:item_id|chapter_id|draft_id)=(\\d{6,})(?:[&#]|$)/);
                    const draftId = idMatch ? idMatch[1] : `dom_${idx}`;
                    results.push({
                        draft_id: draftId,
                        title,
                        word_count: wordCount,
                        edit_url: href,
                    });
                    idx++;
                }
                return results;
            }"""
        )
        for item in rows or []:
            did = item.get("draft_id")
            if did:
                title = item.get("title", "")
                ch_num = catalog.draft_title_parts(title)[0]
                value = {
                    "draft_id": did,
                    "chapter_num": ch_num,
                    "title": title,
                    "word_count": int(item.get("word_count") or 0),
                    "edit_url": item.get("edit_url") or "",
                }
                if did in found:
                    value = catalog.merge_drafts([found[did], value])[0]
                found[did] = value
    except Exception:
        pass


def _extract_books_and_author_from_page(page: Any, found: Dict[str, Dict[str, Any]]) -> Tuple[bool, str]:
    try:
        info = page.evaluate(
            """() => {
                const url = location.href || '';
                const bodyText = (document.body && document.body.innerText) || '';
                let authorName = '';
                const headerCandidates = document.querySelectorAll(
                    "header [class*='user'], header [class*='author'], header [class*='name'], [class*='header'] [class*='user'], [class*='avatar'] + span, [class*='user-info']"
                );
                for (const el of headerCandidates) {
                    const t = (el.innerText || '').trim().split('\\n')[0].trim();
                    if (t && t.length >= 1 && t.length <= 24 && !['登录', '注册', '作家专区', '消息通知', '番茄小说网'].includes(t)) {
                        authorName = t;
                        break;
                    }
                }

                const books = [];
                const anchors = document.querySelectorAll("a[href*='/main/writer/']");
                for (const a of anchors) {
                    const href = a.getAttribute('href') || '';
                    const m = href.match(/\\/main\\/writer\\/(?:chapter-manage|publish|book-info|volume-manage)\\/(\\d{6,})/)
                           || href.match(/book_id=(\\d{6,})/);
                    if (!m) continue;
                    const bid = m[1];
                    let card = a.closest("[class*='book'], [class*='card'], [class*='item'], tr, li");
                    let title = '';
                    if (card) {
                        const titleEl = card.querySelector("[class*='title'], [class*='name'], h2, h3, h4");
                        if (titleEl) title = (titleEl.innerText || '').trim().split('\\n')[0].trim();
                    }
                    if (!title) {
                        const t = (a.innerText || '').trim();
                        if (t && !['章节管理', '新建章节', '去写作', '作品设置', '查看'].includes(t)) {
                            title = t;
                        }
                    }
                    if (bid && title) {
                        books.push({
                            fanqie_book_id: bid,
                            book_name: title,
                            writer_url: `https://fanqienovel.com/main/writer/chapter-manage/${bid}`,
                            card_text: card ? (card.innerText || '') : '',
                        });
                    }
                }

                const isWriterPage = url.includes('/main/writer') && !url.includes('login') && !url.includes('passport');
                const loggedIn = isWriterPage && (!!authorName || books.length > 0 || bodyText.includes('作品管理') || bodyText.includes('新建章节') || bodyText.includes('消息通知'));
                return { loggedIn, authorName, books };
            }"""
        )
        for item in info.get("books") or []:
            bid = item.get("fanqie_book_id")
            if bid:
                count = catalog.published_from_text(item.pop("card_text", ""))
                book = found.setdefault(bid, item)
                if count is not None:
                    book.setdefault("published_count", count)
        return bool(info.get("loggedIn")), (info.get("authorName") or "").strip()
    except Exception:
        return False, ""


_NEW_CHAPTER_NAMES = re.compile(r"^\s*[+＋]?\s*(?:新建|创建|新增|添加)(?:新)?章(?:节)?\s*$")
_PUBLISHED_TAB_NAMES = re.compile(r"^\s*已发布(?:\s*[(（]\s*[\d,]+\s*[)）])?\s*$")
_TAB_LIKE = "[role='tab'], [role='radio'], [class*='tabs-tab'], [class*='tabs-item'], [class*='tab-item']"
_PAGINATION_TOTAL = "[class*='pagination'][class*='total'], [class*='pagination'] [class*='total']"


def _first_visible(locator):
    for index in range(min(locator.count(), 30)):
        node = locator.nth(index)
        if node.is_visible():
            return node
    return None



_DRAFT_ROWS = "tbody tr, [role='row'], [class*='draft-item']"
_DRAFT_TITLE = re.compile(r"^第\s*[\d零〇一二两三四五六七八九十百千万]+\s*章\s*\S")
_DRAFT_TAB = re.compile(r"^\s*(?:草稿箱|草稿)(?:\s*[（(]?\s*\d+\s*(?:篇|条)?\s*[）)]?)?\s*$")
_DRAFT_DENY = {"发布", "已发布", "发布成功", "审核中", "待审核", "审核通过", "审核失败", "已提交", "已下架", "定时发布", "已定时", "等待发布", "待发布"}


def _is_selected(tab):
    return tab.evaluate(r"""el => {
        for(let node=el, n=0; node && n<4; n++,node=node.parentElement){
            const aria = node.getAttribute('aria-selected') ?? node.getAttribute('aria-checked') ?? node.getAttribute('aria-current');
            if (aria !== null) return ['true','page'].includes(aria);
            if (['inactive','unselected','unchecked'].includes(node.dataset.state)) return false;
            if (['active','selected','checked'].includes(node.dataset.state) ||
                /(?:^|[\s_-])(?:active|selected|checked)(?=$|[\s_-])/i.test(String(node.className))) return true;
            if(['tablist','tab','radio'].includes(node.getAttribute('role'))) break;
        }
        return false;
    }""")


def _same_book_manage(page, book_id, book_name=""):
    u = urlsplit(page.url)
    if u.scheme != "https" or not (u.hostname == "fanqienovel.com" or (u.hostname or "").endswith(".fanqienovel.com")):
        return False
    # The draft tab can first add ?type=2 and then canonicalize the path to
    # /chapter-manage/<book_id>&<percent-encoded book name>. The name is not a query.
    route = re.fullmatch(r"/main/writer/chapter-manage/([0-9]+)(?:&([^/]+))?/?", u.path)
    if not route or route[1] != book_id:
        return False
    if route[2] is None:
        return True
    try:
        title = unquote(route[2], errors="strict")
    except UnicodeDecodeError:
        return False
    return bool(book_name and check_book_name_match(book_name, title))


def _china_now():
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def _published_row(rows, number, title, since, now):
    """One visible row must carry the number, exact title, status and timestamp."""
    expected = re.sub(r"\s+", " ", str(title)).strip()
    if not expected or not str(number).isdigit():
        return None
    candidates = []
    for row in rows:
        fields = [re.sub(r"\s+", " ", text).strip() for text in row]
        for cell in fields:
            match = re.fullmatch(r"第\s*([0-9]+)\s*章\s*(.*)", cell)
            if match and int(match[1]) == int(number):
                candidates.append((match[2], fields))
    if len(candidates) != 1 or candidates[0][0] != expected:
        return None
    cells = candidates[0][1]
    states = [s for s in cells if s in _DRAFT_DENY or s in {"已驳回", "已拒绝", "草稿"}]
    stamps = [s for s in cells if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d)?", s)]
    if states not in (["已发布"], ["审核中"]) or len(stamps) != 1:
        return None
    try:
        stamp = datetime.fromisoformat(stamps[0])
    except ValueError:
        return None
    if stamp > now or (since is not None and stamp < since.replace(second=0, microsecond=0)):
        return None
    return states[0], stamps[0]


def _require_book_manage(page, book_id, book_name=""):
    if not _same_book_manage(page, book_id, book_name):
        raise EditorNavigationError("草稿箱所在页与当前选中的作品不一致；请核对登录状态和作品链接。")


def _editor_site_scope(page, scope):
    u = urlsplit(scope.url)
    host = u.hostname or ""
    return (u.scheme == "https" and (host == "fanqienovel.com" or host.endswith(".fanqienovel.com"))) or (
        scope is not page and scope.url in ("about:blank", "about:srcdoc"))


def _editor_route(url):
    """Return (book ID, chapter ID) for both observed and older editor paths."""
    path = urlsplit(url).path
    match = re.fullmatch(r"/main/writer/(\d+)/publish(?:/(\d+))?/?", path)
    if match is None:
        match = re.fullmatch(r"/main/writer/publish/(\d+)(?:/(\d+))?/?", path)
    return match.groups() if match else (None, None)


def _editor_fields(scope, config):
    # The platform visually displays 第 [number] 章 [title], then the body below.
    # Use the actual glyph positions instead of the first input in a div containing 第.
    fields = scope.locator(
        "input:not([type]), input[type=text], input[type=number], textarea, "
        "[contenteditable=true], [contenteditable=plaintext-only]")
    structural = fields.evaluate_all(r"""els => {
        const visible = el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility === 'visible';
        };
        const controls = els.flatMap((el, i) =>
            visible(el) && !el.closest('[disabled],[readonly],[aria-disabled=true],[aria-readonly=true],[inert]') &&
                !el.parentElement?.isContentEditable ? [{el,i,r:el.getBoundingClientRect()}] : []);
        const marks = {'第': [], '章': []};
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        const range = document.createRange();
        for (let node; (node = walker.nextNode());) {
            const label = node.data.trim();
            if (!Object.hasOwn(marks, label) || !visible(node.parentElement) ||
                    node.parentElement.closest('textarea,[contenteditable]')) continue;
            range.selectNodeContents(node);
            const rect = range.getBoundingClientRect();
            if (rect.width && rect.height) marks[label].push(rect);
        }
        const middle = r => (r.top + r.bottom) / 2;
        const sameLine = (a,b) => Math.abs(middle(a) - middle(b)) <= Math.max(12, Math.min(a.height,b.height) / 2);
        const triples = [];
        for (const {el, i, r} of controls) {
            if (el.tagName === 'TEXTAREA') continue;
            for (const prefix of marks['第']) for (const suffix of marks['章']) {
                if (!sameLine(r,prefix) || !sameLine(r,suffix) ||
                        prefix.right > r.left + 3 || r.right > suffix.left + 3) continue;
                const titles = controls.filter(t => t.i !== i && sameLine(r,t.r) &&
                    t.r.left >= suffix.right - 3 && t.r.left - suffix.right < 100);
                if (titles.length !== 1) continue;
                const title = titles[0];
                const bodies = controls.filter(b => b.i !== i && b.i !== title.i &&
                    (b.el.tagName === 'TEXTAREA' || b.el.isContentEditable) &&
                    b.r.top >= Math.max(r.bottom,title.r.bottom) - 2 &&
                    b.r.left <= title.r.right && b.r.right > r.left &&
                    !b.el.contains(title.el) && !title.el.contains(b.el) &&
                    !b.el.contains(el) && !el.contains(b.el));
                if (bodies.length === 1) triples.push([i,title.i,bodies[0].i]);
            }
        }
        const unique = Array.from(new Map(triples.map(t => [t.join(','),t])).values());
        return unique.length === 1 ? unique[0] : [];
    }""")
    if structural:
        return tuple(fields.nth(i) for i in structural)

    # Explicit role-specific selectors still support older forms. Users may retain
    # generic defaults from an older installation; those must never label a field.
    generic = {"[contenteditable='true']", "[contenteditable='true'][role='textbox']",
               "[contenteditable='true'][class*='editor']", "textarea[placeholder*='请输入']",
               "div:has-text('第') >> input >> nth=0"}

    def explicit(group):
        for selector in config.get(group, []):
            if selector in generic:
                continue
            candidates = []
            for locator in scope.locator(selector).all():
                if locator.is_visible() and locator.evaluate(
                    """el => (el.matches('input:not([type]),input[type=text],input[type=number],textarea')
                        || el.isContentEditable && !el.parentElement?.isContentEditable)
                        && !el.closest('[disabled],[readonly],[aria-disabled=true],[aria-readonly=true],[inert]')""",
                    timeout=500,
                ):
                    candidates.append(locator)
            if len(candidates) == 1:
                return candidates[0]
            if len(candidates) > 1:
                return None
        return None

    number = explicit("chapter_number_input")
    title = explicit("chapter_title_input")
    body = explicit("content_editor")
    if title is None or body is None:
        return None
    handles = [field.element_handle(timeout=500) for field in (title, body) + ((number,) if number is not None else ())]
    try:
        independent = scope.evaluate(
            """els => els.every((el,i) => el.isConnected &&
                els.every((other,j) => i === j || !el.contains(other)))""", handles)
    finally:
        for handle in handles:
            handle.dispose()
    return (number, title, body) if independent else None


def _body_paragraphs(value: str) -> list[str]:
    # Compare only. Never change the text passed to the editor. Keep nonempty
    # paragraph boundaries, punctuation, case, digits and spaces inside a line.
    text = (value.replace("\r\n", "\n").replace("\r", "\n")
            .replace("\u2028", "\n").replace("\u2029", "\n")
            .replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", ""))
    return [line for raw in text.split("\n") if (line := raw.strip(" \t\u3000"))]


def _body_difference(expected, actual):
    for i, (left, right) in enumerate(zip(expected, actual), 1):
        if left != right:
            pos = next((k for k, (a, b) in enumerate(zip(left, right), 1) if a != b),
                       min(len(left), len(right)) + 1)
            return f"第 {i} 个非空段第 {pos} 字符起不同"
    if len(expected) != len(actual):
        return f"非空段数不同：原稿 {len(expected)} 段，编辑器 {len(actual)} 段"
    return "正文为空"


def _read_editor_value(field):
    return field.evaluate(r"""el => {
        if (typeof el.value === 'string') return el.value;
        // Firefox innerText can turn one empty paragraph into two blank lines.
        // Serialize editor paragraphs and hard breaks instead of layout spacing.
        const blocks = /^(P|DIV|LI|UL|OL|PRE|BLOCKQUOTE|H[1-6])$/;
        function plain(root) {
            const lines = [];
            let inline = '';
            for (const node of root.childNodes) {
                if (node.nodeType === Node.TEXT_NODE) inline += node.data;
                if (node.nodeType !== Node.ELEMENT_NODE || node.hidden) continue;
                if (node.tagName === 'BR') {
                    if (node.nextSibling || !root.isContentEditable) inline += '\n';
                } else if (blocks.test(node.tagName)) {
                    if (inline) lines.push(inline);
                    inline = '';
                    lines.push(plain(node));
                } else {
                    inline += plain(node);
                }
            }
            if (inline) lines.push(inline);
            return lines.join('\n');
        }
        return plain(el);
    }""", timeout=1200)


def _wait_visible(locator, page, timeout_ms=9000):
    until = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < until:
        candidate = _first_visible(locator)
        if candidate is not None:
            return candidate
        page.wait_for_timeout(150)
    return None


def _open_verified_drafts(page, book_id, config, *, book_name=""):
    _require_book_manage(page, book_id, book_name)
    tabs = page.get_by_role("tab", name=_DRAFT_TAB).or_(page.get_by_role("button", name=_DRAFT_TAB)).or_(
        page.get_by_role("link", name=_DRAFT_TAB))
    for selector in config.get("draft_tab_button", []):
        tabs = tabs.or_(page.locator(selector).filter(has_text=_DRAFT_TAB))
    tabs = tabs.or_(page.get_by_text(_DRAFT_TAB))
    tab = _wait_visible(tabs, page)
    if tab is None:
        raise EditorNavigationError("等待章节管理页加载后仍未找到草稿箱入口；不是草稿箱为空。")
    _require_book_manage(page, book_id, book_name)
    tab.click(timeout=4000)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        _require_book_manage(page, book_id, book_name)
        controls = tab.evaluate(r"""el => (el.closest('[aria-controls]') || el).getAttribute('aria-controls')""", timeout=1200)
        selected = _is_selected(tab)
        if controls and re.fullmatch(r"[\w:-]+", controls):
            panel = page.locator(f'[id="{controls}"]')
            if panel.count() == 1 and panel.is_visible() and (selected or _is_selected(panel)):
                return panel, False
        dedicated = _first_visible(page.locator("[data-view='drafts'], [data-tab='drafts']:not([role='tab']), [data-panel='drafts'], [role='tabpanel'][aria-label='草稿箱']"))
        if dedicated is not None and selected:
            return dedicated, False
        manager = _first_visible(page.get_by_role("tab", name="章节管理", exact=True).or_(
            page.get_by_text("章节管理", exact=True)))
        if selected and not (manager is not None and _is_selected(manager)):
            # Some tabs replace the table in place without exposing its panel.
            # This branch may only import rows with their own affirmative draft evidence.
            table = _first_visible(page.locator("table, [role='table'], [role='grid']").filter(
                has=page.get_by_role("columnheader", name=re.compile(r"^\s*(草稿名称|草稿标题|草稿字数|最近保存|保存时间)\s*$"))))
            return (table, False) if table is not None else (page, True)
        page.wait_for_timeout(150)
    raise EditorNavigationError("草稿箱入口已点开，但未确认页面切到草稿视图；未导入章节管理页的数据。")


def _arco_drafts(scope, book_id):
    """Take one coherent DOM snapshot. Never combine row positions across a React repaint."""
    data = scope.locator("tbody tr.arco-table-tr:visible").evaluate_all(r"""rows => rows.map(r => {
        const actions = [...r.querySelectorAll('a[href*="enter_from=modifydraft"]')];
        const preview = r.querySelector('.table-title a[href*="/main/writer/preview/"]');
        return {links:actions.map(a=>a.getAttribute('href')), preview:preview?.getAttribute('href'),
            title:preview?.innerText.trim(), cells:[...r.cells].map(c=>c.innerText.trim()),
            tagged:r.dataset.draftId || r.dataset.itemId, state:r.dataset.status};
    })""")
    if not any(r["links"] for r in data):
        return None
    result = []
    for r in data:
        if len(r["links"]) != 1 or not r.get("title") or len(r["cells"]) < 4:
            return []  # pending paint
        link = r["links"][0]
        bid, did = _editor_route(link)
        preview = re.fullmatch(r"/main/writer/preview/(\d+)&(\d+)/?", urlsplit(r["preview"]).path)
        if (bid != book_id or not did or not preview or preview.groups() != (bid, did)
                or (r.get("tagged") and r["tagged"] != did)
                or any(urlsplit(s).netloc not in ("","fanqienovel.com") for s in (link,r["preview"]))):
            raise AntiMixupError("草稿的预览、编辑链接或书籍编号不一致，已停止。")
        if r.get("state") not in (None, "", "draft", "drafted") or any(
                re.match(r"已发布|待发布|审核|已提交|定时发布|已定时|已下架", c) for c in r["cells"][1:]):
            raise EditorNavigationError("列表中出现非草稿状态，已停止。")
        number = catalog.draft_title_parts(r["title"])[0]
        words = catalog.nonnegative_int(r["cells"][1])
        if words is None:
            return []
        # Resolve by ID, never by current row index; IDs are 19 digit strings.
        edit = scope.locator(f'tr.arco-table-tr:visible a[href*="/publish/{did}/?enter_from=modifydraft"]')
        if edit.count() == 0:
            return []
        result.append((dict(draft_id=did,chapter_num=number,title=r["title"],word_count=words,edit_url=""),edit))
    return result


def _verified_draft_rows(scope, config, *, wait=False, require_row_evidence=False):
    edit_names = re.compile(r"^\s*(?:编辑|继续写作|编辑草稿|继续编辑|继续创作|去编辑|编辑章节)\s*$")
    result = []
    for row in scope.locator(_DRAFT_ROWS).all():
        if not row.is_visible():
            continue
        cells = [v.strip() for v in row.locator("td, [role='cell'], [role='gridcell']").all_inner_texts()]
        tokens = {v.strip() for cell in cells for v in cell.splitlines()}
        if any(any(t == bad or t.startswith(bad + "（") or t.startswith(bad + "(") for bad in _DRAFT_DENY) for t in tokens):
            continue
        # Dedicated draft panels can contain drafts whose title has no 第N章 prefix.
        title_node = _first_visible(row.locator("[data-draft-title], [data-chapter-title], [class*='chapter-title'], [class*='draft-title'], [class*='chapter-name']"))
        title = ""
        if title_node is not None:
            title = (title_node.get_attribute("data-draft-title") or title_node.get_attribute("data-chapter-title") or title_node.inner_text()).strip()
        title = title or next((v for v in cells if _DRAFT_TITLE.match(v)), "")
        # A title can literally be "1"; a confirmed title column is not a word count.
        header = row.evaluate(r"""el => {
            const table = el.closest('table,[role=table],[role=grid]');
            return table ? Array.from(table.querySelectorAll('thead th,[role=columnheader]'),
                h => (h.innerText || '').trim()) : [];
        }""")
        title_col = next((i for i, value in enumerate(header)
                          if value in {"标题", "章节名", "章节名称", "章节标题", "草稿名称", "草稿标题", "文章标题"}), -1)
        if not title and 0 <= title_col < len(cells):
            title = cells[title_col]
        if not title and not header and len(cells) >= 3 and catalog.nonnegative_int(cells[0]) is not None:
            if catalog.nonnegative_int(cells[1]) is not None:
                title_col, title = 0, cells[0]
        if not title:
            title = next((v.splitlines()[0].strip() for v in cells if v and not edit_names.match(v)
                          and catalog.nonnegative_int(v) is None and v not in {"草稿","草稿箱","未发布","未提交","删除","操作","保存","自动保存"}
                          and not re.match(r"^\d{4}[-/.]\d",v)), "")
        if not title:
            continue
        edit_candidates = row.get_by_role("button", name=edit_names).or_(row.get_by_role("link", name=edit_names)).or_(
            row.locator("[title='编辑'], [title='编辑草稿'], [title='继续写作'], [aria-label='继续编辑']"))
        for selector in config.get("draft_edit_button", []):
            edit_candidates = edit_candidates.or_(row.locator(selector))
        icon_edit = row.locator("button,a,[role='button']").filter(has=row.locator(
            "[class*='icon-edit'], [class*='icon-write'], svg[data-icon='edit']"))
        edit_candidates = edit_candidates.or_(icon_edit)
        edit = _first_visible(edit_candidates)
        if edit is None or not edit.is_enabled():
            # Some layouts make the draft title itself the edit link.
            edit = _first_visible(row.locator("a[href*='/draft/'], a[href*='draft_id='], a[href*='/main/writer/'][href*='/publish/']"))
        if edit is None or not edit.is_enabled():
            continue
        tagged = row.get_attribute("data-draft-id")
        href = edit.get_attribute("href") or ""
        is_row_draft = bool(tagged or re.search(r"(?:/draft/|[?&]draft_id=)", href)
                         or tokens.intersection({"草稿","未提交","未发布","已保存为草稿"})
                         or row.get_attribute("data-status") in ("draft", "drafted"))
        if require_row_evidence and not is_row_draft:
            continue
        number, normalized = catalog.draft_title_parts(title)
        words = next((n for i, v in enumerate(cells) if i != title_col and
                      (n := catalog.nonnegative_int(v)) is not None and n > 0), 0)
        raw_id = tagged or row.get_attribute("data-item-id") or ""
        if not re.fullmatch(r"\d{6,}", raw_id):
            route_id = _editor_route(href)[1]
            link_id = re.search(r"(?:[?&](?:draft_id|item_id|chapter_id)=|/draft/\d+/)(\d{6,})(?:[/?#&]|$)", href)
            raw_id = route_id or (link_id[1] if link_id else "")
        fingerprint = sha256(f"{number}:{normalized}:{words}".encode("utf-8")).hexdigest()[:24]
        result.append((dict(draft_id=raw_id or f"row:{fingerprint}", chapter_num=number,
                            title=title, word_count=words, edit_url=""), edit))
    return result


_DRAFT_TOTAL = re.compile(r"^\s*共\s*([\d,，]+)\s*篇草稿\s*$")
_DRAFT_EMPTY = re.compile(r"^\s*(?:暂(?:时)?无草稿(?:文章)?|草稿箱为空|还没有草稿|没有草稿)\s*$")


def _draft_total(page):
    # The counter may be a sibling of the panel/table, not a child of it.
    labels = page.get_by_text(_DRAFT_TOTAL).evaluate_all(
        """nodes => nodes.filter(e => e.getClientRects().length &&
           getComputedStyle(e).visibility === 'visible').map(e => e.textContent)""")
    counts = {int(m[1].replace(",", "").replace("，", "")) for label in labels
              if (m := _DRAFT_TOTAL.fullmatch(label)) and re.search(r"\d", m[1])}
    if len(counts) > 1:
        raise _DraftIncomplete("页面同时显示多个草稿总数，未采用本次结果。", nonempty=True)
    return next(iter(counts), None)


def _draft_busy(page, scope):
    if scope is not page and scope.get_attribute("aria-busy", timeout=1000) == "true":
        return True
    return bool(scope.locator("[aria-busy=true]:visible,.arco-spin-loading:visible,"
                              ".arco-spin-icon:visible,.ant-spin-spinning:visible").count())


def _wait_draft_rows(page, scope, config, require_evidence, *, previous=None, book_id=None, book_name="", seen_ids=()):
    def rows_signature(items):
        return tuple((d["draft_id"],d["title"],d["word_count"]) for d,_ in items)
    stable = None
    empty_since = None
    empty_kind = None
    saw_items = bool(previous)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if book_id is not None:
            _require_book_manage(page, book_id, book_name)
        total = _draft_total(page)
        saw_items |= bool(total)
        if _draft_busy(page, scope):
            stable = empty_since = empty_kind = None
            page.wait_for_timeout(150)
            continue
        rows = _arco_drafts(scope, book_id) if book_id else None
        if rows is None:
            rows = _verified_draft_rows(scope, config, require_row_evidence=require_evidence)
        if book_id is not None:
            _require_book_manage(page, book_id, book_name)
        keys = tuple(row["draft_id"] for row, _ in rows)
        saw_items |= bool(rows)
        if rows and total != 0 and keys != previous and not set(keys).intersection(seen_ids):
            # During pagination both old and new rows can be visible together.
            if stable == rows_signature(rows):
                if len(set(keys)) != len(keys):
                    raise EditorNavigationError("同页存在重复草稿编号，已停止。")
                return rows
            stable = rows_signature(rows)
        else:
            stable = None
        # Numeric 0 is also the site's initial placeholder. Never use it as
        # a successful first read, or let it hide a partially painted table.
        kind = None
        if not saw_items and previous is None and not scope.locator(
                "tbody tr:not(.arco-table-empty-row):visible, [data-draft-id]:visible").count():
            if _first_visible(scope.get_by_text(_DRAFT_EMPTY)) is not None:
                kind = "explicit"
            elif total == 0:
                kind = "counter"
        if not kind or kind != empty_kind:
            empty_since = time.monotonic() if kind else None
            empty_kind = kind
        page.wait_for_timeout(150)
    if previous is not None:
        raise _DraftIncomplete("翻页后一直有重复编号或未加载完成，未将两页合并。", nonempty=True)
    if book_id is not None:
        _require_book_manage(page, book_id, book_name)
    total = _draft_total(page)
    if (not saw_items and not total and empty_since is not None and
            time.monotonic() - empty_since >= 2 and not _draft_busy(page, scope) and
            not scope.locator("tbody tr:not(.arco-table-empty-row):visible, [data-draft-id]:visible").count()):
        if empty_kind == "explicit" and _first_visible(scope.get_by_text(_DRAFT_EMPTY)) is not None:
            return []
        if empty_kind == "counter" and total == 0:
            raise _DraftIncomplete("只读到计数 0，未确认草稿箱为空。", zero_only=True)
    raise _DraftIncomplete("草稿箱加载未完成或没有明确空箱提示，未确认草稿数量。",
                           nonempty=saw_items or bool(total))


def _draft_pages(page, scope, config, require_evidence, *, book_id, book_name=""):
    previous = None
    seen = set()
    expected = None
    for _ in range(50):
        rows = _wait_draft_rows(page, scope, config, require_evidence, previous=previous,
                                book_id=book_id, book_name=book_name, seen_ids=seen)
        keys = tuple(row["draft_id"] for row, _ in rows)
        seen.update(keys)
        total = _draft_total(page)
        if total is not None:
            if expected is not None and total != expected:
                raise _DraftIncomplete("翻页期间官网草稿总数发生变化。", nonempty=True)
            expected = total
        if not rows and expected:
            raise _DraftIncomplete("官网计数与空箱提示不符。", nonempty=True)
        yield rows
        if not rows:
            return
        next_page = _first_visible(scope.get_by_role("button", name=re.compile(r"^(下一页|Next page)$", re.I)).or_(
            scope.locator("[title='下一页'], [aria-label='下一页'], [class*='pagination-next']")))
        if next_page is None or not next_page.is_enabled() or next_page.evaluate(
                "(e) => !!e.closest('[disabled],[aria-disabled=true],[class*=-disabled]')"):
            if expected is not None and len(seen) != expected:
                raise _DraftIncomplete(f"官网显示 {expected} 篇，只核对到 {len(seen)} 篇，未采用不完整列表。",
                                       nonempty=True, expected=expected)
            return
        previous = keys
        _require_book_manage(page, book_id, book_name)
        next_page.click(timeout=2500)
    raise EditorNavigationError("草稿页超过核对上限，未将部分结果当成完整列表。")


def _read_filtered_published_total(page):
    total = _first_visible(page.locator(_PAGINATION_TOTAL))
    if total is not None:
        return catalog.published_from_text(total.inner_text(timeout=1200), selected_published=True)
    return None


def _count_with_status_filter(page):
    # A total from one selected volume must never be displayed as the total for the whole book.
    volume = _first_visible(page.get_by_text(re.compile(r"^\s*(?:第[一二两三四五六七八九十百\d]+卷\s*[:：]|全部分卷\s*$)")))
    if volume is not None and volume.inner_text().strip() != "全部分卷":
        try:
            volume.click(timeout=1800)
            option = _first_visible(page.get_by_role("option", name="全部分卷", exact=True).or_(
                page.locator("[class*='select-option']").filter(has_text=re.compile(r"^\s*全部分卷\s*$"))))
            if option is None:
                return None
            option.click(timeout=1800)
            if not volume.is_visible() and not page.get_by_text("全部分卷", exact=True).first.is_visible():
                return None
        except Exception:
            return None
    original_total = _read_filtered_published_total(page)
    label = _first_visible(page.get_by_text(re.compile(r"^\s*审核状态(?:\s*[:：])?(?:\s*(?:全部|已发布|待审核|审核中))?")))
    if label is None:
        return None
    group = label
    combo = None
    for _ in range(4):
        controls = group.locator("select, [role='combobox'], [class$='-select'], [class*='select-view']")
        combo = _first_visible(controls)
        if combo is not None:
            break
        group = group.locator("..")
    if combo is None:
        return None
    try:
        if combo.evaluate("el => el.tagName === 'SELECT'"):
            combo.select_option(label="已发布", timeout=2200)
            if combo.evaluate("el => el.selectedOptions[0]?.textContent.trim()") != "已发布":
                return None
        else:
            combo.click(timeout=2200)
            option = _first_visible(page.get_by_role("option", name="已发布", exact=True).or_(
                page.locator("[class*='select-option']:not([class*='disabled'])").filter(has_text=_PUBLISHED_TAB_NAMES)))
            if option is None:
                return None
            option.click(timeout=2200)
            value = combo.evaluate("el => (el.innerText || el.querySelector('input')?.value || '').trim()")
            if value != "已发布":
                return None
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            page.wait_for_timeout(160)
            count = _read_filtered_published_total(page)
            if count is not None and count != original_total:
                return count
        # An unchanged generic total may still belong to the unfiltered view.
        return None
    except Exception:
        return None



def _probe_book_chapters(page, book, selectors):
    """Do not conflate chapter-count errors, pending load, and disabled permission."""
    page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=15000)
    if not _same_book_manage(page, str(book["fanqie_book_id"]), book.get("book_name", "")):
        return None, None
    create_controls = page.get_by_role("button", name=_NEW_CHAPTER_NAMES).or_(
        page.get_by_role("link", name=_NEW_CHAPTER_NAMES))
    for selector in selectors.get("navigation", {}).get("new_chapter_button", []):
        if "去写作" not in selector:
            create_controls = create_controls.or_(page.locator(selector))
    deadline = time.monotonic() + 7
    creatable = None
    try:
        while time.monotonic() < deadline:
            nodes = [node for node in create_controls.all() if node.is_visible()]
            if any(node.is_enabled() and not node.evaluate(
                    "el => !!el.closest('[aria-disabled=true], [disabled], [class*=\"-disabled\"]')") for node in nodes):
                creatable = True
                break
            if nodes:
                creatable = False
                # After initial render a chapter action can momentarily be disabled.
                page.wait_for_timeout(500)
                if all(not node.is_enabled() or node.evaluate(
                       "el => !!el.closest('[aria-disabled=true], [disabled], [class*=\"-disabled\"]')") for node in nodes):
                    break
            else:
                page.wait_for_timeout(150)
    except Exception:
        creatable = None
    try:
        return creatable, _probe_published_count(page)
    except Exception:
        return creatable, None


def _probe_published_count(page):
    published = catalog.published_from_text(page.locator("body").inner_text(timeout=4000))
    tab = _first_visible(page.get_by_role("tab", name=_PUBLISHED_TAB_NAMES).or_(
        page.locator(_TAB_LIKE).filter(has_text=_PUBLISHED_TAB_NAMES)))
    if published is not None:
        return published
    if tab is None:
        return _count_with_status_filter(page)
    try:
        tab.click(timeout=2200)
        # 确认“已发布”标签激活后，再读取分页总数，避免拿到全量或草稿数。
        page.wait_for_timeout(700)
        selected = tab.evaluate(r"""el => {
            const item = el.closest('[role=tab], [role=radio], [class*=tabs-tab], [class*=tabs-item], [class*=tab-item]') || el;
            return item.getAttribute('aria-selected') === 'true' || item.getAttribute('aria-checked') === 'true' ||
                /(?:^|[\s_-])(?:active|selected|checked)(?:$|[\s_-])/i.test(String(item.className));
        }""")
        if selected:
            total = _first_visible(page.locator(_PAGINATION_TOTAL))
            if total is not None:
                published = catalog.published_from_text(total.inner_text(timeout=1500), selected_published=True)
    except Exception:
        pass
    return published if published is not None else _count_with_status_filter(page)


@dataclass
class TaskStatus:
    state: str = "idle"
    book_id: str = ""
    book_name: str = ""
    mode: str = "draft"
    dry_run: bool = True
    total: int = 0
    completed: int = 0
    succeeded: int = 0
    failed: int = 0
    current_chapter: Optional[int] = None
    current_title: str = ""
    alarm_message: str = ""
    started_at: str = ""
    finished_at: str = ""
    failed_chapters: List[int] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "book_id": self.book_id,
            "book_name": self.book_name,
            "mode": self.mode,
            "dry_run": self.dry_run,
            "total": self.total,
            "completed": self.completed,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "current_chapter": self.current_chapter,
            "current_title": self.current_title,
            "alarm_message": self.alarm_message,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "failed_chapters": list(self.failed_chapters),
            "progress_percent": int((self.completed / self.total) * 100) if self.total > 0 else 0,
        }


class FanqieAutomator:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_requested = False

        self._status = TaskStatus()
        self._logs: Deque[Dict[str, str]] = deque(maxlen=500)
        self._log_seq = 0
        self._worker_thread: Optional[threading.Thread] = None
        self._login_thread: Optional[threading.Thread] = None
        self._sync_thread: Optional[threading.Thread] = None
        self._draft_thread: Optional[threading.Thread] = None
        self._browser_alive = False
        self._login_waiting = False
        self._force_check_login = threading.Event()
        self._books_sync_version = 0
        self._draft_sync_version = 0
        self._draft_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._draft_fetch: Dict[str, Dict[str, Any]] = {}

    def update_busy(self) -> bool:
        with self._lock:
            return self._status.state in ("running", "paused") or any(
                thread is not None and thread.is_alive()
                for thread in (self._worker_thread, self._login_thread, self._sync_thread, self._draft_thread)
            )

    def emit_log(self, level: str, message: str) -> None:
        with self._lock:
            self._log_seq += 1
            entry = {
                "seq": str(self._log_seq),
                "time": datetime.now().strftime("%H:%M:%S"),
                "level": level.upper(),
                "message": message,
            }
            self._logs.append(entry)

    def get_logs(self, after_seq: int = 0) -> List[Dict[str, str]]:
        with self._lock:
            return [item for item in self._logs if int(item["seq"]) > after_seq]

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            data = self._status.to_dict()
            data["browser_open"] = self._browser_alive
            data["login_waiting"] = self._login_waiting
            data["books_sync_version"] = self._books_sync_version
            data["draft_sync_version"] = self._draft_sync_version
            data["draft_fetch"] = {key: dict(value) for key, value in self._draft_fetch.items()}
            data["session"] = storage.get_session_state()
            return data

    def get_cached_drafts(self, book_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._draft_cache.get(book_id, []))

    def pause(self) -> None:
        with self._lock:
            if self._status.state == "running":
                self._pause_event.clear()
                self._status.state = "paused"
        self.emit_log("WARN", "已暂停执行。点击「继续」可从当前步骤恢复。")

    def resume(self) -> None:
        with self._lock:
            if self._status.state == "paused":
                self._pause_event.set()
                self._status.state = "running"
        self.emit_log("INFO", "已恢复执行。")

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            self._pause_event.set()
            if self._status.state in ("running", "paused"):
                self._status.state = "stopped"
        self.emit_log("WARN", "收到停止指令，将在当前安全点结束任务。")

    def _check_control(self) -> None:
        while not self._pause_event.is_set():
            if self._stop_requested:
                raise TaskStoppedError("用户已停止任务")
            time.sleep(0.25)
        if self._stop_requested:
            raise TaskStoppedError("用户已停止任务")

    def _sleep_with_control(self, seconds: float) -> None:
        end_time = time.time() + seconds
        while time.time() < end_time:
            self._check_control()
            time.sleep(min(0.25, max(0.0, end_time - time.time())))

    def _launch_persistent_context(self, playwright_obj: Any, headless: bool = False):
        storage.ensure_dirs()
        if headless:
            # The Playwright owner closes this browser even when a task raises.
            # Its temporary Firefox profile never acquires the interactive lock.
            state = storage.STORAGE_STATE_FILE
            options = {"storage_state": str(state)} if state.is_file() else {}
            try:
                browser = playwright_obj.firefox.launch(headless=True)
                ctx = browser.new_context(no_viewport=True, locale="zh-CN", **options)
            except Exception as exc:
                raise RuntimeError("后台 Firefox 启动或恢复登录失败。请先关闭本工具的登录窗口，再重试；若仍失败，请重新登录。") from exc
        else:
            ctx = playwright_obj.firefox.launch_persistent_context(
                user_data_dir=str(storage.BROWSER_PROFILE_DIR),
                headless=False,
                no_viewport=True,
                locale="zh-CN",
            )
        self.emit_log("INFO", "已在后台启动内置 Firefox。" if headless else "已打开内置 Firefox 登录窗口。")
        if not headless and _restore_saved_cookies_if_needed(ctx):
            self.emit_log("INFO", "已恢复此应用保存的番茄登录状态。")
        return ctx

    # -------------------- 内部：同步书籍列表 --------------------

    def _run_book_sync_internal(self, headless: bool = True) -> Dict[str, Any]:
        from playwright.sync_api import sync_playwright

        selectors = storage.get_selectors()
        url = selectors.get("urls", {}).get("writer_home", "https://fanqienovel.com/main/writer/book-manage")
        found_books: Dict[str, Dict[str, Any]] = {}

        with sync_playwright() as p:
            ctx = self._launch_persistent_context(p, headless=headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def _on_response(resp: Any) -> None:
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "json" not in ct:
                        return
                    u = resp.url.lower()
                    if any(k in u for k in ("book", "writer", "author", "novel", "list")):
                        data = resp.json()
                        _extract_books_from_json_payload(data, found_books)
                except Exception:
                    pass

            page.on("response", _on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(3500)

            has_cookies = _has_fanqie_auth_cookies(ctx)
            dom_logged_in, author_name = _extract_books_and_author_from_page(page, found_books)
            logged_in = bool(has_cookies or dom_logged_in)

            if logged_in and not found_books and "book-manage" not in page.url:
                try:
                    page.goto("https://fanqienovel.com/main/writer/book-manage", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(3000)
                    _, author_name2 = _extract_books_and_author_from_page(page, found_books)
                    author_name = author_name or author_name2
                except Exception:
                    pass

            if logged_in:
                page.remove_listener("response", _on_response)
                total = len(found_books)
                for index, book in enumerate(found_books.values(), start=1):
                    self.emit_log("INFO", f"正在核对作品 {index}/{total}：《{book['book_name']}》")
                    try:
                        creatable, published = _probe_book_chapters(page, book, selectors)
                    except Exception:
                        creatable, published = None, None
                    book["can_create_chapter"] = creatable
                    if published is not None:
                        book["published_count"] = published
                    book.setdefault("published_count", None)
                _save_context_cookies(ctx)
            ctx.close()

        if not logged_in:
            storage.save_session_state(False, "")
            return {"logged_in": False, "author_name": "", "books": [], "merged": {"added": 0, "updated": 0}}

        storage.save_session_state(True, author_name)
        book_list = list(found_books.values())
        merged = storage.upsert_synced_books(book_list, refresh_catalog=bool(book_list))
        with self._lock:
            self._books_sync_version += 1
        return {
            "logged_in": True,
            "author_name": author_name,
            "books": book_list,
            "merged": merged,
        }

    # -------------------- 登录浏览器 --------------------

    @_serialized_start
    def open_login_browser(self, target_url: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务再打开登录浏览器。")
            if self._login_thread and self._login_thread.is_alive():
                self._force_check_login.set()
                return {"ok": True, "message": "登录浏览器已打开，正在立即检测你的登录状态..."}
            self._require_background_idle()

        selectors = storage.get_selectors()
        url = (target_url or "").strip() or selectors.get("urls", {}).get(
            "writer_home", "https://fanqienovel.com/main/writer/book-manage"
        )
        self._force_check_login.clear()

        def _login_worker() -> None:
            storage.ensure_dirs()
            self._browser_alive = True
            self._login_waiting = True
            self.emit_log("INFO", f"正在打开番茄小说作家专区：{url}")

            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as p:
                    context = self._launch_persistent_context(p, headless=False)
                    logged_in = False
                    try:
                        page = context.pages[0] if context.pages else context.new_page()
                        page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        self.emit_log("INFO", "请在内置 Firefox 窗口中完成番茄登录。登录后会尝试同步作品。")
                        while context.pages:
                            self._force_check_login.clear()
                            for tab in context.pages:
                                parsed = urlsplit(tab.url)
                                host = parsed.hostname or ""
                                if parsed.scheme != "https" or not (host == "fanqienovel.com" or host.endswith(".fanqienovel.com")):
                                    continue
                                if not parsed.path.startswith("/main/writer"):
                                    continue
                                logged_in = _has_fanqie_auth_cookies(context) or _extract_books_and_author_from_page(tab, {})[0]
                                if logged_in:
                                    _save_context_cookies(context)
                                    break
                            if logged_in:
                                break
                            remaining = context.pages
                            if not remaining:
                                break
                            try:
                                remaining[0].wait_for_timeout(900)
                            except Exception:
                                if not context.pages:
                                    break
                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass
                if logged_in:
                    res = self._run_book_sync_internal(headless=True)
                    if res["logged_in"]:
                        self.emit_log("SUCCESS", f"登录成功，已同步 {len(res['books'])} 本作品。")
                    else:
                        self.emit_log("WARN", "未确认登录状态，可点击「一键获取书籍」重试。")
            except Exception as exc:
                self.emit_log("WARN", f"内置 Firefox 登录窗口退出：{exc}")
            finally:
                self._browser_alive = False
                self._login_waiting = False

        self._login_thread = threading.Thread(target=_login_worker, daemon=True)
        self._login_thread.start()
        return {"ok": True, "message": "正在打开内置 Firefox 登录窗口，请在窗口内手动登录。"}

    # -------------------- 一键获取书籍 --------------------

    def _require_background_idle(self):
        for thread, name in ((self._sync_thread, "同步作品"), (self._draft_thread, "读取草稿箱")):
            if thread is not None and thread.is_alive():
                raise RuntimeError(f"正在{name}，请等本次操作结束。")

    @_serialized_start
    def sync_books_async(self) -> Dict[str, Any]:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务。")
            if self._login_thread and self._login_thread.is_alive():
                self._force_check_login.set()
                return {"ok": True, "message": "正在立即检测已打开的登录浏览器并同步书籍，请稍候..."}
            if self._sync_thread and self._sync_thread.is_alive():
                return {"ok": True, "message": "正在获取书籍中，请稍候..."}
            self._require_background_idle()

        def _sync_worker() -> None:
            self._browser_alive = True
            self.emit_log("INFO", "正在连接番茄小说作家专区获取书籍列表...")
            try:
                res = self._run_book_sync_internal(headless=True)
                if not res["logged_in"]:
                    self.emit_log("WARN", "检测到当前未登录番茄作家专区，请先点击右上角「打开浏览器登录」。")
                else:
                    who = f"（{res['author_name']}）" if res["author_name"] else ""
                    cnt = len(res["books"])
                    if cnt > 0:
                        self.emit_log(
                            "SUCCESS",
                            f"已确认登录{who}！共获取到 {cnt} 本作品（新增 {res['merged']['added']} 本，更新 {res['merged']['updated']} 本）。",
                        )
                    else:
                        self.emit_log(
                            "WARN",
                            f"已确认登录{who}，但页面未解析到作品卡片（可在「多书管理」中手动添加）。",
                        )
            except Exception as exc:
                self.emit_log("ERROR", f"获取书籍失败：{exc}")
            finally:
                self._browser_alive = False

        self._sync_thread = threading.Thread(target=_sync_worker, daemon=True)
        self._sync_thread.start()
        return {"ok": True, "message": "正在后台自动获取番茄作家专区书籍列表，请稍候几秒..."}

    # -------------------- 一键拉取指定书籍的草稿箱列表 --------------------

    @_serialized_start
    def fetch_drafts_async(self, book_id: str) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍，请先获取或添加书籍。")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先关闭登录浏览器窗口。")
            self._require_background_idle()
            if any(task["state"] == "running" for task in self._draft_fetch.values()):
                raise RuntimeError("正在读取草稿箱，请等本次拉取完成。")
            self._draft_cache.pop(book_id, None)
            self._draft_fetch[book_id] = {"state": "running", "message": "正在读取番茄草稿箱…"}

        def _draft_worker() -> None:
            self._browser_alive = True
            state, drafts, message = "error", [], "草稿箱读取未完成。"
            try:
                from playwright.sync_api import sync_playwright
                draft_cfg = storage.get_selectors().get("draft_box", {})
                fq_bid = str(book.get("fanqie_book_id") or "").strip()
                if not fq_bid:
                    m = re.search(r"/chapter-manage/(\d+)", book.get("writer_url") or "")
                    fq_bid = m[1] if m else ""
                self.emit_log("INFO", f"正在拉取《{book['book_name']}》的草稿箱文章列表…")
                with sync_playwright() as p:
                    ctx = self._launch_persistent_context(p, headless=True)
                    try:
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()
                        prior_nonempty = False
                        prior_total = None
                        for attempt in range(2):
                            page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=30000)
                            scope, require_evidence = _open_verified_drafts(
                                page, fq_bid, draft_cfg, book_name=book["book_name"])
                            try:
                                unique = catalog.merge_drafts(
                                    row for rows in _draft_pages(page, scope, draft_cfg, require_evidence,
                                                                 book_id=fq_bid, book_name=book["book_name"])
                                    for row, _ in rows)
                                if not unique and prior_nonempty:
                                    raise _DraftIncomplete("两次读取结果冲突，未确认草稿箱为空。")
                                total = _draft_total(page)
                                if total is None:
                                    total = prior_total
                                if total is not None and total != len(unique):
                                    raise _DraftIncomplete(
                                        f"官网显示 {total} 篇，合并后仅 {len(unique)} 篇，未采用本次结果。",
                                        nonempty=bool(total or unique), expected=total)
                                break
                            except _DraftIncomplete as exc:
                                if attempt:
                                    raise
                                prior_nonempty = exc.nonempty
                                prior_total = exc.expected
                                self.emit_log("WARN", f"{exc} 正在重新拉取（1/1），仅刷新列表。")
                    finally:
                        ctx.close()
                drafts = sorted(unique, key=lambda x: (x.get("chapter_num") is None, x.get("chapter_num") or 0, x.get("title", "")))
                state = "success" if drafts else "empty"
                message = f"已核对《{book['book_name']}》草稿箱，读取到 {len(drafts)} 篇草稿。" if drafts else f"已核对《{book['book_name']}》官网空箱提示，暂无草稿。"
                self.emit_log("SUCCESS" if drafts else "INFO", message)
            except Exception as exc:
                message = f"拉取草稿箱失败：{exc}"
                self.emit_log("ERROR", message)
            finally:
                with self._lock:
                    if state in ("success", "empty"):
                        self._draft_cache[book_id] = drafts
                    self._draft_sync_version += 1
                    self._draft_fetch[book_id] = {"state": state, "count": len(drafts), "message": message,
                                                  "version": self._draft_sync_version}
                self._browser_alive = False

        self._draft_thread = threading.Thread(target=_draft_worker, daemon=True)
        self._draft_thread.start()
        return {"ok": True, "message": f"正在拉取《{book['book_name']}》草稿箱文章，请稍候…"}

    def _find_first_visible(
        self,
        page: Any,
        selectors: List[str],
        timeout_ms: int = 8000,
        root: Any = None,
    ) -> Tuple[Any, str]:
        scope = root if root is not None else page
        deadline = time.time() + timeout_ms / 1000.0
        last_err = ""
        while time.time() < deadline:
            self._check_control()
            for sel in selectors:
                try:
                    loc = scope.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        return loc, sel
                except Exception as exc:
                    last_err = str(exc)
            page.wait_for_timeout(200)
        raise TimeoutError(f"未找到可见控件，已尝试选择器：{selectors}（最后错误：{last_err}）")

    def _try_read_text(self, page: Any, selectors: List[str]) -> str:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    txt = (loc.inner_text(timeout=1500) or "").strip()
                    if txt:
                        return txt
            except Exception:
                continue
        return ""

    @staticmethod
    def _read_book_headings(scopes, configured, expected_book):
        # Old installations can keep the broad header/title selector in saved settings.
        # Book-name selectors take precedence over generic headings in every frame.
        generic_selector = "[class*='header'] [class*='title']"
        specific = (".publish-header-book-name", "[class*='book-name']", "[class*='bookName']", "[data-book-name]")
        section_names = {"章节管理", "草稿箱", "作品管理", "新建章节", "编辑章节", "发布设置"}
        saw_section_heading = False
        for group in (dict.fromkeys((*specific, *(sel for sel in configured if sel != generic_selector))),
                      (generic_selector,) if generic_selector in configured else ()):
            found = {}
            for scope in scopes:
                for selector in group:
                    try:
                        for node in scope.locator(selector).all():
                            if not node.is_visible():
                                continue
                            title = (node.get_attribute("data-book-name", timeout=500)
                                     or node.inner_text(timeout=500) or "").strip()
                            compact = re.sub(r"\s+", "", title)
                            # The writing-assistant panel can be rendered before the book header.
                            if re.fullmatch(r"想要更准确的卡文灵感[？?]试试添加更多设定[。！!]*", compact):
                                continue
                            if compact in section_names:
                                saw_section_heading = True
                            elif title:
                                # A generic panel heading may corroborate a name, never contradict it.
                                if selector == generic_selector and not check_book_name_match(expected_book, title):
                                    continue
                                found.setdefault(normalize_book_name(title), title)
                    except Exception:
                        continue
            if found:
                return tuple(found.values()), saw_section_heading
        return (), saw_section_heading

    def _verify_anti_mixup(
        self,
        page: Any,
        book: Dict[str, Any],
        selectors: Dict[str, Any],
        stage_label: str,
        editor_scope: Any = None,
        *,
        verified_list_draft_id: str = "",
        new_chapter: bool = False,
    ) -> None:
        anti_cfg = selectors.get("anti_mixup", {})
        book_title_sels = anti_cfg.get("book_title_selectors", [])
        last_sub_sels = anti_cfg.get("last_submitted_selectors", [])

        scopes = (page, editor_scope) if editor_scope is not None and editor_scope is not page else (page,)
        expected_book = book["book_name"]
        books, saw_section = self._read_book_headings(scopes, book_title_sels, expected_book)
        book_id = str(book.get("fanqie_book_id") or "")
        matched_editor = False
        if new_chapter and editor_scope is not None and book_id.isascii() and book_id.isdigit():
            # _open_editor_page already checked the management route. Recheck both
            # the top page and the active form frame, including after writing.
            if not books:
                page.wait_for_timeout(400)
                self._check_control()
                books, saw_section = self._read_book_headings(scopes, book_title_sels, expected_book)
            for scope in scopes:
                url = scope.url
                if not _editor_site_scope(page, scope):
                    raise AntiMixupError("编辑器已离开番茄作家专区，已停止。")
                actual, _ = _editor_route(url)
                if actual and actual != book_id:
                    raise AntiMixupError("编辑器地址中的作品编号与所选作品不一致，已停止。")
                if urlsplit(url).path.startswith("/main/writer/chapter-manage/") and not _same_book_manage(scope, book_id, expected_book):
                    raise AntiMixupError("章节管理页与所选作品不一致，已停止。")
                if actual == book_id:
                    matched_editor = True

        wrong_book = next((title for title in books if not check_book_name_match(expected_book, title)), None)
        if wrong_book:
            raise AntiMixupError(
                f"【防发串报警｜{stage_label}】页面书名不一致！当前选中书籍为《{expected_book}》，"
                f"但页面书名处读到「{wrong_book}」，已立即中止任务以防发串！"
            )

        if books:
            evidence = f"页面书名「{books[0]}」匹配《{expected_book}》"
        elif matched_editor:
            evidence = f"已核对《{expected_book}》的章节管理页和新建章节编辑器作品编号 {book_id}"
        elif saw_section and verified_list_draft_id.isdigit() and editor_scope is None:
            _require_book_manage(page, str(book.get("fanqie_book_id") or ""), expected_book)
            evidence = (f"页眉是栏目名；已核对《{expected_book}》的草稿箱地址、"
                        f"草稿编号 {verified_list_draft_id} 和章节信息，打开编辑器后仍核对书名")
        else:
            raise AntiMixupError(
                f"【防发串报警｜{stage_label}】未能在页面左上角读取到书名，无法确认当前后台书籍！"
                f"请检查是否已登录、链接是否正确，或在「选择器配置」中调整 anti_mixup.book_title_selectors。"
            )

        observed_last_text = self._try_read_text(page, last_sub_sels)
        if not observed_last_text and editor_scope is not None and editor_scope is not page:
            observed_last_text = self._try_read_text(editor_scope, last_sub_sels)
        if observed_last_text:
            obs_ch = extract_chapter_number_from_text(observed_last_text)
            expected_last_str = (book.get("expected_last_chapter") or "").strip()
            progress = storage.get_book_progress(book["id"])
            local_last = progress.get("last_submitted_chapter")

            self.emit_log(
                "INFO",
                f"[{stage_label}] 防发串核对通过：{evidence}，页面显示「{observed_last_text}」。",
            )

            if book.get("strict_last_chapter_check"):
                target_last = int(expected_last_str) if expected_last_str.isdigit() else local_last
                if target_last is not None and obs_ch is not None and obs_ch != int(target_last):
                    raise AntiMixupError(
                        f"【防发串报警｜{stage_label}】「上次提交」章号不一致！预期为第 {target_last} 章，"
                        f"页面显示为第 {obs_ch} 章（{observed_last_text}），已立即停止！"
                    )
        else:
            self.emit_log(
                "INFO",
                f"[{stage_label}] 防发串核对通过：{evidence}。",
            )

    def _fill_input_clean(self, locator: Any, value: str) -> None:
        locator.click()
        locator.fill("")
        locator.fill(value)

    def _fill_content_editor(self, page: Any, editor_loc: Any, content: str) -> None:
        tag_name = editor_loc.evaluate("el => el.tagName.toLowerCase()")
        editor_loc.click()
        if tag_name in ("textarea", "input"):
            editor_loc.fill(content)
        elif editor_loc.get_attribute("contenteditable") == "plaintext-only":
            editor_loc.fill(content)
        else:
            # Select only the verified editor; let rich editors apply their own
            # paste parser rather than replacing React/ProseMirror DOM nodes.
            editor_loc.evaluate("""el => {
                el.focus();
                const range = el.ownerDocument.createRange();
                range.selectNodeContents(el);
                const selection = el.ownerDocument.getSelection();
                selection.removeAllRanges();
                selection.addRange(range);
            }""")
            handled = editor_loc.evaluate(r"""(el, text) => {
                const data = new DataTransfer();
                data.setData('text/plain', text);
                const event = new ClipboardEvent('paste', {
                    clipboardData: data, bubbles: true, cancelable: true, composed: true
                });
                // Firefox's native ClipboardEvent can mask a synthetic transfer
                // while it dispatches. Keep the supplied local DataTransfer.
                Object.defineProperty(event, 'clipboardData', {value: data});
                return !el.dispatchEvent(event);
            }""", content)
            if handled:
                return
            editor_loc.fill("")
            paragraphs = content.split("\n")
            for idx, para in enumerate(paragraphs):
                self._check_control()
                if para:
                    page.keyboard.insert_text(para)
                if idx < len(paragraphs) - 1:
                    editor_loc.press("Enter")

    def _verify_written_chapter(self, page, fields, number, title, body, *, settle=False):
        expected = _body_paragraphs(body)
        deadline = time.monotonic() + (2.0 if settle else 0.0)
        consecutive = 0
        while True:
            self._check_control()
            number_field, title_field, editor = fields()
            actual = _read_editor_value(editor)
            observed = _body_paragraphs(actual)
            mismatches = [label for label, same in (
                ("章号", _read_editor_value(number_field).strip() == number),
                ("标题", _read_editor_value(title_field) == title),
                ("正文", bool(expected) and observed == expected),
            ) if not same]
            if not mismatches:
                consecutive += 1
                if consecutive >= (2 if settle else 1):
                    if settle and body != actual:
                        self.emit_log("INFO", f"仅排版不同，正文已逐段核对一致（{len(expected)} 个非空段）。")
                    return
            else:
                consecutive = 0
            if time.monotonic() >= deadline:
                human = "、".join(mismatches) or "编辑器"
                info = ""
                if "正文" in mismatches:
                    info = f"（已忽略空行和段首尾空白，{_body_difference(expected, observed)}；非平台字数统计）"
                raise EditorNavigationError(f"{human}填写后未能稳定核对{info}，已停止；本章未点击保存或发布。")
            page.wait_for_timeout(120)

    @staticmethod
    def _switch_state(switch_loc):
        state_script = r"""el => {
            const input = el.matches('input[type=checkbox]') ? el : el.querySelector('input[type=checkbox]');
            if (input) return input.checked;
            const aria = el.getAttribute('aria-checked') ?? el.getAttribute('aria-pressed');
            if (aria === 'true' || aria === 'false') return aria === 'true';
            const data = el.getAttribute('data-state');
            if (['on','checked','true'].includes(data)) return true;
            if (['off','unchecked','false'].includes(data)) return false;
            if (el.matches('.arco-switch-checked,.byte-switch-checked,.ant-switch-checked')) return true;
            if (el.matches('.arco-switch-unchecked,.byte-switch-unchecked,.ant-switch-unchecked')) return false;
            return null;
        }"""
        return switch_loc.evaluate(state_script, timeout=1200)

    def _set_switch_state(self, switch_loc: Any, desired_on: bool) -> None:
        before = self._switch_state(switch_loc)
        if before is None:
            raise EditorNavigationError("未能识别「定时发布」开关当前状态；本章未提交。")
        if before != desired_on:
            self._check_control()
            switch_loc.click()
        deadline = time.monotonic() + 1.8
        while time.monotonic() < deadline:
            self._check_control()
            if self._switch_state(switch_loc) is desired_on:
                return
            time.sleep(0.1)
        raise EditorNavigationError("未能核对「定时发布」开关设置结果；本章未提交。")

    def _close_picker_panels(self, page, scope, field, panel) -> bool:
        """Close open arco picker popups by clicking the publish dialog title (a neutral area).

        Fanqie's date picker has no confirm button (only a "今天" footer), so its popup stays
        open after typing a date; arco closes popups on an outside click, not on blur.
        """
        if not panel.count():
            return True
        title = field.locator("xpath=ancestor::*[contains(concat(' ', normalize-space(@class), ' '), ' arco-modal ')][1]") \
            .locator(".arco-modal-title")
        for _ in range(2):
            self._check_control()
            try:
                # Never click arbitrary coordinates outside the dialog.
                if title.count() != 1 or not title.evaluate(
                    "el => !el.closest('button, [role=button], a, label')", timeout=800
                ):
                    return not panel.count()
                title.click(timeout=1200)
            except Exception:
                pass
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if not panel.count():
                    return True
                page.wait_for_timeout(100)
        return not panel.count()

    def _choose_calendar_date(self, page, panel, value):
        """Use only the requested month's own day, never a neighbouring-month duplicate."""
        cells = panel.locator(".arco-picker-cell:visible")
        header = panel.locator(".arco-picker-header-value:visible")
        if not cells.count() and not header.count():
            return False  # Plain editable picker with no day grid.
        target = datetime.strptime(value, "%Y-%m-%d")
        wanted = target.year * 12 + target.month

        def month():
            if panel.count() != 1 or header.count() != 1:
                raise EditorNavigationError("排期日历不唯一；本章未提交。")
            label = re.sub(r"\s+", "", header.inner_text(timeout=900))
            match = re.fullmatch(r"(\d{4})[年/-](0?[1-9]|1[0-2])月?", label)
            if not match:
                raise EditorNavigationError("未识别日历年月，未按单独的日号选取；本章未提交。")
            return int(match[1]) * 12 + int(match[2])

        current = month()
        if abs(current - wanted) > 12:
            raise EditorNavigationError(f"目标日期 {value} 距当前日历超过 12 个月，请检查排期；本章未提交。")
        while current != wanted:
            self._check_control()
            step = 1 if current < wanted else -1
            icon = "right" if step == 1 else "left"
            arrow = panel.locator(f".arco-picker-header-icon:visible:has(.arco-icon-{icon})")
            if arrow.count() != 1 or arrow.evaluate(
                "el => !!el.closest('[disabled],[aria-disabled=true],.arco-picker-header-icon-hidden')"
            ):
                raise EditorNavigationError(f"日历未开放切换至 {value} 所在月份；本章未提交。")
            arrow.click(timeout=1300)
            end = time.monotonic() + 1.3
            while time.monotonic() < end and month() == current:
                page.wait_for_timeout(80)
            if month() != current + step:
                raise EditorNavigationError("日历翻月与目标不符；本章未提交。")
            current += step
            page.wait_for_timeout(120)
        day = panel.locator(".arco-picker-cell-in-view:visible:not(.arco-picker-cell-hidden)").filter(
            has_text=re.compile(rf"^\s*(?:{target.day}|{target.day:02d})\s*$"))
        if day.count() != 1 or month() != wanted:
            raise EditorNavigationError(f"日历未唯一匹配 {value}；本章未提交。")
        if day.evaluate("""el => !!el.closest(
            '.arco-picker-cell-disabled,[aria-disabled=true],[disabled],[inert]'
        )""", timeout=900):
            raise EditorNavigationError(f"官网日历已禁用 {value}，请检查可选日期；本章未提交。")
        self._check_control()
        day.click(timeout=1600)
        return True

    def _choose_time_columns(self, page, panel, value):
        """Select only exact enabled clock cells; hour selection can rebuild minutes."""
        columns = panel.locator(".arco-timepicker-list:visible")
        count = columns.count()
        if not count:
            return False
        if count not in (2, 3):
            raise EditorNavigationError("未能区分时间面板的时、分列；本章未提交。")
        parts = [*value.split(":"), "00"]
        for index, unit in enumerate(("小时", "分钟", "秒")[:count]):
            self._check_control()
            if panel.count() != 1 or columns.count() != count:
                raise EditorNavigationError("时间面板已变化，未能核对时间；本章未提交。")
            text = parts[index]
            cells = columns.nth(index).locator("li.arco-timepicker-cell:visible")
            if cells.filter(has_text=re.compile(r"^\s*(?:[aApP][mM]|上午|下午)\s*$")).count():
                raise EditorNavigationError("检测到十二小时制时间面板，未按二十四小时制代选；本章未提交。")
            option = cells.filter(has_text=re.compile(rf"^\s*(?:{text}|{int(text)})\s*$"))
            if option.count() != 1:
                raise EditorNavigationError(f"官网时间面板未提供唯一的{unit}选项 {text}（目标 {value}），"
                                            "请检查可选时段及分钟间隔；本章未提交。")
            if option.evaluate("""el => !!el.closest(
                '.arco-timepicker-cell-disabled,[aria-disabled=true],[disabled],[inert]'
            )""", timeout=900):
                raise EditorNavigationError(f"官网已禁用{unit}选项 {text}（目标 {value}），"
                                            "请按官网可选时间调整排期；本章未提交。")
            option.click(timeout=1800)
            page.wait_for_timeout(120)
        return True

    @staticmethod
    def _schedule_restriction(modal, field):
        """Use explicit inline validation or native input constraints, not guessed limits."""
        problem = field.evaluate("""el => {
            const v = el.validity;
            if (v?.rangeUnderflow && el.min) return '时间早于可选下限 ' + el.min;
            if (v?.rangeOverflow && el.max) return '时间晚于可选上限 ' + el.max;
            if (v?.stepMismatch) return '时间不符合官网可选间隔';
            return '';
        }""", timeout=1000)
        if problem:
            return problem
        messages = modal.locator(
            ".arco-form-message:visible,.arco-form-item-message:visible,[role=alert]:visible"
        ).all_inner_texts()
        for msg in messages:
            clean = " ".join(msg.split())
            if (len(clean) <= 140 and re.search("发布|时间|日期|提前|小时|分钟", clean)
                    and re.search("至少|必须|不能|不可|最早|最晚|请重新|不支持|限制|晚于|早于|不得", clean)):
                return clean
        return ""

    def _fill_schedule_field(self, page, scope, field, value):
        """Commit a picker selection through its own footer, never the publish footer."""
        is_picker = field.evaluate("el => !!el.closest('.arco-picker')", timeout=1200)
        panel = scope.locator(".arco-timepicker-container:visible,.arco-picker-container:visible")
        if is_picker and panel.count():
            try:
                panel.first.wait_for(state="hidden", timeout=800)
            except Exception:
                if not self._close_picker_panels(page, scope, field, panel):
                    raise EditorNavigationError("填写排期前已有其他选择面板打开且无法关闭；本章未提交。")
        is_time = bool(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value))
        selected = False
        if is_picker:
            field.click(timeout=1500)
            try:
                panel.first.wait_for(state="visible", timeout=900)
            except Exception:
                if not field.is_editable():
                    raise EditorNavigationError("未打开官网排期选择面板；本章未提交。")
            if panel.count() > 1:
                raise EditorNavigationError("排期面板不唯一；本章未提交。")
            if panel.count():
                page.wait_for_timeout(180)
                choose = self._choose_time_columns if is_time else self._choose_calendar_date
                selected = choose(page, panel, value)
        if not selected:
            if not field.is_editable():
                raise EditorNavigationError(f"官网排期控件只读，未找到可选项 {value}；本章未提交。")
            self._fill_input_clean(field, value)
        if is_picker:
            page.wait_for_timeout(200)
            if panel.count() > 1:
                raise EditorNavigationError("日期或时间面板不唯一；本章未提交。")
            ok = panel.get_by_role("button", name=re.compile(r"^(确定|确认)$"))
            if ok.count():
                if ok.count() != 1 or not ok.evaluate(
                    "el => el.tagName === 'BUTTON' && !(el.form && el.type === 'submit')", timeout=800
                ):
                    raise EditorNavigationError("无法唯一确认日期或时间选择器按钮；本章未提交。")
                if not ok.is_enabled():
                    raise EditorNavigationError(f"官网未开放 {value} 的选择器确认按钮，请检查可选时间；本章未提交。")
                self._check_control()
                ok.click(timeout=1600)
            elif panel.count() and not selected and not is_time and not field.evaluate("el => !!el.form", timeout=800):
                # A form-associated input could trigger implicit publication on Enter.
                self._check_control()
                field.press("Enter", timeout=1200)
                page.wait_for_timeout(200)
            if not self._close_picker_panels(page, scope, field, panel):
                raise EditorNavigationError("日期或时间面板填写后无法关闭；本章未提交。")
        field.blur(timeout=1500)

    @staticmethod
    def _start_receipt_observer(scope, mode):
        scope.evaluate(r"""mode => {
            window.__fpReceipt?.observer.disconnect();
            const roots = '[role=status],[role=alert],[aria-live=polite],[aria-live=assertive],.arco-message,.byte-message,.ant-message,[class*="message-success"],.arco-form-message,.arco-form-item-message,.arco-notification-content';
            const ok = mode === 'draft' ? /^(?:保存草稿成功|草稿保存成功|保存成功|已存草稿|已保存为草稿)$/ : mode === 'scheduled' ? /^(?:定时发布成功|定时发布设置成功|设置定时发布成功|预约发布成功|已成功设置定时发布)[！!。]?$/
                                            : /^(发布成功|提交成功|送审成功|已提交审核|提交审核成功|已提交[，,]预计[1-9]\d*(?:分钟|小时)内完成审核)[！!。]?$/;
            const problem = /失败|错误|不符合|不支持|不允许|不能|不可|必须|至少|请先|请选择|请设置|请重新|请检查|请修改|请填写|请稍后|请完成|超出|不足|异常|违规|风险提示|已过期|已存在|重复提交|晚于|早于|上限|限制/;
            const visible = e => e.isConnected && e.getClientRects().length > 0
                && getComputedStyle(e).visibility === "visible" && !e.closest('[aria-hidden=true],[inert],[hidden]');
            const audit = { previous: new WeakMap(), armed: false, receipt: '', issue: '', generic: '' };
            const scan = () => {
                for (const el of document.querySelectorAll(roots)) {
                    if (!visible(el)) continue;
                    const t = (el.innerText || '').replace(/\s+/g,' ').trim();
                    if (!audit.armed) { audit.previous.set(el,t); continue; }
                    if (!t || audit.previous.get(el) === t) continue;
                    const negative = el.closest('.arco-message-error,.arco-message-warning,.ant-message-error,.byte-message-error');
                    if (negative || problem.test(t)) {
                        if (mode === 'scheduled' && t.length <= 180) audit.issue ||= t;
                    } else if (ok.test(mode === 'publish_now' ? t.replace(/\s+/g, '') : t)) {
                        audit.receipt ||= t;
                    } else if (/^(发布成功|提交成功|送审成功|已提交审核|提交审核成功)[！!。]?$/.test(t)) audit.generic ||= t;
                }
            };
            scan();
            audit.observer = new MutationObserver(scan);
            audit.observer.observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true});
            audit.arm = () => { scan(); audit.armed=true; };
            window.__fpReceipt = audit;
        }""", mode)

    def _wait_scheduled_receipt(self, page, editor_scope, scopes, timeout_ms):
        deadline = time.monotonic() + timeout_ms / 1000
        generic = ""
        dialogs = None
        while time.monotonic() < deadline:
            if page.is_closed():
                break
            if self._stop_requested:
                raise SubmissionUncertainError("确认后收到停止指令，结果待核对；请勿重复提交。")
            receipt = ""
            for scope in scopes:
                try:
                    state = scope.evaluate("""() => {
                        const a = window.__fpReceipt;
                        return a && {issue:a.issue,receipt:a.receipt,generic:a.generic};
                    }""")
                except Exception:
                    continue  # Editor can navigate or close after confirmation.
                if not state:
                    continue
                if state["issue"]:
                    raise SubmissionUncertainError(f"官网提示「{state['issue']}」。尚未确认排期，请勿直接重试。")
                generic = generic or state["generic"]
                receipt = receipt or state["receipt"]
            if receipt:
                return
            dialogs = self._snapshot_publish_dialogs(page, editor_scope)
            other = [t[:60] for t, _, _ in (dialogs or []) if t and t not in self._PUBLISH_SETTINGS_TITLES]
            if other and not re.search("正在|处理中|加载中|请稍候", other[0]):
                raise SubmissionUncertainError(f"官网另弹出「{other[0]}」，未代点二次确认，请到官网核对。")
            page.wait_for_timeout(120)
        if generic:
            detail = f"官网仅提示「{generic}」，没有定时成功回执"
        elif page.is_closed():
            detail = "编辑页已关闭，未收到定时回执"
        elif any(t in self._PUBLISH_SETTINGS_TITLES for t, _, _ in (dialogs or [])):
            detail = "「发布设置」仍然打开，未收到定时回执"
        else:
            detail = "发布设置已退出或页面已跳转，未收到定时回执"
        raise SubmissionUncertainError(f"{detail}。请在章节管理核对时间，勿重复提交。")

    def _submit_and_verify(self, page, editor_scope, confirm_btn, mode, timeout_ms, *, recheck=None):
        scopes = [page] if editor_scope is None or editor_scope is page else [editor_scope, page]
        try:
            confirm_btn.click(trial=True, timeout=1800)
        except Exception as exc:
            raise EditorNavigationError("确认按钮尚不可点击；本章未提交。") from exc
        for scope in scopes:
            self._start_receipt_observer(scope, mode)
        try:
            self._check_control()
            with self._lock:
                if self._stop_requested or not self._pause_event.is_set():
                    raise TaskStoppedError("确认发布前已收到停止或暂停，未提交。")
                if recheck:
                    recheck()
                # Pin the verified element; never silently retarget a replacement button.
                button = confirm_btn.element_handle(timeout=800)
                ready = button.evaluate(r"""(el, mode) => {
                    const name = (el.getAttribute('aria-label') || el.innerText || el.value || '').trim();
                    const allowed = mode === 'draft' ? /^(存草稿|保存草稿)$/ : /^(确认发布|确定发布|确认定时发布|确定定时发布|确认|确定)$/;
                    return allowed.test(name) && el.isConnected && el.getClientRects().length > 0 &&
                        !el.closest('[disabled],[aria-disabled=true],[inert],[hidden]') &&
                        getComputedStyle(el).visibility === 'visible';
                }""", mode)
                if not ready:
                    raise EditorNavigationError("确认按钮状态已变更；本章未提交。")
                for scope in scopes:
                    scope.evaluate("() => window.__fpReceipt?.arm()")
                # One normal pointer sequence. Never attempt a second click on timeout.
                button.click(timeout=1800, no_wait_after=True)
            if mode == "scheduled":
                self.emit_log("INFO", f"已点击一次「确认发布」，等待官网定时回执（最多 {timeout_ms / 1000:g} 秒），不自动重试。")
                try:
                    return self._wait_scheduled_receipt(page, editor_scope, scopes, timeout_ms)
                except SubmissionUncertainError:
                    raise
                except Exception as exc:
                    raise SubmissionUncertainError("确认后页面变化，未核实排期，请勿直接重试。") from exc
            deadline = time.monotonic() + max(timeout_ms / 1000, 2.0)
            while time.monotonic() < deadline:
                for scope in scopes:
                    try:
                        receipt = scope.evaluate("() => window.__fpReceipt?.receipt || ''")
                        if receipt:
                            if mode == "publish_now" and ("审核" in receipt or "送审" in receipt):
                                return "in_review"
                            return "success"
                    except Exception:
                        continue
                page.wait_for_timeout(100)
            raise SubmissionUncertainError("已发出操作，但未核对到本次平台回执。请先到官网核对该章状态，不要直接重试。")
        except (EditorNavigationError, TaskStoppedError):
            raise
        except Exception as exc:
            raise SubmissionUncertainError("确认阶段未能核对结果。请先到官网核对该章状态，不要直接重试。") from exc
        finally:
            for scope in scopes:
                try:
                    scope.evaluate("() => { window.__fpReceipt?.observer.disconnect(); delete window.__fpReceipt; }")
                except Exception:
                    pass

    _PUBLISH_DIALOG_SELECTOR = "[role='dialog'], [aria-modal='true'], dialog, .arco-modal, .byte-modal, .ant-modal"
    _PUBLISH_SETTINGS_TITLES = {"发布设置", "定时发布设置"}
    _CONTENT_CHECK_TITLE = "请选择内容检测方式"

    @classmethod
    def _snapshot_publish_dialogs(cls, page, editor_scope):
        """Read visibility/title in one browser turn; never resolve a live nth() between reads."""
        from playwright.sync_api import Error as PlaywrightError

        scopes = [page] if editor_scope is None or editor_scope is page else [editor_scope, page]
        result = []
        for scope in scopes:
            try:
                dialogs = scope.locator(cls._PUBLISH_DIALOG_SELECTOR).evaluate_all(r"""(els, selector) => {
                    const marker = 'data-fp-publish-dialog';
                    const store = window.__fpPublishDialogs ??= new WeakMap();
                    const visible = el => el.isConnected && el.getClientRects().length > 0
                        && getComputedStyle(el).visibility === 'visible'
                        && !el.closest('[hidden],[aria-hidden=true],[inert],dialog:not([open])');
                    const headingSelector = 'h1,h2,h3,h4,[role=heading],.arco-modal-title,.byte-modal-title,.ant-modal-title';
                    const clean = text => (text || '').replace(/\s+/g, ' ').trim();
                    const candidates = els.filter(visible).map(el => {
                        const label = (el.getAttribute('aria-labelledby') || '').trim().split(/\s+/)
                            .map(id => el.ownerDocument.getElementById(id)?.textContent || '').join(' ');
                        const heading = [...el.querySelectorAll(headingSelector)]
                            .find(node => node.closest(selector) === el && visible(node));
                        return {el, title: clean(el.getAttribute('aria-label')) || clean(label) || clean(heading?.innerText)};
                    });
                    return candidates.filter(({el, title}) => !candidates.some(other => other.el !== el &&
                        ((!title && other.title && (el.contains(other.el) || other.el.contains(el))) ||
                         (title && title === other.title && other.el.contains(el)))))
                        .map(({el, title}) => {
                            // Bind to this element/title, not a position that could now be another dialog.
                            let binding = store.get(el);
                            if (!binding || binding.title !== title || el.getAttribute(marker) !== binding.id) {
                                const bytes = crypto.getRandomValues(new Uint8Array(16));
                                const id = [...bytes].map(b => b.toString(16).padStart(2, '0')).join('');
                                binding = {id, title};
                                store.set(el, binding);
                            }
                            // A site may clone markup; never let a copied attribute inherit an identity.
                            if (el.getAttribute(marker) !== binding.id) el.setAttribute(marker, binding.id);
                            return binding;
                        });
                }""", cls._PUBLISH_DIALOG_SELECTOR)
            except PlaywrightError as exc:
                if page.is_closed():
                    raise EditorNavigationError("编辑页面已关闭；本章未提交。") from exc
                if any(word in str(exc).lower() for word in (
                    "execution context was destroyed", "cannot find context",
                    "context is not available", "frame was detached", "frame has been detached",
                )):
                    # Restore no partial result: another scope may be showing a conflicting dialog.
                    return None
                raise EditorNavigationError("读取官网发布弹窗失败；本章未提交。") from exc

            for item in dialogs:
                dialog_id = item["id"]
                marker = f'[data-fp-publish-dialog="{dialog_id}"]'
                visible = ":visible:not(:is([hidden],[aria-hidden=true],[inert],dialog:not([open]),"                           "[hidden] *,[aria-hidden=true] *,[inert] *,dialog:not([open]) *))"
                locator = scope.locator(f":is({cls._PUBLISH_DIALOG_SELECTOR}){marker}{visible}")
                result.append((item["title"], locator, dialog_id))
        return result

    def _wait_publish_settings(self, page, editor_scope, *, el_timeout,
                               modal_timeout, check_timeout, allow_full_check, allow_typo_continue=False):
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        entered = typo_clicked = False
        inspect_entry = True
        requested = False
        titles = []
        deadline = time.monotonic() + modal_timeout / 1000
        while time.monotonic() < deadline:
            self._check_control()
            dialogs = self._snapshot_publish_dialogs(page, editor_scope)
            if dialogs is None:
                page.wait_for_timeout(150)
                continue
            titles = [title for title, _, _ in dialogs]
            if inspect_entry:
                inspect_entry = False
                if not dialogs:
                    scope = editor_scope or page
                    next_step = re.compile(r"^\s*(?:下一步|发布设置|定时发布设置)\s*$")
                    entry = scope.get_by_role("button", name=next_step).or_(scope.get_by_role("link", name=next_step))
                    try:
                        btn = _wait_visible(entry, page, el_timeout)
                        if btn is None:
                            raise RuntimeError("发布设置入口不可见")
                        self._check_control()
                        btn.click(timeout=el_timeout)
                    except TaskStoppedError:
                        raise
                    except Exception as exc:
                        raise EditorNavigationError("已进入核对过的编辑页，但没有可靠的「下一步／发布设置」入口；本章未提交。") from exc
                    entered = True
                    self.emit_log("INFO", "已点击「下一步」，等待官网提示、内容检测或发布设置…")
                    deadline = time.monotonic() + modal_timeout / 1000
                    continue

            # Wait out the gap, spinner, or overlap during transitions. Never use a
            # known-looking dialog while a second (known or unknown) one is visible.
            if len(dialogs) == 1:
                title, dialog, dialog_id = dialogs[0]
                if title in self._PUBLISH_SETTINGS_TITLES:
                    self._check_control()
                    return dialog, dialog_id
                if title == "发布提示" and entered and not requested and not typo_clicked:
                    # Only the exact pre-check spelling notice observed after our own Next.
                    # Never approve a generic submit, post-check risk notice or second prompt.
                    try:
                        button = dialog.get_by_role("button", name="提交", exact=True)
                        if button.count() != 1 or not button.is_visible():
                            page.wait_for_timeout(120)
                            continue
                        target = button.element_handle(timeout=400)
                        matches = target.evaluate(r"""(el, id) => {
                            const box = el.closest('.arco-modal.auto-editor-error-modal.publish-modal-confirm');
                            if (!box || box.getAttribute('data-fp-publish-dialog') !== id ||
                                el.tagName !== 'BUTTON' || el.disabled || (el.form && el.type === 'submit') ||
                                el.closest('[aria-disabled=true],[inert]')) return false;
                            const text = box.innerText.replace(/\s+/g, '');
                            return /^发布提示检测到你还有错别字未修改，是否确定提交[？?]取消提交$/.test(text)
                                && el.innerText.trim() === '提交';
                        }""", dialog_id)
                    except Exception:
                        page.wait_for_timeout(120)
                        continue
                    if not matches:
                        page.wait_for_timeout(120)
                        continue
                    if not allow_typo_continue:
                        raise EditorNavigationError("官网提示有错别字未修改。请先修改原稿，或勾选「错别字提示按原稿继续」；本章未提交。")
                    fresh = self._snapshot_publish_dialogs(page, editor_scope)
                    if not fresh or len(fresh) != 1 or fresh[0][2] != dialog_id:
                        page.wait_for_timeout(120)
                        continue
                    self._check_control()
                    typo_clicked = True
                    try:
                        target.click(timeout=min(1800, el_timeout))
                    except Exception as exc:
                        raise EditorNavigationError("错别字提示处理结果不明确，已停止，不重复点击。") from exc
                    self.emit_log("WARN", "官网提示有错别字，已按原稿继续，正文未改动；尚未确认发布。")
                    deadline = time.monotonic() + modal_timeout / 1000
                    continue
                if title == self._CONTENT_CHECK_TITLE and not requested:
                    if not allow_full_check:
                        raise EditorNavigationError("官网要求先选择内容检测方式。请勾选「允许全面检测」后重试；本章未提交。")
                    full = dialog.get_by_role("button", name="全面检测", exact=True)
                    if full.count() != 1 or not full.is_visible():
                        page.wait_for_timeout(150)
                        continue
                    try:
                        enabled = full.is_enabled(timeout=250)
                    except PlaywrightTimeoutError:
                        page.wait_for_timeout(150)
                        continue
                    if not enabled:
                        raise EditorNavigationError("官网的「全面检测」当前不可用，请核对检测次数；本章未提交。")
                    self._check_control()
                    # Once dispatch is attempted, never retry or switch to basic detection.
                    requested = True
                    try:
                        full.click(timeout=el_timeout)
                    except Exception as exc:
                        raise EditorNavigationError("点击「全面检测」后状态不明确，请到官网核对；本章未提交。") from exc
                    deadline = time.monotonic() + check_timeout / 1000
                    self.emit_log("INFO", "已按本次授权请求「全面检测」，等待官网返回发布设置…")
            page.wait_for_timeout(150)

        self._check_control()
        title_info = "、".join(title[:80] or "未命名弹窗" for title in titles[:5])
        detail = f"当前可见弹窗：{title_info}。" if title_info else ""
        if "发布提示" in titles:
            reason = "已处理一次错别字提示，未重复点击" if typo_clicked else "未匹配已知的错别字提示，未点击提交"
            raise EditorNavigationError(f"官网仍显示「发布提示」：{reason}。请在官网核对提示内容；本章未提交。")
        if requested:
            raise EditorNavigationError(f"已请求全面检测，等待 {check_timeout / 1000:g} 秒仍未出现唯一的发布设置。{detail}请到官网核对检测结果；本章未提交。")
        raise EditorNavigationError(f"未识别到独立的「发布设置」弹窗。{detail}本章未提交。")

    def _set_ai_declaration(self, page, modal, use_ai, timeout_ms):
        controls = modal.locator("label, input[type=radio], [role=radio]")
        snapshot = r"""(els, yes) => {
            const norm = text => (text || '').replace(/\s/g, '').replace(/[：:？?*]+$/g, '').toUpperCase();
            const question = /^(?:(?:本章|本文|本作品|当前章节)(?:创作)?(?:中)?)?(?:(?:是否|有无)(?:使用|借助|采用|利用)?(?:生成式)?AI(?:辅助)?(?:创作|写作|生成|工具|内容)?|(?:生成式)?AI(?:辅助)?(?:创作|写作|生成)?(?:声明|使用情况))$/;
            const options = yes ? /^(?:是|使用(?:了)?AI(?:辅助创作)?|有使用AI|AI辅助创作)$/ :
                /^(?:否|不使用AI(?:辅助创作)?|未使用AI(?:辅助创作)?|没有使用AI|无AI辅助|纯人工创作)$/;
            const explicit = /AI|纯人工/;
            const visible = el => !!el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
                && !el.closest('[hidden],[aria-hidden=true],[inert]');
            const related = el => (el.getAttribute('aria-labelledby') || '').split(/\s+/)
                .map(id => el.ownerDocument.getElementById(id)?.textContent || '').join(' ');
            const direct = el => [...el.childNodes].filter(n => n.nodeType === Node.TEXT_NODE)
                .map(n => n.data).join('');
            const root = els[0]?.closest('[role=dialog],[aria-modal=true],dialog,.arco-modal,.byte-modal,.ant-modal');
            if (!root) return null;
            const hits = new Map();
            for (const [index, el] of els.entries()) {
                const input = el.tagName === 'LABEL' ? el.control || el.querySelector('input[type=radio],[role=radio]') : el;
                if (!input?.matches('input[type=radio],[role=radio]') || !visible(el)) continue;
                const label = norm(el.tagName === 'LABEL' ? el.textContent :
                    el.getAttribute('aria-label') || related(el) || [...(el.labels || [])].map(l => l.textContent).join(' ') || el.textContent);
                if (!options.test(label)) continue;
                let scoped = false;
                for (let node = el.parentElement; node && node !== root; node = node.parentElement) {
                    const radios = node.querySelectorAll('input[type=radio], [role=radio]');
                    if (radios.length > 2 || new Set([...radios].map(r => r.name).filter(Boolean)).size > 1) break;
                    if ([related(node), node.getAttribute('aria-label'), direct(node),
                        ...[...node.children].filter(c => visible(c) &&
                            !c.matches('label,input,[role=radio]') && !c.querySelector('input[type=radio],[role=radio]'))
                            .map(child => child.textContent)].some(text => question.test(norm(text)))) {
                        scoped = true;
                        break;
                    }
                }
                if (!scoped && !explicit.test(label)) continue;
                const state = input.matches('input[type=radio]') ? (input.checked ? 'true' : 'false') :
                    input.getAttribute('aria-checked');
                if (!hits.has(input)) hits.set(input, {index, state});
            }
            return hits.size === 1 ? [...hits.values()][0] : null;
        }"""
        deadline = time.monotonic() + timeout_ms / 1000
        hit = None
        while time.monotonic() < deadline:
            self._check_control()
            hit = controls.evaluate_all(snapshot, use_ai)
            if hit and hit["state"] in ("false", "true"):
                break
            page.wait_for_timeout(120)
        if not hit or hit["state"] not in ("false", "true"):
            raise EditorNavigationError("未能唯一识别发布设置里的 AI 声明及其状态，请核对官网弹窗和作品的 AI 使用设置；本章未提交。")
        if hit["state"] == "false":
            self._check_control()
            try:
                controls.nth(hit["index"]).click(timeout=timeout_ms)
            except Exception as exc:
                raise EditorNavigationError("AI 声明选项不可操作；本章未提交。") from exc
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            self._check_control()
            hit = controls.evaluate_all(snapshot, use_ai)
            if hit and hit["state"] == "true":
                return
            page.wait_for_timeout(120)
        raise EditorNavigationError("AI 声明选择后未能回读确认；本章未提交。")

    def _complete_publish_modal(
        self,
        page: Any,
        book: Dict[str, Any],
        chapter: Dict[str, Any],
        mode: str,
        dry_run: bool,
        teaser_keywords: str,
        selectors: Dict[str, Any],
        editor_scope: Any = None,
        verify_text=None,
        *,
        allow_full_check: bool = False,
        allow_typo_continue: bool = False,
    ) -> str:
        """在编辑器页面点击「下一步」并完成「发布设置」弹窗（供新章发布与草稿箱定时发布共用）。"""
        timeouts = selectors.get("timeouts_ms", {})
        el_timeout = int(timeouts.get("element_wait", 10000))
        modal_timeout = int(timeouts.get("modal_wait", 8000))
        after_submit_ms = int(timeouts.get("after_submit_wait", 3000))

        modal_cfg = selectors.get("publish_modal", {})
        ch_num_str = str(chapter.get("chapter_num", ""))

        modal_loc, modal_id = self._wait_publish_settings(
            page, editor_scope, el_timeout=el_timeout, modal_timeout=modal_timeout,
            check_timeout=int(timeouts.get("content_check_wait", 45000)), allow_full_check=allow_full_check,
            allow_typo_continue=allow_typo_continue,
        )

        use_ai = bool(book.get("use_ai", False))
        self._set_ai_declaration(page, modal_loc, use_ai, modal_timeout)
        self.emit_log("INFO", f"已核对「是否使用 AI」：{'是' if use_ai else '否'}")

        sched_switch, _ = self._find_first_visible(
            page, modal_cfg.get("scheduled_switch", []), timeout_ms=modal_timeout, root=modal_loc
        )

        if mode == "publish_now":
            self._set_switch_state(sched_switch, desired_on=False)
            self.emit_log("INFO", "已确认关闭「定时发布」开关（立即发布模式）。")
        elif mode == "scheduled":
            self._set_switch_state(sched_switch, desired_on=True)
            page.wait_for_timeout(500)
            pub_date = chapter.get("publish_date", "")
            pub_time = chapter.get("publish_time", "")
            if not pub_date or not pub_time:
                raise ValueError(f"第 {ch_num_str} 章缺少排期日期或时间，请先生成排期预览表。")

            date_input, _ = self._find_first_visible(
                page, ["input[type=date]"] + modal_cfg.get("schedule_date_input", []), timeout_ms=modal_timeout, root=modal_loc
            )
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", pub_time):
                raise EditorNavigationError("排期时间应为 24 小时制 HH:MM；本章未提交。")
            # A modal may live in the parent document while the editor is framed.
            picker_root = date_input.locator("xpath=ancestor::html")
            try:
                if datetime.strptime(pub_date, "%Y-%m-%d").strftime("%Y-%m-%d") != pub_date:
                    raise ValueError
            except ValueError as exc:
                raise EditorNavigationError("排期日期无效，应为 YYYY-MM-DD；本章未提交。") from exc
            after_submit_ms = int(timeouts.get("scheduled_receipt_wait", 15000))

            def check_dialog():
                live = self._snapshot_publish_dialogs(page, editor_scope)
                if not live or len(live) != 1 or live[0][2] != modal_id:
                    raise EditorNavigationError("发布设置已变化，停止选择排期；本章未提交。")
                if self._switch_state(sched_switch) is not True:
                    raise EditorNavigationError("定时开关已关闭或状态不明；本章未提交。")

            def read_date():
                actual = date_input.input_value(timeout=1000).strip().replace("/", "-")
                reason = date_input.evaluate("""el => {
                    if (el.validity.rangeUnderflow) return '最早可选日期 ' + el.min;
                    if (el.validity.rangeOverflow) return '最晚可选日期 ' + el.max;
                    if (el.validity.stepMismatch) return '日期不符合官网可选间隔';
                    return '';
                }""", timeout=900)
                if reason:
                    raise EditorNavigationError(f"目标日期 {pub_date}，{reason}；本章未提交。")
                return actual

            def verify_schedule(*, allow_reset=False):
                check_dialog()
                actual_date = read_date()
                actual_time = time_input.input_value(timeout=1000).strip()
                if actual_date != pub_date:
                    if allow_reset:
                        return "日期", actual_date
                    raise EditorNavigationError(
                        f"定时日期已变化（目标 {pub_date}，回读 {actual_date or '空'}）；本章未提交。")
                problem = self._schedule_restriction(modal_loc, time_input)
                if problem:
                    raise EditorNavigationError(f"官网排期提示：{problem}（目标 {pub_date} {pub_time}）；本章未提交。")
                if actual_time not in (pub_time, pub_time + ":00"):
                    if allow_reset:
                        return "时间", actual_time
                    raise EditorNavigationError(
                        f"定时时间未保持（目标 {pub_date} {pub_time}，回读 {actual_date} {actual_time or '空'}），"
                        "请核对官网可选时间；本章未提交。")
                return None

            # The two controlled inputs can reset each other. Repair only the
            # drifting field in this dialog; never restart Next or submission.
            remaining = {"日期": 3, "时间": 2}
            part = "日期"
            time_input = None
            try:
                while True:
                    self._check_control()
                    check_dialog()
                    remaining[part] -= 1
                    if part == "日期":
                        self._fill_schedule_field(page, picker_root, date_input, pub_date)
                        page.wait_for_timeout(350)
                        check_dialog()
                        day = read_date()
                        if day != pub_date:
                            reset = ("日期", day)
                        elif time_input is None:
                            time_input, _ = self._find_first_visible(
                                page, ["input[type=time]"] + modal_cfg.get("schedule_time_input", []),
                                timeout_ms=modal_timeout, root=modal_loc)
                            part = "时间"
                            continue
                        else:
                            reset = verify_schedule(allow_reset=True)
                    else:
                        day = read_date()
                        if day != pub_date:
                            remaining[part] += 1  # No time selection was attempted.
                            reset = ("日期", day)
                        else:
                            self._fill_schedule_field(page, picker_root, time_input, pub_time)
                            page.wait_for_timeout(350)
                            reset = verify_schedule(allow_reset=True)
                    if reset is None:
                        page.wait_for_timeout(350)
                        reset = verify_schedule(allow_reset=True)
                    if reset is None:
                        break
                    part, actual = reset
                    expected = pub_date if part == "日期" else pub_time
                    if not remaining[part]:
                        raise EditorNavigationError(
                            f"多次重选后定时{part}仍不一致（目标 {expected}，回读 {actual or '空'}）；本章未提交。")
                    self.emit_log("WARN", f"目标{part} {expected}，官网回读 {actual or '空'}，"
                                          f"自动重选{part}，不重复检测或发布。")
                    page.wait_for_timeout(250)
            except (EditorNavigationError, TaskStoppedError):
                raise
            except Exception as exc:
                raise EditorNavigationError("官网排期面板未能稳定选取或回读；本章未提交。") from exc
            self.emit_log("INFO", f"已回读定时开关、日期和时间：{pub_date} {pub_time}")

            if teaser_keywords.strip():
                try:
                    kw_input, _ = self._find_first_visible(
                        page,
                        modal_cfg.get("teaser_keywords_input", []),
                        timeout_ms=2000,
                        root=modal_loc,
                    )
                    self._fill_input_clean(kw_input, teaser_keywords.strip())
                    self.emit_log("INFO", f"已填入预告关键词：{teaser_keywords.strip()}")
                except TimeoutError:
                    self.emit_log("WARN", "未定位到预告关键词输入框，已跳过。")
        else:
            raise ValueError(f"不支持的操作模式：{mode}")

        confirm_btn = modal_loc.get_by_role("button", name=re.compile(
            r"^\s*(确认发布|确定发布|确认定时发布|确定定时发布|确认|确定)\s*$"))
        if (_wait_visible(confirm_btn, page, modal_timeout) is None or confirm_btn.count() != 1
                or confirm_btn.evaluate("el => !!el.closest('.arco-timepicker-container,.arco-picker-container')", timeout=800)):
            raise EditorNavigationError("未找到唯一的确认发布按钮；本章未提交。")
        self._check_control()
        if verify_text is not None:
            verify_text()

        live_dialogs = self._snapshot_publish_dialogs(page, editor_scope)
        if (not live_dialogs or len(live_dialogs) != 1 or live_dialogs[0][2] != modal_id
                or live_dialogs[0][0] not in self._PUBLISH_SETTINGS_TITLES):
            raise EditorNavigationError("发布设置在核对后发生变化；本章未提交。")

        if dry_run:
            try:
                confirm_btn.click(trial=True, timeout=min(modal_timeout, 1800))
            except Exception as exc:
                raise EditorNavigationError("确认发布按钮不可点击，试跑未通过；本章未提交。") from exc
            if mode == "scheduled":
                verify_schedule()
            self.emit_log(
                "SUCCESS",
                f"【试跑模式】《{chapter.get('title', '')}》已核对发布设置，未点击确认发布。",
            )
            return "dry_run"

        started = _china_now()
        try:
            result = self._submit_and_verify(
                page, editor_scope, confirm_btn, mode, after_submit_ms,
                recheck=verify_schedule if mode == "scheduled" else None,
            )
        except SubmissionUncertainError as exc:
            if mode != "publish_now" or self._stop_requested:
                raise
            self.emit_log("INFO", "未取得立即发布回执，正在只读刷新章节管理，不重复提交。")
            match = self._read_published_chapter(page.context, book, chapter, since=started)
            if not match:
                raise _AwaitingChapterList(started) from exc
            return self._confirm_list_result(chapter, match)
        if result == "in_review":
            self.emit_log("SUCCESS", f"第 {ch_num_str} 章《{chapter['title']}》提交成功，官网正在审核。")
            return result
        self.emit_log("SUCCESS", f"《{chapter.get('title', '')}》收到本次平台提交回执。")
        return "success"

    @staticmethod
    def _editor_form_scope(page: Any, editor_cfg: Dict[str, Any], book_id: str,
                           draft_id: str = "", *, require_number: bool = False) -> Any:
        def verify_route(scope):
            actual_book, actual_chapter = _editor_route(scope.url)
            if actual_book and actual_book != book_id:
                raise AntiMixupError("编辑器地址中的作品编号与所选作品不一致，已停止。")
            if draft_id.isdigit() and actual_chapter and actual_chapter != draft_id:
                raise AntiMixupError("编辑器地址中的草稿编号与所选草稿不一致，已停止。")

        if not _editor_site_scope(page, page):
            return None
        verify_route(page)
        for scope in [page] + [frame for frame in page.frames if frame != page.main_frame]:
            if not _editor_site_scope(page, scope):
                continue
            try:
                fields = _editor_fields(scope, editor_cfg)
            except Exception:
                continue
            if fields is not None and (not require_number or fields[0] is not None):
                verify_route(scope)
                return scope, fields
        return None

    def _open_editor_page(self, page: Any, book: Dict[str, Any], selectors: Dict[str, Any]) -> Tuple[Any, Any]:
        timeouts = selectors.get("timeouts_ms", {})
        page_timeout = int(timeouts.get("page_load", 30000))
        el_timeout = int(timeouts.get("element_wait", 10000))

        login_keywords = selectors.get("urls", {}).get("login_check_keywords", ["login", "passport"])
        editor_cfg = selectors.get("editor", {})
        nav_cfg = selectors.get("navigation", {})
        book_id = str(book.get("fanqie_book_id") or "")

        def ensure_login(candidate):
            if any(kw in candidate.url.lower() for kw in login_keywords):
                storage.save_session_state(False, "")
                raise EditorNavigationError("登录状态已失效，请先点「打开浏览器登录」重新登录。")

        try:
            page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=page_timeout)
            page.wait_for_timeout(600)
            ensure_login(page)
            if not _same_book_manage(page, book_id, book["book_name"]):
                raise AntiMixupError("章节管理页地址中的作品编号与所选作品不一致，已停止。")
            existing_pages = set(page.context.pages)
            self.emit_log("INFO", "正在后台打开新章节编辑器…")
            btn, _ = self._find_first_visible(
                page, nav_cfg.get("new_chapter_button", []), timeout_ms=el_timeout
            )
            btn.click(timeout=el_timeout)
            deadline = time.monotonic() + max(el_timeout / 1000, 12)
            while time.monotonic() < deadline:
                self._check_control()
                for candidate in [p for p in page.context.pages if p not in existing_pages] + [page]:
                    if candidate.is_closed():
                        continue
                    ensure_login(candidate)
                    form = self._editor_form_scope(candidate, editor_cfg, book_id, require_number=True)
                    if form is not None:
                        return candidate, form[0]
                page.wait_for_timeout(200)
        except (TaskStoppedError, EditorNavigationError, AntiMixupError):
            raise
        except Exception as exc:
            raise EditorNavigationError("打开章节编辑器失败，已停止批次；请确认该书仍可新建章节。") from exc
        raise EditorNavigationError("新建章节后未能区分章号、标题和正文三栏，已停止批次；未填写或提交该章。")

    def _process_single_chapter(
        self,
        page: Any,
        book: Dict[str, Any],
        chapter: Dict[str, Any],
        mode: str,
        dry_run: bool,
        teaser_keywords: str,
        selectors: Dict[str, Any],
        *,
        allow_full_check: bool = False,
        allow_typo_continue: bool = False,
    ) -> str:
        timeouts = selectors.get("timeouts_ms", {})
        el_timeout = int(timeouts.get("element_wait", 10000))
        after_submit_ms = int(timeouts.get("after_submit_wait", 3000))

        editor_cfg = selectors.get("editor", {})
        nav_cfg = selectors.get("navigation", {})

        page, editor_scope = self._open_editor_page(page, book, selectors)
        self._verify_anti_mixup(page, book, selectors, stage_label="填写前", editor_scope=editor_scope, new_chapter=True)

        default_volume = (book.get("default_volume") or "").strip()
        if default_volume:
            try:
                vol_drop, _ = self._find_first_visible(
                    page, nav_cfg.get("volume_dropdown", []), timeout_ms=2500, root=editor_scope
                )
                vol_drop.click()
                opt_tpl = nav_cfg.get("volume_option_template", "li:has-text('{volume}')")
                opt_sel = opt_tpl.replace("{volume}", default_volume)
                opt_loc, _ = self._find_first_visible(page, [opt_sel], timeout_ms=3000, root=editor_scope)
                opt_loc.click()
                self.emit_log("INFO", f"已选择默认分卷：{default_volume}")
            except Exception:
                self.emit_log("WARN", f"未检测到分卷下拉框或未能匹配分卷「{default_volume}」，将沿用页面默认分卷。")

        def current_fields():
            form = self._editor_form_scope(page, editor_cfg, str(book.get("fanqie_book_id") or ""), require_number=True)
            if form is None or form[0] is not editor_scope:
                raise EditorNavigationError("编辑器三栏发生变化，已停止；本章未提交。")
            return form[1]

        def normalize_lines(value):
            return value.replace("\r\n", "\n").replace("\r", "\n")

        ch_num_str = str(chapter["chapter_num"])
        title = str(chapter["title"])
        body = normalize_lines(str(chapter["content"]))
        self._check_control()
        self._fill_input_clean(current_fields()[0], ch_num_str)
        self._check_control()
        self._fill_input_clean(current_fields()[1], title)
        self._check_control()
        self._fill_content_editor(page, current_fields()[2], body)
        _, _, content_editor = current_fields()
        content_editor.evaluate("el => el.blur()")
        self._verify_written_chapter(page, current_fields, ch_num_str, title, body, settle=True)
        self.emit_log("INFO", f"已分别填写并核对：第 {ch_num_str} 章《{title}》，正文 {len(body)} 字符。")

        self._check_control()
        self._verify_anti_mixup(page, book, selectors, stage_label="提交前", editor_scope=editor_scope, new_chapter=True)

        if mode == "draft":
            draft_btn, _ = self._find_first_visible(
                page, editor_cfg.get("save_draft_button", []), timeout_ms=el_timeout, root=editor_scope
            )
            self._verify_written_chapter(page, current_fields, ch_num_str, title, body)
            if dry_run:
                draft_btn.scroll_into_view_if_needed()
                self.emit_log(
                    "SUCCESS",
                    f"【试跑模式】第 {ch_num_str} 章三栏已回读核对，未点击「存草稿」。网站自身可能自动保存。",
                )
                return "dry_run"

            self._submit_and_verify(page, editor_scope, draft_btn, "draft", after_submit_ms)
            self.emit_log("SUCCESS", f"第 {ch_num_str} 章《{chapter['title']}》收到本次草稿保存回执。")
            return "success"

        return self._complete_publish_modal(
            page=page,
            book=book,
            chapter=chapter,
            mode=mode,
            dry_run=dry_run,
            teaser_keywords=teaser_keywords,
            selectors=selectors,
            editor_scope=editor_scope,
            verify_text=lambda: self._verify_written_chapter(page, current_fields, ch_num_str, title, body),
            allow_full_check=allow_full_check,
            allow_typo_continue=allow_typo_continue,
        )

    @staticmethod
    def _list_outcome(chapter, match):
        state, stamp = match
        status = "in_review" if state == "审核中" else "success"
        label = "已提交，审核中" if status == "in_review" else "已发布"
        return status, f"章节管理已核对：第 {chapter['chapter_num']} 章《{chapter['title']}》{label}，时间 {stamp}。"

    def _confirm_list_result(self, chapter, match):
        status, message = self._list_outcome(chapter, match)
        self.emit_log("SUCCESS", message)
        return status

    def _read_published_chapter(self, context, book, chapter, *, since=None, attempts=3):
        """Read only the matching book. Return (platform state, time), never click a form."""
        probe = None
        bid, name = str(book.get("fanqie_book_id") or ""), book["book_name"]

        def check_page():
            self._check_control()
            if not _same_book_manage(probe, bid, name):
                raise SubmissionUncertainError("章节管理地址与作品不符，已停止核对，请勿重发。")

        try:
            if not re.fullmatch("[0-9]+", bid) or not name:
                raise SubmissionUncertainError("作品信息不完整，未核实提交，请勿重发。")
            url = f"https://fanqienovel.com/main/writer/chapter-manage/{bid}"
            self._check_control()
            probe = context.new_page()
            for attempt in range(attempts):
                if attempt:
                    check_page()
                    self.emit_log("INFO", f"章节管理尚未确认，正在刷新（{attempt}/{attempts-1}）…")
                    probe.reload(wait_until="domcontentloaded", timeout=8000)
                else:
                    probe.goto(url, wait_until="domcontentloaded", timeout=8000)
                end = time.monotonic() + 2.5
                while time.monotonic() < end:
                    check_page()
                    rows = probe.evaluate(r"""() => {
                        const visible = el => el.getClientRects().length && getComputedStyle(el).visibility === "visible"
                            && !el.closest('[hidden],[aria-hidden=true],[inert]');
                        return [...document.querySelectorAll('tr,[role=row]')].filter(visible)
                          .map(row => [...row.querySelectorAll('td,[role=cell],[role=gridcell]')]
                            .filter(c => c.closest('tr,[role=row]') === row && visible(c))
                            .map(c => c.innerText || "")).filter(c => c.length >= 3);
                    }""")
                    match = _published_row(rows, chapter["chapter_num"], chapter["title"], since, _china_now())
                    if match:
                        names, _ = self._read_book_headings([probe], (), name)
                        check_page()
                        if any(not check_book_name_match(name, n) for n in names):
                            raise SubmissionUncertainError("章节管理书名不一致，已停止核对，请勿重发。")
                        return match
                    probe.wait_for_timeout(250)
            return None
        except SubmissionUncertainError:
            raise
        except TaskStoppedError as exc:
            raise SubmissionUncertainError("确认后已停止核对，提交结果待核对，请勿重发。") from exc
        except Exception as exc:
            self.emit_log("WARN", f"章节管理读取未完成（{type(exc).__name__}），未重发。")
            return None
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass

    _RECHECK_OFFSETS = (15, 30, 60, 90)

    def _recheck_submission(self, playwright, book_id, book, chapter, started):
        """Repeat only the read in a separate background browser owned by this worker."""
        ctx = None
        try:
            # Keep this chapter out of retries if the app exits while waiting.
            storage.record_chapter_result(book_id, chapter["chapter_num"], chapter["title"],
                                          "publish_now", "uncertain", message="等待官网同步", advance_last=False)
            for index, offset in enumerate(self._RECHECK_OFFSETS, 1):
                self._check_control()
                delay = min(offset, max(0, offset - (_china_now() - started).total_seconds()))
                self.emit_log("INFO", f"第 {chapter['chapter_num']} 章等待官网同步，{delay:.0f} 秒后自动核对"
                                      f"（{index}/{len(self._RECHECK_OFFSETS)}），不会再次提交。")
                self._sleep_with_control(delay)
                self._check_control()
                if storage.get_book(book_id) != book:
                    raise SubmissionUncertainError("作品信息已变更，已停止自动核对，请勿重发。")
                if ctx is None:
                    ctx = self._launch_persistent_context(playwright, headless=True)
                match = self._read_published_chapter(ctx, book, chapter, since=started, attempts=1)
                if match:
                    return self._confirm_list_result(chapter, match)
            raise SubmissionUncertainError("多次只读核对仍未确认本次提交，请点「核对」，不要重发。")
        except SubmissionUncertainError:
            raise
        except TaskStoppedError as exc:
            raise SubmissionUncertainError("已停止自动核对，提交结果待核对，请勿重发。") from exc
        except Exception as exc:
            raise SubmissionUncertainError("自动核对中断，提交结果待核对，请勿重发。") from exc
        finally:
            if ctx is not None:
                try:
                    browser = ctx.browser
                    ctx.close()
                    if browser is not None:
                        browser.close()
                except Exception:
                    pass

    @_serialized_start
    def reconcile_published(self, book_id, fanqie_book_id, book_name, chapter_num, title):
        """Manual reconciliation also works for chapters sent by older versions."""
        if self.update_busy():
            raise RuntimeError("后台任务进行中，请在结束后核对。")
        book = storage.get_book(book_id)
        if not book or (str(book.get("fanqie_book_id")), book.get("book_name")) != (fanqie_book_id, book_name):
            raise ValueError("作品信息已变更，请重新选择。")
        from playwright.sync_api import sync_playwright
        self._stop_requested = False
        self._pause_event.set()
        self.emit_log("INFO", f"正在刷新《{book_name}》章节管理，只核对第 {chapter_num} 章，不发布。")
        with sync_playwright() as p:
            ctx = self._launch_persistent_context(p, headless=True)
            try:
                chapter = dict(chapter_num=chapter_num, title=title)
                match = self._read_published_chapter(ctx, book, chapter)
            except SubmissionUncertainError as exc:
                self.emit_log("WARN", str(exc))
                return {"verified": False, "message": str(exc)}
            finally:
                ctx.close()
        if not match:
            message = "当前章节列表未唯一确认「已发布」或「审核中」，未更改进度。请到官网确认，不要直接重发。"
            self.emit_log("WARN", message)
            return {"verified": False, "message": message}
        if storage.get_book(book_id) != book:
            raise ValueError("核对时作品信息已变化，未改写进度。")
        status, message = self._list_outcome(chapter, match)
        storage.record_chapter_result(book_id, chapter_num, title, "publish_now", status, message=message)
        with self._lock:
            st = self._status
            if (st.state == "uncertain" and st.mode == "publish_now" and st.book_id == book_id
                    and st.current_chapter == chapter_num and st.current_title == title):
                st.state, st.alarm_message = "stopped", ""
                st.completed += 1
                st.succeeded += 1
        self.emit_log("SUCCESS", message)
        return {"verified": True, "message": message}

    _STILL_IN_DRAFTS = "刷新后该章仍在草稿箱，未确认定时成功。"

    def _verify_scheduled_in_chapter_list(self, context, book, draft) -> tuple[str, str] | None:
        """Read-only: find exactly one chapter-manage row with this title, 「待发布」 or 「审核中」 and the planned time."""
        when = (draft.get("scheduled_at") or
                f"{draft.get('publish_date', '')} {draft.get('publish_time', '')}").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", when):
            return None
        title = re.sub(r"\s+", " ", str(draft.get("title", ""))).strip()
        if not title or self._stop_requested or not self._pause_event.is_set():
            return None
        if when != f"{draft.get('publish_date', '')} {draft.get('publish_time', '')}":
            return None
        probe = None
        try:
            probe = context.new_page()
            probe.set_default_timeout(4000)
            book_id = str(book["fanqie_book_id"])
            probe.goto(f"https://fanqienovel.com/main/writer/chapter-manage/{book_id}",
                       wait_until="domcontentloaded", timeout=15000)
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if self._stop_requested or not self._pause_event.is_set():
                    return None
                if not _same_book_manage(probe, book_id, book["book_name"]):
                    return None
                rows = probe.evaluate(r"""() => [...document.querySelectorAll('tr')]
                    .filter(tr => tr.getClientRects().length)
                    .map(tr => [...tr.querySelectorAll('td')].map(td => (td.innerText || '').replace(/\s+/g, ' ').trim()))
                    .filter(cells => cells.length >= 3)""")
                if rows:
                    names, _ = self._read_book_headings([probe], (), book["book_name"])
                    if not names:
                        names = probe.inner_text("body", timeout=2000).splitlines()
                    if not any(check_book_name_match(book["book_name"], n) for n in names):
                        return None
                    if not _same_book_manage(probe, book_id, book["book_name"]):
                        return None
                    same_title = [c for c in rows if title in c]
                    if len(same_title) != 1:
                        return None
                    row = same_title[0]
                    states = [v for v in row if v in ("待发布", "审核中")]
                    times = [v for v in row if re.match(r"^\d{4}-\d{2}-\d{2} ", v)]
                    if len(states) != 1 or times not in ([when], [when + ":00"]):
                        return None
                    return states[0], when
                probe.wait_for_timeout(300)
            return None
        except Exception:
            return None
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass

    def _read_back_draft(self, context, book, draft, draft_cfg):
        """One fresh list view only. Missing rows never establish success."""
        probe = None
        try:
            if self._stop_requested or not self._pause_event.is_set():
                return "已停止，未执行列表复核。"
            probe = context.new_page()
            probe.set_default_timeout(2200)
            book_id, name = str(book["fanqie_book_id"]), book["book_name"]
            probe.goto(book["writer_url"], wait_until="domcontentloaded", timeout=8000)
            panel, require_evidence = _open_verified_drafts(probe, book_id, draft_cfg, book_name=name)
            rows = _wait_draft_rows(probe, panel, draft_cfg, require_evidence, book_id=book_id, book_name=name)
            matches = [r for r, _ in rows if r["draft_id"] == draft["draft_id"]
                       and catalog.draft_title_parts(r["title"]) == catalog.draft_title_parts(draft["title"])]
            if matches:
                return self._STILL_IN_DRAFTS
            return "草稿箱首屏未唯一匹配原稿；不据此判断发布成功。"
        except Exception:
            return "草稿列表复核未完成，需到官网查看章节管理。"
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass

    def _process_existing_draft(
        self,
        page: Any,
        book: Dict[str, Any],
        draft: Dict[str, Any],
        dry_run: bool,
        teaser_keywords: str,
        selectors: Dict[str, Any],
        *,
        allow_full_check: bool = False,
        allow_typo_continue: bool = False,
    ) -> str:
        """打开草稿箱中已有的文章，不改正文，防发串核对后直接进入定时发布弹窗。"""
        draft_cfg = selectors.get("draft_box", {})
        editor_cfg = selectors.get("editor", {})
        book_id = str(book.get("fanqie_book_id") or "")
        page_timeout = int(selectors.get("timeouts_ms", {}).get("page_load", 30000))
        expected = catalog.draft_title_parts(draft["title"])
        page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=page_timeout)
        scope, require_evidence = _open_verified_drafts(page, book_id, draft_cfg, book_name=book["book_name"])
        match = None
        draft_id = str(draft["draft_id"])
        expected_num = expected[0] if expected[0] is not None else catalog.nonnegative_int(draft.get("chapter_num"))
        for rows in _draft_pages(page, scope, draft_cfg, require_evidence, book_id=book_id, book_name=book["book_name"]):
            matches = [(row, edit) for row, edit in rows if row["draft_id"] == draft["draft_id"]
                       and catalog.draft_title_parts(row["title"]) == expected
                       and (expected_num is None or row["chapter_num"] == expected_num)]
            if len(matches) > 1:
                raise EditorNavigationError("有多篇草稿匹配同一标题，已停止，未提交。")
            if matches:
                match = matches[0]
                break
        if match is None:
            raise EditorNavigationError("当前草稿箱未能核对到该草稿；请重新拉取。本章未提交。")
        edit = match[1]
        href = edit.get_attribute("href", timeout=1000) or ""
        linked_book, linked_draft = _editor_route(href)
        if linked_book and linked_book != book_id:
            raise AntiMixupError("编辑链接中的作品编号与所选作品不一致，已停止。")
        query = parse_qs(urlsplit(href).query)
        linked_ids = [linked_draft] if linked_draft else []
        linked_ids.extend(value for key in ("draft_id", "chapter_id", "item_id") for value in query.get(key, []))
        if draft_id.isdigit() and any(value != draft_id for value in linked_ids):
            raise AntiMixupError("编辑链接中的草稿编号与所选草稿不一致，已停止。")
        self._verify_anti_mixup(page, book, selectors, stage_label="打开草稿前", verified_list_draft_id=draft_id)
        self._check_control()
        _require_book_manage(page, book_id, book["book_name"])
        existing_pages = set(page.context.pages)
        edit.click(timeout=4000)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            self._check_control()
            for candidate in [p for p in page.context.pages if p not in existing_pages] + [page]:
                if candidate.is_closed():
                    continue
                form = self._editor_form_scope(candidate, editor_cfg, book_id, draft_id)
                if form is None:
                    continue
                editor, (number, field, _) = form
                actual = _read_editor_value(field).strip()
                actual_parts = catalog.draft_title_parts(actual)
                if number is not None:
                    actual_num = catalog.nonnegative_int(_read_editor_value(number))
                    # An independent title may itself start with “第…章”.
                    if catalog.draft_title_parts("第1章 " + actual)[1] != expected[1]:
                        continue
                else:
                    actual_num = actual_parts[0]
                    if actual_parts[1] != expected[1]:
                        continue
                if expected_num is not None and actual_num != expected_num:
                    continue
                self._verify_anti_mixup(candidate, book, selectors, stage_label="草稿定时发布前", editor_scope=editor)
                replacement = draft.get("rename_to")
                if replacement and dry_run:
                    self.emit_log("INFO", f"试跑保留官网草稿原题，正式排期将改为《{replacement}》。")
                elif replacement:
                    if number is None or not expected_num or replacement != str(expected_num):
                        raise EditorNavigationError("未确认独立章号及标题栏，未修改草稿。")
                    def fields():
                        form = self._editor_form_scope(candidate, editor_cfg, book_id, draft_id)
                        if not form or form[0] is not editor:
                            raise EditorNavigationError("草稿编辑器变化，未提交。")
                        return form[1]
                    body = _read_editor_value(form[1][2])
                    self._verify_written_chapter(candidate, fields, replacement, actual, body)
                    self._check_control()
                    field.fill(replacement, timeout=3000)
                    field.blur(timeout=2000)
                    self._verify_written_chapter(candidate, fields, replacement, replacement, body, settle=True)
                    self._verify_anti_mixup(candidate, book, selectors, stage_label="草稿标题修改后", editor_scope=editor)
                    draft["title"] = f"第{expected_num}章 {replacement}"
                    self.emit_log("INFO", f"已核对重名草稿新标题《{replacement}》，章号及正文未变。")
                try:
                    return self._complete_publish_modal(
                        page=candidate, book=book, chapter=draft, mode="scheduled",
                        dry_run=dry_run, teaser_keywords=teaser_keywords, selectors=selectors, editor_scope=editor,
                        allow_full_check=allow_full_check,
                        allow_typo_continue=allow_typo_continue,
                    )
                except SubmissionUncertainError as exc:
                    if dry_run or self._stop_requested:
                        raise
                    self.emit_log("INFO", "未取得明确回执，只读复核草稿箱，不重新打开编辑器或提交。")
                    detail = self._read_back_draft(page.context, book, draft, draft_cfg)
                    if detail != self._STILL_IN_DRAFTS:
                        verified = self._verify_scheduled_in_chapter_list(page.context, book, draft)
                        if verified:
                            state, when = verified
                            self.emit_log("SUCCESS", f"《{draft.get('title', '')}》官网显示「{state} {when}」，已提交排期，尚未正式发布。")
                            return "in_review" if state == "审核中" else "success"
                    raise SubmissionUncertainError(f"{exc} {detail}") from exc
            page.wait_for_timeout(180)
        raise EditorNavigationError("点击「编辑」后未核对到对应草稿的章号、标题或正文区；本章未提交。")

    def _delete_snapshot(self, page, book, cfg, target=None):
        """Scan unmerged rows; never accept a duplicate ID or a guessed chapter match."""
        bid, name = str(book["fanqie_book_id"]), book["book_name"]
        self._check_control()
        page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=20000)
        scope, evidence = _open_verified_drafts(page, bid, cfg, book_name=name)
        found = {}
        for rows in _draft_pages(page, scope, cfg, evidence, book_id=bid, book_name=name):
            self._check_control()
            for row, edit in rows:
                key = row["draft_id"]
                if key in found:
                    raise EditorNavigationError("草稿编号不唯一，已停止删除。")
                found[key] = row
            if target and target["draft_id"] in found:
                if found[target["draft_id"]] != target:
                    raise EditorNavigationError("草稿内容标识已变化，未删除。")
                return next(edit for row, edit in rows if row == target)
        if target:
            raise EditorNavigationError("未找到原草稿，已停止删除。")
        total = _draft_total(page)
        if total is not None and total != len(found):
            raise EditorNavigationError("官网草稿总数和完整分页不一致，已停止删除。")
        return found

    def _delete_one(self, page, book, cfg, target):
        bid, name = str(book["fanqie_book_id"]), book["book_name"]
        edit = self._delete_snapshot(page, book, cfg, target)
        href = edit.get_attribute("href", timeout=1500) or ""
        linked_book, linked_id = _editor_route(href)
        did = target["draft_id"]
        query = parse_qs(urlsplit(href).query)
        ids = [v for k in ("draft_id","chapter_id","item_id") for v in query.get(k, [])]
        if (linked_book and linked_book != bid) or (linked_id and linked_id != did) or any(v != did for v in ids):
            raise AntiMixupError("草稿链接与所选作品或草稿不一致，停止删除。")
        row = edit.locator("xpath=ancestor::*[self::tr or @role='row' or contains(@class,'draft-item')][1]")
        action = row.locator("button,a,[role=button],span").filter(
            has_text=re.compile(r"^\s*(删除|删除草稿|删除章节)\s*$")).or_(
            row.locator('[title="删除"],[aria-label="删除"],[title="删除草稿"],[aria-label="删除草稿"]'))
        # The writer's UI uses a font icon with no text or accessible name.
        icon = row.locator("a[href*='enter_from=modifydraft'] + span.icon-delete.tomato-delete")
        action = action.or_(icon)
        # Pin the clicked node, not its row position (React can sort rows between reads).
        buttons = [b for b in action.element_handles() if b.is_visible() and b.is_enabled()]
        buttons = [b for b in buttons if not any(
            b.evaluate("(b,c)=>b.contains(c)", c) for c in buttons if c is not b)]
        if len(buttons) != 1:
            raise EditorNavigationError("所选行没有唯一的「删除」按钮，未操作。")
        btn = buttons[0]
        def check_target():
            self._check_control()
            _require_book_manage(page, bid, name)
            headings, _ = self._read_book_headings([page], (), name)
            if any(not check_book_name_match(name, title) for title in headings):
                raise AntiMixupError("草稿箱书名与所选作品不一致，停止删除。")
            if not btn.evaluate(r"""(b, args) => {
                const row=b.closest('tr,[role=row],[class*="draft-item"]');
                if (!row || !row.isConnected || !row.getClientRects().length) return false;
                const id=row.dataset.draftId || row.dataset.itemId;
                if (id && id!==args.draft_id) return false;
                if (row.dataset.status && !['draft','drafted'].includes(row.dataset.status)) return false;
                if (b.matches('.icon-delete.tomato-delete')) {
                    const preview=row.querySelector('.table-title a[href*="/main/writer/preview/"]');
                    const edit=b.previousElementSibling;
                    if (!preview || !edit || row.querySelectorAll('.icon-delete.tomato-delete').length!==1 ||
                        preview.origin!==location.origin || edit.origin!==location.origin ||
                        preview.pathname.replace(/\/$/,'')!=='/main/writer/preview/'+args.bid+'&'+args.draft_id ||
                        edit.pathname.replace(/\/$/,'')!=='/main/writer/'+args.bid+'/publish/'+args.draft_id ||
                        new URL(edit.href).searchParams.get("enter_from")!=="modifydraft") return false;
                }
                const text=row.innerText;
                if (/已发布|审核|待发布|定时发布|已定时|已提交|发布成功|已下架|等待发布/.test(text)) return false;
                const compact=s=>s.replace(/\s/g,'');
                const cells=[...row.querySelectorAll('td,[role=cell],[role=gridcell],[data-draft-title],.chapter-title,.draft-title')];
                return cells.some(c=>compact(c.innerText)===compact(args.title)) &&
                    (!args.word_count || cells.some(c=>Number(c.innerText.replace(/,/g,''))===args.word_count)) &&
                    (id || !/^\d+$/.test(args.draft_id) ||
                        [...row.querySelectorAll('a[href]')].some(a=>a.href.split(/\D+/).includes(args.draft_id)));
            }""", dict(target, bid=bid)):
                raise EditorNavigationError("草稿行、标题或状态发生变化，停止删除。")

        shells = page.locator('[role=dialog]:visible,[role=alertdialog]:visible,dialog:visible,'
                              '.arco-modal:visible,.arco-popconfirm:visible,.ant-modal:visible,.ant-popconfirm:visible,'
                              '.byte-modal:visible,.arco-modal-confirm:visible')
        # Some sites render a plain div popup rather than a role=dialog.
        official = page.get_by_text(re.compile(r"^\s*确定删除该草稿内容[?？]\s*$")).locator(
            "xpath=ancestor::*[not(self::body) and not(self::html) and contains(.,'删除后该草稿不可恢复')"
            " and .//*[normalize-space(.)='取消'] and .//*[normalize-space(.)='删除']][1]")
        dialogs = shells.or_(official)
        def visible_dialogs():
            visible = [node for node in dialogs.element_handles() if node.is_visible()]
            return [node for node in visible if not any(node.evaluate("(a,b)=>a.contains(b)", child)
                                                        for child in visible if node is not child)]
        if visible_dialogs():
            raise EditorNavigationError("草稿列表有其他弹窗，未操作。")
        check_target()
        btn.click(timeout=2500)
        deadline = time.monotonic() + 4
        while True:
            self._check_control()
            opened = visible_dialogs()
            if len(opened) == 1 and "删除" in opened[0].inner_text():
                break
            if time.monotonic() >= deadline:
                raise EditorNavigationError("未识别唯一的删除提示，已停止，请刷新草稿箱核对。")
            page.wait_for_timeout(100)
        dialog = opened[0]
        text = re.sub(r"\s+", "", dialog.inner_text())
        title = re.sub(r"\s+", "", target["title"])
        named = any(left + title + right in text for left,right in ("《》","“”","「」","【】"))
        generic = re.search(r"(?:确认|确定|是否|真的|要)删除(?:该|本|此|这篇|这条|这份|当前)?(?:草稿|章节)(?:吗|么|[?？!！。，,]|删除后|取消)", text)
        exact_prompt = re.fullmatch(r"确定删除该草稿内容[?？][×✕]?删除后该草稿不可恢复[，,]确认删除该草稿[?？]取消删除", text)
        if btn.evaluate("b=>b.matches('.icon-delete.tomato-delete')") and not (exact_prompt or named):
            raise EditorNavigationError("弹窗与草稿删除提示不符，未确认。")
        if (not re.search(r"(?:确认|确定|是否|真的|要)删除|删除(?:该|本|此|这|草稿|章节)", text)
                or not (named or generic or exact_prompt)
                or (named and len(re.findall(r"[《“「【]", text)) != 1)
                or re.search(r"全部|所有|批量|删除作品|删除书籍|删除小说|发布|审核", text)
                or (not named and (not did.isdigit() or re.search(r"第.{1,8}章|[《“「【]", text)))):
            raise EditorNavigationError("删除提示没有唯一对应所选草稿，未确认删除。")
        confirm = [b for b in dialog.query_selector_all("button,[role=button]") if b.is_visible()
                   and b.is_enabled() and re.sub(r"\s+", "", b.inner_text()) in {"删除","确认删除","确定删除","确认","确定"}]
        if not confirm and exact_prompt:
            confirm = [b for b in dialog.query_selector_all("div,span,a") if b.is_visible()
                       and b.evaluate("e=>!e.children.length && e.innerText.trim()==='删除' && !e.closest('[disabled],[aria-disabled=true]')")]
        if len(confirm) != 1 or re.sub(r"\s+", "", dialog.inner_text()) != text:
            raise EditorNavigationError("删除确认按钮不唯一或弹窗已变化，未确认。")
        check_target()
        opened = visible_dialogs()
        if (len(opened) != 1 or not dialog.evaluate("(a,b)=>a===b", opened[0])
                or re.sub(r"\s+", "", dialog.inner_text()) != text):
            raise EditorNavigationError("删除弹窗发生变化，未确认。")
        self._check_control()
        self.emit_log("INFO", f"已定位唯一草稿及删除提示，确认一次：{target['title']}。")
        confirm[0].click(timeout=3000)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and dialog.is_visible():
            page.wait_for_timeout(120)
        page.wait_for_timeout(400)

    @_serialized_start
    def start_draft_delete(self, book_id, bid, name, targets):
        if self.update_busy():
            raise RuntimeError("另有任务正在运行，请稍后再删除。")
        book = storage.get_book(book_id)
        if not book or not bid or (str(book.get("fanqie_book_id")), book["book_name"]) != (bid, name):
            raise ValueError("目标作品已变化，请重新拉取。")
        with self._lock:
            if self._draft_fetch.get(book_id, {}).get("state") == "error":
                raise ValueError("上次操作未核实，请重新拉取官网草稿箱再删除。")
        cached = {d["draft_id"]: d for d in self.get_cached_drafts(book_id)}
        keys = [t["draft_id"] for t in targets]
        if (not keys or len(set(keys)) != len(keys) or
                any(t != {k:cached.get(t["draft_id"], {}).get(k) for k in
                          ("draft_id","title","chapter_num","word_count")} for t in targets)):
            raise ValueError("勾选项与已核对的草稿不一致，请重新拉取。")
        with self._lock:
            self._pause_event.set()
            self._stop_requested = False
            self._status = TaskStatus(state="running", mode="delete_drafts", book_id=book_id, book_name=name,
                                      total=len(keys), dry_run=False, started_at=datetime.now().isoformat(" "))
            self._draft_fetch[book_id] = dict(state="running", source="delete", message="正在逐条核对并删除草稿…")
        def worker():
            self._browser_alive = True
            state, message, done = "error", "删除未完成", 0
            try:
                from playwright.sync_api import sync_playwright
                cfg = storage.get_selectors().get("draft_box", {})
                with sync_playwright() as p:
                    ctx = self._launch_persistent_context(p, headless=True)
                    try:
                        page = ctx.new_page()
                        live = self._delete_snapshot(page, book, cfg)
                        if any(live.get(k) != cached[k] for k in keys):
                            raise EditorNavigationError("所选草稿已变化或非草稿状态，未删除。")
                        for key in keys:
                            target = cached[key]
                            with self._lock:
                                self._status.current_chapter = target.get("chapter_num")
                                self._status.current_title = target["title"]
                            self.emit_log("INFO", f"正在删除《{name}》草稿：{target['title']}")
                            self._delete_one(page, book, cfg, target)
                            del live[key]
                            previous_zero = False
                            for attempt in range(3):
                                try:
                                    after = self._delete_snapshot(page, book, cfg)
                                except EditorNavigationError as exc:
                                    # Only after deleting the sole remaining verified ID:
                                    # require two independent full waits if the site has no empty text.
                                    zero = not live and isinstance(exc, _DraftIncomplete) and exc.zero_only
                                    if zero and previous_zero:
                                        after = {}
                                        break
                                    previous_zero = zero
                                    if attempt == 2:
                                        raise
                                    self._sleep_with_control(1)
                                    continue
                                previous_zero = False
                                if after == live:
                                    break
                                self._sleep_with_control(1)
                            else:
                                raise SubmissionUncertainError("刷新后未能确认仅目标草稿消失，请核对官网。")
                            done += 1
                            with self._lock:
                                self._status.completed = self._status.succeeded = done
                                self._draft_cache[book_id] = sorted(after.values(), key=lambda d:d.get("chapter_num") or 1000000)
                                self._draft_sync_version += 1
                                self._draft_fetch[book_id] = dict(state="running", source="delete", version=self._draft_sync_version,
                                    message=f"官网已核对移除 {done}/{len(keys)} 篇。")
                            self.emit_log("SUCCESS", f"草稿箱已核对移除：{target['title']}")
                            n = target.get("chapter_num")
                            rec = storage.get_book_progress(book_id)["records"].get(str(n), {})
                            if (n and rec.get("mode") == "draft" and rec.get("status") == "success"
                                    and catalog.draft_title_parts(f"第{n}章 " + rec["title"]) == catalog.draft_title_parts(target["title"])
                                    and not any(row.get("chapter_num") == n for row in live.values())):
                                storage.clear_book_progress(book_id, [n])
                    finally:
                        ctx.close()
                state, message = "completed", f"《{name}》已核对移除 {done} 篇草稿，剩余 {len(live)} 篇。"
            except Exception as exc:
                state = "stopped" if isinstance(exc, TaskStoppedError) else "error"
                message = f"已核对移除 {done}/{len(keys)} 篇，已停止，不自动重试。请刷新草稿箱。{exc}"
            finally:
                self._browser_alive = False
                self.emit_log("SUCCESS" if state == "completed" else "WARN", message)
                with self._lock:
                    self._draft_sync_version += 1
                    if state == "completed":
                        self._draft_cache[book_id] = sorted(live.values(), key=lambda d:d.get("chapter_num") or 1000000)
                    self._draft_fetch[book_id] = dict(state=("success" if live else "empty") if state == "completed" else "error",
                        message=message, source="delete", version=self._draft_sync_version)
                    self._status.state = state
                    if state == "error":
                        self._status.failed = 1
                        self._status.alarm_message = message
                    self._status.finished_at = datetime.now().isoformat(" ")
        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()
        return self.get_status()

    # -------------------- 启动草稿箱批量定时发布 --------------------

    @_serialized_start
    def start_draft_schedule_batch(
        self,
        book_id: str,
        drafts: List[Dict[str, Any]],
        dry_run: bool = True,
        min_delay: int = 5,
        max_delay: int = 15,
        teaser_keywords: str = "",
        allow_full_check: bool = False,
        allow_typo_continue: bool = False,
    ) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍配置")
        with self._lock:
            last = self._draft_fetch.get(book_id, {})
            if last.get("source") == "delete" and last.get("state") == "error":
                raise ValueError("上次删除未核实，请重新拉取草稿箱再排期。")
        drafts = catalog.merge_drafts(drafts)
        verified = {row["draft_id"]: row for row in self.get_cached_drafts(book_id)}
        if not drafts or any(d["draft_id"] not in verified or
                catalog.draft_title_parts(d["title"]) != catalog.draft_title_parts(verified[d["draft_id"]]["title"]) for d in drafts):
            raise ValueError("请先重新拉取并勾选本次核对过的草稿；旧列表不能用于排期。")
        drafts = [{**verified[d["draft_id"]], **{key: d.get(key, "") for key in
                   ("publish_date", "publish_time", "scheduled_at")}} for d in drafts]
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("随机间隔范围无效")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("已有任务正在运行中，请先等待完成或点击停止。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先关闭登录浏览器窗口。")

            self._require_background_idle()
            self._stop_requested = False
            self._pause_event.set()
            self._status = TaskStatus(
                state="running",
                book_id=book_id,
                book_name=book["book_name"],
                mode="draft_scheduled",
                dry_run=dry_run,
                total=len(drafts),
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

        self.emit_log(
            "INFO",
            f"开始草稿箱定时发布：《{book['book_name']}》｜本次共 {len(drafts)} 篇草稿｜试跑模式：{'开启' if dry_run else '关闭'}",
        )

        def _draft_batch_worker() -> None:
            from playwright.sync_api import sync_playwright

            selectors = storage.get_selectors()
            self._browser_alive = True

            try:
                with sync_playwright() as p:
                    ctx = self._launch_persistent_context(p, headless=True)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    planned, _ = self._planned_batch(ctx, book_id, book, selectors, drafts, existing=True)
                    for idx, dr in enumerate(planned):
                        self._check_control()
                        ch_num = catalog.nonnegative_int(dr.get("chapter_num"))
                        title = dr.get("title", f"草稿{idx + 1}")
                        scheduled_at = dr.get("scheduled_at", "")

                        with self._lock:
                            self._status.current_chapter = ch_num
                            self._status.current_title = title

                        self.emit_log(
                            "INFO",
                            f"正在定时发布草稿 ({idx + 1}/{len(drafts)})：《{title}》→ {scheduled_at}",
                        )

                        try:
                            result_status = self._process_existing_draft(
                                page=page,
                                book=book,
                                draft=dr,
                                dry_run=dry_run,
                                teaser_keywords=teaser_keywords,
                                selectors=selectors,
                                allow_full_check=allow_full_check,
                                allow_typo_continue=allow_typo_continue,
                            )
                            if ch_num is not None and result_status in ("success", "in_review"):
                                with self._lock:
                                    self._draft_cache[book_id] = [d for d in self._draft_cache.get(book_id, [])
                                                                  if d["draft_id"] != dr["draft_id"]]
                                    self._draft_sync_version += 1
                                    self._draft_fetch[book_id] = dict(state="success", source="schedule",
                                        version=self._draft_sync_version, message="已移除已确认提交的草稿。")
                                storage.record_chapter_result(
                                    book_id=book_id,
                                    chapter_num=ch_num,
                                    title=dr["title"],
                                    mode="scheduled",
                                    status=result_status,
                                    scheduled_at=scheduled_at,
                                    message="排期已提交，审核中" if result_status == "in_review" else "草稿排期已确认",
                                )
                            with self._lock:
                                self._status.completed += 1
                                self._status.succeeded += 1

                            if dry_run:
                                self.emit_log(
                                    "SUCCESS",
                                    "后台试跑已验证首篇草稿，未点击「确认发布」。",
                                )
                                break

                        except AntiMixupError as alarm_exc:
                            self.emit_log("ERROR", str(alarm_exc))
                            with self._lock:
                                self._status.state = "alarm"
                                self._status.alarm_message = str(alarm_exc)
                                self._status.failed += 1
                            return
                        except SubmissionUncertainError as exc:
                            self.emit_log("WARN", f"《{title}》待核对：{exc} 已停止后续任务。")
                            with self._lock:
                                self._status.state = "uncertain"
                                self._status.alarm_message = str(exc)
                            return
                        except EditorNavigationError as exc:
                            self.emit_log("ERROR", f"草稿《{title}》：{exc} 已停止批次。")
                            with self._lock:
                                self._status.state = "error"
                                self._status.alarm_message = str(exc)
                                self._status.completed += 1
                                self._status.failed += 1
                            return
                        except TaskStoppedError:
                            raise
                        except Exception as ch_exc:
                            self.emit_log("ERROR", f"草稿《{title}》定时发布失败：{ch_exc}")
                            with self._lock:
                                self._status.completed += 1
                                self._status.failed += 1
                                if dr.get("rename_to"):
                                    self._status.state = "error"
                                    self._status.alarm_message = "改名草稿处理异常，请重新拉取核对后再操作。"
                                    return

                        finally:
                            for extra_page in ctx.pages:
                                if extra_page is not page:
                                    extra_page.close()

                        if idx < len(drafts) - 1 and not dry_run:
                            wait_sec = random.uniform(min_delay, max_delay)
                            self.emit_log("INFO", f"下一篇草稿将在 {wait_sec:.1f} 秒后处理。")
                            self._sleep_with_control(wait_sec)

                    ctx.close()

                with self._lock:
                    if self._status.state not in ("stopped", "alarm", "error", "uncertain"):
                        self._status.state = "completed"
                self.emit_log(
                    "WARN" if self._status.failed else "SUCCESS",
                    (f"草稿试跑结束：通过 {self._status.succeeded} 篇，未提交；正式发布仍需官网回执。"
                     if dry_run else f"草稿箱定时发布结束：已提交 {self._status.succeeded} 篇，失败 {self._status.failed} 篇。"),
                )
            except TaskStoppedError:
                with self._lock:
                    self._status.state = "stopped"
                self.emit_log("WARN", "草稿箱定时发布已按指令停止。")
            except Exception as fatal_exc:
                with self._lock:
                    self._status.state = "error"
                    self._status.alarm_message = str(fatal_exc)
                self.emit_log("ERROR", f"草稿箱定时发布异常终止：{fatal_exc}")
            finally:
                self._browser_alive = False
                with self._lock:
                    self._status.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self._worker_thread = threading.Thread(target=_draft_batch_worker, daemon=True)
        self._worker_thread.start()
        return self.get_status()

    # -------------------- 启动本地稿件批量发布 --------------------

    def _title_history(self, page, book):
        """Read only status-backed chapter rows on the verified management page."""
        bid, name = str(book["fanqie_book_id"]), book["book_name"]
        history, previous, seen = [], None, set()
        for index in range(50):
            deadline = time.monotonic() + 2.5
            while True:
                self._check_control()
                _require_book_manage(page, bid, name)
                rows = page.locator("tr:visible, [role=row]:visible").evaluate_all(r"""rows =>
                    rows.map(r => [...r.querySelectorAll('td,[role=cell],[role=gridcell]')]
                    .filter(c => c.getClientRects().length).map(c => c.innerText.trim()))""")
                titles = [cell for row in rows if any(v in ("已发布","审核中","待发布","已定时","待审核") for v in row)
                          for cell in row if catalog.draft_title_parts(cell)[0] is not None]
                if titles and titles != previous:
                    break
                if time.monotonic() >= deadline or page.get_by_text(
                        re.compile(r"^(暂无章节|暂无数据|还没有章节)$")).first.is_visible():
                    return history
                page.wait_for_timeout(150)
            if tuple(titles) in seen:
                self.emit_log("WARN", "章节管理返回重复页面，查重以已读取记录为准。")
                break
            seen.add(tuple(titles))
            history.extend(titles)
            if index and index % 5 == 0:
                self.emit_log("INFO", f"查重已读取 {len(history)} 条章节记录…")
            pager = page.locator('[title="下一页"]:visible,[aria-label="下一页"]:visible,.arco-pagination-item-next:visible')
            if pager.count() != 1 or not pager.is_enabled() or pager.evaluate(
                    "e=>!!e.closest('[disabled],[aria-disabled=true],[class*=-disabled]')"):
                break
            _require_book_manage(page, bid, name)
            previous = titles
            try:
                pager.click(timeout=2000)
            except Exception:
                self.emit_log("WARN", "历史章节翻页未完成，查重以已读取记录为准。")
                break
        return history

    def _planned_batch(self, ctx, book_id, book, selectors, items, *, existing=False, importing=False):
        self.emit_log("INFO", "正在核对同书章节标题、草稿箱和本地记录…")
        records = storage.get_book_progress(book_id)["records"]
        history = []
        drafts = self.get_cached_drafts(book_id)
        try:
            drafts = self._import_draft_list(ctx, book_id, book, selectors, history=history,
                                             optional=not (importing or existing))
        except (TaskStoppedError, AntiMixupError):
            raise
        except Exception as exc:
            if importing or existing:
                raise
            self.emit_log("WARN", f"草稿箱未刷新，仅按本次读取到的章节、缓存和本地记录查重：{exc}")
        if importing:
            txt_import.check_conflicts(items, drafts, records)
        if existing:
            selected = {d["draft_id"] for d in items}
            submitted = {catalog.draft_title_parts(t)[0] for t in history}
            submitted.update(d.get("chapter_num") for d in drafts if d["draft_id"] not in selected)
            for d in items:
                n = d.get("chapter_num")
                rec = records.get(str(n), {})
                if n and (n in submitted or (rec.get("mode") != "draft" and
                        rec.get("status") in ("success", "in_review", "uncertain"))):
                    raise ValueError(f"第 {n} 章另有同章草稿、发布记录或待核对，已停止排期。")
            live = {row["draft_id"]: row for row in drafts}
            if any(live.get(d["draft_id"], {}).get("title") != d["title"] for d in items):
                raise ValueError("所选草稿已变化，请重新拉取后再排期。")
        else:
            occupied = {catalog.draft_title_parts(t)[0] for t in history}
            occupied.update(d.get("chapter_num") for d in drafts)
            for ch in items:
                if int(ch["chapter_num"]) in occupied:
                    raise ValueError(f"官网已有第 {ch['chapter_num']} 章，请核对后再操作，不覆盖。")
        planned = catalog.plan_titles(items, drafts, records, history, existing=existing)
        self.emit_log("INFO", f"参与查重：章节管理 {len(history)} 条、草稿 {len(drafts)} 篇及本地记录。")
        for old, new in zip(items, planned):
            if old["title"] != new["title"] or new.get("rename_to"):
                self.emit_log("INFO", f"第 {old['chapter_num']} 章《{old['title']}》重名，计划使用数字标题《{old['chapter_num']}》。")
        return planned, drafts

    def _import_draft_list(self, ctx, book_id, book, selectors, *, history=None, optional=False):
        """Read all verified pages without leaving the active editor or clicking save."""
        self._check_control()
        probe = ctx.new_page()
        try:
            probe.goto(book["writer_url"], wait_until="domcontentloaded", timeout=30000)
            bid, name = str(book["fanqie_book_id"]), book["book_name"]
            cfg = selectors.get("draft_box", {})
            if history is not None:
                history.extend(self._title_history(probe, book))
                if optional and not probe.get_by_text(_DRAFT_TAB).count():
                    self.emit_log("WARN", "未读取到草稿入口，按本地草稿缓存查重。")
                    return self.get_cached_drafts(book_id)
                if history:
                    probe.goto(book["writer_url"], wait_until="domcontentloaded", timeout=30000)
            scope, evidence = _open_verified_drafts(probe, bid, cfg, book_name=name)
            drafts = []
            for rows in _draft_pages(probe, scope, cfg, evidence, book_id=bid, book_name=name):
                self._check_control()
                drafts.extend(row for row, _ in rows)
            drafts = sorted(catalog.merge_drafts(drafts), key=lambda d: d.get("chapter_num") or 1000000)
        finally:
            probe.close()
        if history is not None:
            return drafts  # preflight must not clear the visible schedule or selection
        with self._lock:
            self._draft_cache[book_id] = drafts
            self._draft_sync_version += 1
            self._draft_fetch[book_id] = dict(state="success" if drafts else "empty",
                count=len(drafts), version=self._draft_sync_version, source="txt",
                message=f"《{name}》草稿箱已刷新，共 {len(drafts)} 篇。")
        return drafts

    def _confirm_txt_draft(self, ctx, book_id, book, selectors, chapter, before):
        # Some editor versions navigate instead of showing a receipt. Read only, never retry a save.
        for attempt in range(2):
            try:
                if attempt:
                    self._sleep_with_control(1.5)
                after = self._import_draft_list(ctx, book_id, book, selectors)
                if txt_import.is_new_draft(chapter, before, after):
                    self.emit_log("SUCCESS", f"官网草稿箱已核对新增：第 {chapter['chapter_num']} 章《{chapter['title']}》。")
                    return after
            except (TaskStoppedError, AntiMixupError):
                raise
            except Exception as exc:
                self.emit_log("WARN", f"保存后读取草稿箱失败：{exc}")
        raise SubmissionUncertainError("保存后未在草稿箱唯一核对到新增的同章同标题草稿，已停止。请先拉取官网草稿箱，不要重复导入。")

    @_serialized_start
    def start_batch(
        self,
        book_id: str,
        chapters: List[Dict[str, Any]],
        mode: str,
        dry_run: bool = True,
        min_delay: int = 5,
        max_delay: int = 15,
        teaser_keywords: str = "",
        allow_full_check: bool = False,
        allow_typo_continue: bool = False,
        import_target: tuple[str, str] | None = None,
    ) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍配置")
        if import_target is not None:
            if (mode != "draft" or dry_run or not import_target[0] or book.get("can_create_chapter") is not True
                    or import_target != (str(book.get("fanqie_book_id") or ""), book["book_name"])):
                raise ValueError("导入目标已变化或不可新建章节，请重新同步作品并选择 TXT。")
            txt_import.validate(chapters)
        if not dry_run and chapters and import_target is None:
            records = storage.get_book_progress(book_id)["records"]
            seen = set()
            for ch in chapters:
                n = int(ch["chapter_num"])
                if n in seen:
                    raise ValueError(f"第 {n} 章重复，请只保留一份。")
                seen.add(n)
                record = records.get(str(n), {})
                if record.get("status") in ("in_review", "uncertain", "success"):
                    raise ValueError(f"第 {n} 章已有发布记录或待核对，请取消勾选，不要重复发布。")
        if not chapters:
            raise ValueError("请至少勾选一个章节")
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("随机间隔范围无效，请确保 最小秒数 <= 最大秒数 且 >= 0")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("已有任务正在运行中，请先等待完成或点击停止。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先完成登录或关闭登录浏览器窗口，再启动自动发布任务。")

            self._require_background_idle()
            self._stop_requested = False
            self._pause_event.set()
            self._status = TaskStatus(
                state="running",
                book_id=book_id,
                book_name=book["book_name"],
                mode=mode,
                dry_run=dry_run,
                total=len(chapters),
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )

        mode_names = {"draft": "仅存草稿", "publish_now": "立即发布", "scheduled": "定时发布"}
        self.emit_log(
            "INFO",
            f"开始任务：《{book['book_name']}》｜模式：{mode_names.get(mode, mode)}｜"
            f"共 {len(chapters)} 章｜试跑模式：{'开启' if dry_run else '关闭'}｜随机间隔：{min_delay}-{max_delay} 秒",
        )

        def _batch_worker() -> None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError:
                self.emit_log("ERROR", "未安装 playwright。")
                with self._lock:
                    self._status.state = "error"
                    self._status.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                return

            selectors = storage.get_selectors()
            self._browser_alive = True

            try:
                with sync_playwright() as p:
                    ctx = self._launch_persistent_context(p, headless=True)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    planned, before = self._planned_batch(ctx, book_id, book, selectors, chapters,
                                                          importing=import_target is not None)
                    for idx, ch in enumerate(planned):
                        self._check_control()
                        ch_num = int(ch["chapter_num"])
                        ch_title = ch.get("title", f"第{ch_num}章")
                        scheduled_at = ch.get("scheduled_at", "")

                        with self._lock:
                            self._status.current_chapter = ch_num
                            self._status.current_title = ch_title

                        self.emit_log(
                            "INFO",
                            f"正在处理 ({idx + 1}/{len(chapters)})：第 {ch_num} 章《{ch_title}》",
                        )

                        try:
                            try:
                                result_status = self._process_single_chapter(
                                    page=page,
                                    book=book,
                                    chapter=ch,
                                    mode=mode,
                                    dry_run=dry_run,
                                    teaser_keywords=teaser_keywords,
                                    selectors=selectors,
                                    allow_full_check=allow_full_check,
                                    allow_typo_continue=allow_typo_continue,
                                )
                            except _AwaitingChapterList as pending:
                                if mode != "publish_now" or dry_run or import_target is not None:
                                    raise
                                result_status = self._recheck_submission(p, book_id, book, ch, pending.started)
                            except SubmissionUncertainError:
                                if import_target is None:
                                    raise
                                self.emit_log("INFO", "未收到明确保存回执，只读复核官网草稿箱。")
                            if import_target is not None:
                                before = self._confirm_txt_draft(ctx, book_id, book, selectors, ch, before)
                                result_status = "success"
                            if result_status in ("success", "in_review"):
                                storage.record_chapter_result(
                                    book_id=book_id,
                                    chapter_num=ch_num,
                                    title=ch_title,
                                    mode=mode,
                                    status=result_status,
                                    scheduled_at=scheduled_at,
                                    message=("已在官网草稿箱复核" if import_target else
                                             "已提交，审核中" if result_status == "in_review" else "执行成功"),
                                    advance_last=import_target is None,
                                )
                            with self._lock:
                                self._status.completed += 1
                                self._status.succeeded += 1

                            if dry_run:
                                self.emit_log(
                                    "SUCCESS",
                                    "后台试跑已验证首章，未点击保存或发布。可在运行日志查看结果。",
                                )
                                break

                        except AntiMixupError as alarm_exc:
                            self.emit_log("ERROR", str(alarm_exc))
                            storage.record_chapter_result(
                                book_id=book_id,
                                chapter_num=ch_num,
                                title=ch_title,
                                mode=mode,
                                status="failed",
                                scheduled_at=scheduled_at,
                                message=str(alarm_exc),
                            )
                            with self._lock:
                                self._status.state = "alarm"
                                self._status.alarm_message = str(alarm_exc)
                                self._status.failed += 1
                                self._status.failed_chapters.append(ch_num)
                            return

                        except TaskStoppedError:
                            raise

                        except SubmissionUncertainError as exc:
                            self.emit_log("WARN", f"《{ch_title}》待核对：{exc} 已停止后续任务。")
                            if mode == "publish_now" and not dry_run:
                                storage.record_chapter_result(book_id, ch_num, ch_title, mode, "uncertain",
                                                              message=str(exc), advance_last=False)
                            with self._lock:
                                self._status.state = "uncertain"
                                self._status.alarm_message = str(exc)
                            return
                        except EditorNavigationError as exc:
                            self.emit_log("ERROR", f"第 {ch_num} 章：{exc} 后续章节未执行，进度未改写。")
                            with self._lock:
                                self._status.state = "error"
                                self._status.alarm_message = str(exc)
                            break

                        except Exception as ch_exc:
                            if import_target is not None:
                                raise RuntimeError(f"第 {ch_num} 章导入中断，请先核对草稿箱：{ch_exc}") from ch_exc
                            err_msg = f"第 {ch_num} 章处理失败：{ch_exc}"
                            self.emit_log("ERROR", err_msg)
                            storage.record_chapter_result(
                                book_id=book_id,
                                chapter_num=ch_num,
                                title=ch_title,
                                mode=mode,
                                status="failed",
                                scheduled_at=scheduled_at,
                                message=str(ch_exc),
                            )
                            with self._lock:
                                self._status.completed += 1
                                self._status.failed += 1
                                self._status.failed_chapters.append(ch_num)

                        finally:
                            for extra_page in ctx.pages:
                                if extra_page is not page:
                                    extra_page.close()

                        if idx < len(chapters) - 1 and not dry_run:
                            wait_sec = random.uniform(min_delay, max_delay)
                            self.emit_log("INFO", f"下一章将在 {wait_sec:.1f} 秒后处理。")
                            self._sleep_with_control(wait_sec)

                    ctx.close()

                with self._lock:
                    if self._status.state not in ("stopped", "alarm", "error", "uncertain"):
                        self._status.state = "completed"
                if self._status.state == "completed":
                    if import_target is not None:
                        self.emit_log("SUCCESS", f"已核对 {self._status.succeeded} 章新草稿，未发布。")
                        return
                    self.emit_log("WARN" if self._status.failed else "SUCCESS", f"批量任务结束：成功 {self._status.succeeded} 章，失败 {self._status.failed} 章。")

            except TaskStoppedError:
                with self._lock:
                    self._status.state = "stopped"
                self.emit_log("WARN", "批量任务已按指令停止。可使用「仅选未发布/失败章」继续续传。")
            except Exception as fatal_exc:
                with self._lock:
                    self._status.state = "error"
                    self._status.alarm_message = str(fatal_exc)
                self.emit_log("ERROR", f"任务异常终止：{fatal_exc}")
            finally:
                self._browser_alive = False
                with self._lock:
                    self._status.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        self._worker_thread = threading.Thread(target=_batch_worker, daemon=True)
        self._worker_thread.start()
        return self.get_status()


automator = FanqieAutomator()
