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
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from . import catalog, storage


class AntiMixupError(RuntimeError):
    """防发串校验失败时抛出，立即中止整批任务。"""


class EditorNavigationError(RuntimeError):
    """编辑器未就绪时停止本批次，而不是将后续章节逐个记作失败。"""


class TaskStoppedError(RuntimeError):
    """用户主动停止任务时抛出。"""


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
    return exp == obs or exp in obs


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
        ctx.storage_state(path=str(storage.STORAGE_STATE_FILE))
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
                    f"https://fanqienovel.com/main/writer/publish/{fanqie_book_id}/{iid}"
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


def _probe_book_chapters(page, book, selectors):
    """只查看管理页和分页；不打开编辑器，不创建或发布章节。"""
    page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=12000)
    parsed = urlsplit(page.url)
    host = parsed.hostname or ""
    book_id = book["fanqie_book_id"]
    if not (host == "fanqienovel.com" or host.endswith(".fanqienovel.com")) or not re.search(
        rf"/chapter-manage/{re.escape(book_id)}(?:/|$)", parsed.path
    ):
        return False, None

    create_controls = page.get_by_role("button", name=_NEW_CHAPTER_NAMES).or_(
        page.get_by_role("link", name=_NEW_CHAPTER_NAMES))
    for selector in selectors.get("navigation", {}).get("new_chapter_button", []):
        if "去写作" not in selector:
            create_controls = create_controls.or_(page.locator(selector))
    try:
        create_controls.first.wait_for(state="visible", timeout=2800)
    except Exception:
        pass
    creatable = any(node.is_visible() and node.is_enabled() and not node.evaluate(
        "el => !!el.closest('[aria-disabled=true], [disabled], [class*=\"-disabled\"]')"
    ) for node in create_controls.all())
    published = catalog.published_from_text(page.locator("body").inner_text(timeout=4000))
    tab = _first_visible(page.get_by_role("tab", name=_PUBLISHED_TAB_NAMES).or_(
        page.locator(_TAB_LIKE).filter(has_text=_PUBLISHED_TAB_NAMES)))
    if published is not None or tab is None:
        return creatable, published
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
    return creatable, published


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
        ctx = playwright_obj.firefox.launch_persistent_context(
            user_data_dir=str(storage.BROWSER_PROFILE_DIR),
            headless=headless,
            no_viewport=True,
            locale="zh-CN",
        )
        self.emit_log("INFO", "已在后台启动内置 Firefox。" if headless else "已打开内置 Firefox 登录窗口。")
        if _restore_saved_cookies_if_needed(ctx):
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

    def open_login_browser(self, target_url: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务再打开登录浏览器。")
            if self._login_thread and self._login_thread.is_alive():
                self._force_check_login.set()
                return {"ok": True, "message": "登录浏览器已打开，正在立即检测你的登录状态..."}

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

    def sync_books_async(self) -> Dict[str, Any]:
        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务。")
            if self._login_thread and self._login_thread.is_alive():
                self._force_check_login.set()
                return {"ok": True, "message": "正在立即检测已打开的登录浏览器并同步书籍，请稍候..."}
            if self._sync_thread and self._sync_thread.is_alive():
                return {"ok": True, "message": "正在获取书籍中，请稍候..."}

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

    def fetch_drafts_async(self, book_id: str) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍，请先获取或添加书籍。")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("当前有发布任务正在运行，请先停止任务。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先关闭登录浏览器窗口。")
            if self._draft_thread and self._draft_thread.is_alive():
                return {"ok": True, "message": "正在拉取草稿箱文章，请稍候..."}

        def _draft_worker() -> None:
            from playwright.sync_api import sync_playwright

            self._browser_alive = True
            selectors = storage.get_selectors()
            draft_cfg = selectors.get("draft_box", {})
            found_drafts: Dict[str, Dict[str, Any]] = {}
            fq_bid = (book.get("fanqie_book_id") or "").strip()
            if not fq_bid:
                m = re.search(r"(\d{6,})", book.get("writer_url") or "")
                if m:
                    fq_bid = m.group(1)

            self.emit_log("INFO", f"正在拉取《{book['book_name']}》的草稿箱文章列表...")
            try:
                with sync_playwright() as p:
                    ctx = self._launch_persistent_context(p, headless=True)
                    page = ctx.pages[0] if ctx.pages else ctx.new_page()

                    def _on_response(resp: Any) -> None:
                        try:
                            ct = (resp.headers.get("content-type") or "").lower()
                            if "json" not in ct:
                                return
                            u = resp.url.lower()
                            if any(k in u for k in ("draft", "chapter", "article", "item")):
                                _extract_drafts_from_json_payload(resp.json(), fq_bid, found_drafts)
                        except Exception:
                            pass

                    page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(2000)

                    login_keywords = selectors.get("urls", {}).get("login_check_keywords", ["login", "passport"])
                    if any(kw in page.url.lower() for kw in login_keywords):
                        storage.save_session_state(False, "")
                        self.emit_log("ERROR", "登录态已失效，请先重新登录番茄作家专区。")
                        ctx.close()
                        return

                    # 只在切换到草稿箱后采集，避免混入章节管理页的已发布文章。
                    tab_open = False
                    page.on("response", _on_response)
                    for sel in draft_cfg.get("draft_tab_button", []):
                        try:
                            tab = page.locator(sel).first
                            if tab.count() > 0 and tab.is_visible():
                                tab.click()
                                page.wait_for_timeout(2500)
                                tab_open = True
                                break
                        except Exception:
                            continue

                    page.remove_listener("response", _on_response)
                    if tab_open:
                        _extract_drafts_from_dom(page, found_drafts)
                    ctx.close()

                if not tab_open:
                    raise RuntimeError("未找到草稿箱标签；未将章节管理页的文章作为草稿导入。")
                unique = catalog.merge_drafts(found_drafts.values())
                for index, draft in enumerate(unique, start=1):
                    if draft.get("chapter_num") is None:
                        draft["chapter_num"] = index
                drafts = sorted(unique, key=lambda x: (int(x.get("chapter_num") or 0), x.get("title", "")))
                with self._lock:
                    self._draft_cache[book_id] = drafts
                    self._draft_sync_version += 1

                if drafts:
                    self.emit_log("SUCCESS", f"《{book['book_name']}》草稿箱拉取成功，共找到 {len(drafts)} 篇草稿！")
                else:
                    self.emit_log("WARN", f"《{book['book_name']}》草稿箱中暂未解析到文章（请确认该书草稿箱已有存稿）。")
            except Exception as exc:
                self.emit_log("ERROR", f"拉取草稿箱失败：{exc}")
            finally:
                self._browser_alive = False

        self._draft_thread = threading.Thread(target=_draft_worker, daemon=True)
        self._draft_thread.start()
        return {"ok": True, "message": f"正在拉取《{book['book_name']}》草稿箱文章，请稍候..."}

    # -------------------- 通用元素定位与发布逻辑 --------------------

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

    def _verify_anti_mixup(
        self,
        page: Any,
        book: Dict[str, Any],
        selectors: Dict[str, Any],
        stage_label: str,
        editor_scope: Any = None,
    ) -> None:
        anti_cfg = selectors.get("anti_mixup", {})
        book_title_sels = anti_cfg.get("book_title_selectors", [])
        last_sub_sels = anti_cfg.get("last_submitted_selectors", [])

        observed_book = self._try_read_text(page, book_title_sels)
        if not observed_book and editor_scope is not None and editor_scope is not page:
            observed_book = self._try_read_text(editor_scope, book_title_sels)
        expected_book = book["book_name"]

        if not observed_book:
            raise AntiMixupError(
                f"【防发串报警｜{stage_label}】未能在页面左上角读取到书名，无法确认当前后台书籍！"
                f"请检查是否已登录、链接是否正确，或在「选择器配置」中调整 anti_mixup.book_title_selectors。"
            )

        if not check_book_name_match(expected_book, observed_book):
            raise AntiMixupError(
                f"【防发串报警｜{stage_label}】页面书名不一致！当前选中书籍为《{expected_book}》，"
                f"但页面左上角显示为「{observed_book}」，已立即中止任务以防发串！"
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
                f"[{stage_label}] 防发串核对通过：页面书名「{observed_book}」匹配《{expected_book}》，"
                f"页面显示「{observed_last_text}」。",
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
                f"[{stage_label}] 防发串核对通过：页面书名「{observed_book}」匹配《{expected_book}》。",
            )

    def _fill_input_clean(self, locator: Any, value: str) -> None:
        locator.click()
        locator.fill("")
        locator.fill(value)

    def _fill_content_editor(self, page: Any, editor_loc: Any, content: str) -> None:
        tag_name = editor_loc.evaluate("el => el.tagName.toLowerCase()")
        editor_loc.click()
        if tag_name in ("textarea", "input"):
            editor_loc.fill("")
            editor_loc.fill(content)
        else:
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            paragraphs = content.split("\n")
            for idx, para in enumerate(paragraphs):
                if para:
                    page.keyboard.insert_text(para)
                if idx < len(paragraphs) - 1:
                    page.keyboard.press("Enter")

    def _set_switch_state(self, switch_loc: Any, desired_on: bool) -> None:
        is_on = switch_loc.evaluate(
            """el => {
                if (el.tagName && el.tagName.toLowerCase() === 'input') return !!el.checked;
                const aria = el.getAttribute('aria-checked');
                if (aria !== null) return aria === 'true';
                const cls = (el.className || '').toString();
                return cls.includes('checked') || cls.includes('active');
            }"""
        )
        if bool(is_on) != bool(desired_on):
            switch_loc.click()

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
    ) -> str:
        """在编辑器页面点击「下一步」并完成「发布设置」弹窗（供新章发布与草稿箱定时发布共用）。"""
        timeouts = selectors.get("timeouts_ms", {})
        el_timeout = int(timeouts.get("element_wait", 10000))
        modal_timeout = int(timeouts.get("modal_wait", 8000))
        after_submit_ms = int(timeouts.get("after_submit_wait", 3000))

        editor_cfg = selectors.get("editor", {})
        modal_cfg = selectors.get("publish_modal", {})
        ch_num_str = str(chapter.get("chapter_num", ""))

        next_btn, _ = self._find_first_visible(
            page, editor_cfg.get("next_step_button", []), timeout_ms=el_timeout, root=editor_scope
        )
        next_btn.click()
        self.emit_log("INFO", "已点击「下一步」，等待「发布设置」弹窗...")

        try:
            modal_loc, _ = self._find_first_visible(page, modal_cfg.get("modal_container", []), timeout_ms=modal_timeout, root=editor_scope)
        except TimeoutError:
            if editor_scope is None or editor_scope is page:
                raise
            modal_loc, _ = self._find_first_visible(page, modal_cfg.get("modal_container", []), timeout_ms=modal_timeout)

        use_ai = bool(book.get("use_ai", False))
        ai_sels = modal_cfg.get("ai_yes_radio" if use_ai else "ai_no_radio", [])
        ai_radio, _ = self._find_first_visible(page, ai_sels, timeout_ms=modal_timeout, root=modal_loc)
        ai_radio.click()
        self.emit_log("INFO", f"已选择「是否使用 AI」：{'是' if use_ai else '否'}")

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
                page, modal_cfg.get("schedule_date_input", []), timeout_ms=modal_timeout, root=modal_loc
            )
            self._fill_input_clean(date_input, pub_date)
            page.keyboard.press("Enter")

            time_input, _ = self._find_first_visible(
                page, modal_cfg.get("schedule_time_input", []), timeout_ms=modal_timeout, root=modal_loc
            )
            self._fill_input_clean(time_input, pub_time)
            page.keyboard.press("Enter")
            self.emit_log("INFO", f"已填入定时发布时间：{pub_date} {pub_time}")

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

        confirm_btn, _ = self._find_first_visible(
            page, modal_cfg.get("confirm_publish_button", []), timeout_ms=modal_timeout, root=modal_loc
        )

        if dry_run:
            confirm_btn.scroll_into_view_if_needed()
            self.emit_log(
                "SUCCESS",
                f"【试跑模式】《{chapter.get('title', '')}》已完成定时发布设置并停在「确认发布」按钮前，请核对页面！",
            )
            return "dry_run"

        confirm_btn.click()
        page.wait_for_timeout(after_submit_ms)
        self.emit_log("SUCCESS", f"《{chapter.get('title', '')}》已点击「确认发布」。")
        return "success"

    @staticmethod
    def _editor_form_scope(page: Any, editor_cfg: Dict[str, Any]) -> Any:
        def site_scope(scope):
            host = urlsplit(scope.url).hostname or ""
            return host == "fanqienovel.com" or host.endswith(".fanqienovel.com") or (scope is not page and scope.url in ("about:blank", "about:srcdoc"))

        if not site_scope(page):
            return None
        for scope in [page] + [frame for frame in page.frames if frame != page.main_frame]:
            if not site_scope(scope):
                continue
            try:
                def exists(group):
                    for selector in editor_cfg.get(group, []):
                        locator = scope.locator(selector).first
                        if locator.is_visible() and locator.is_editable(timeout=500):
                            return True
                    return False
                if exists("chapter_title_input") and exists("content_editor"):
                    return scope
            except Exception:
                continue
        return None

    def _open_editor_page(self, page: Any, book: Dict[str, Any], selectors: Dict[str, Any]) -> Tuple[Any, Any]:
        timeouts = selectors.get("timeouts_ms", {})
        page_timeout = int(timeouts.get("page_load", 30000))
        el_timeout = int(timeouts.get("element_wait", 10000))

        login_keywords = selectors.get("urls", {}).get("login_check_keywords", ["login", "passport"])
        editor_cfg = selectors.get("editor", {})
        nav_cfg = selectors.get("navigation", {})

        def ensure_login(candidate):
            if any(kw in candidate.url.lower() for kw in login_keywords):
                storage.save_session_state(False, "")
                raise EditorNavigationError("登录状态已失效，请先点「打开浏览器登录」重新登录。")

        try:
            page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=page_timeout)
            page.wait_for_timeout(600)
            ensure_login(page)
            scope = self._editor_form_scope(page, editor_cfg)
            if scope is not None:
                return page, scope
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
                    scope = self._editor_form_scope(candidate, editor_cfg)
                    if scope is not None:
                        return candidate, scope
                page.wait_for_timeout(200)
        except (TaskStoppedError, EditorNavigationError):
            raise
        except Exception as exc:
            raise EditorNavigationError("打开章节编辑器失败，已停止批次；请确认该书仍可新建章节。") from exc
        raise EditorNavigationError("新建章节后仍未识别到可编辑的标题和正文，已停止批次；未填写或提交该章。")

    def _process_single_chapter(
        self,
        page: Any,
        book: Dict[str, Any],
        chapter: Dict[str, Any],
        mode: str,
        dry_run: bool,
        teaser_keywords: str,
        selectors: Dict[str, Any],
    ) -> str:
        timeouts = selectors.get("timeouts_ms", {})
        el_timeout = int(timeouts.get("element_wait", 10000))
        after_submit_ms = int(timeouts.get("after_submit_wait", 3000))

        editor_cfg = selectors.get("editor", {})
        nav_cfg = selectors.get("navigation", {})

        page, editor_scope = self._open_editor_page(page, book, selectors)
        self._verify_anti_mixup(page, book, selectors, stage_label="填写前", editor_scope=editor_scope)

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

        ch_num_str = str(chapter["chapter_num"])
        try:
            num_input, _ = self._find_first_visible(
                page, editor_cfg.get("chapter_number_input", []), timeout_ms=3000, root=editor_scope
            )
            self._fill_input_clean(num_input, ch_num_str)
            self.emit_log("INFO", f"已填入章号：第 {ch_num_str} 章")
        except TimeoutError:
            self.emit_log("WARN", "未定位到独立章号输入框，跳过章号填写（请检查页面是否自动编号）。")

        title_input, _ = self._find_first_visible(
            page, editor_cfg.get("chapter_title_input", []), timeout_ms=el_timeout, root=editor_scope
        )
        self._fill_input_clean(title_input, chapter["title"])
        self.emit_log("INFO", f"已填入标题：{chapter['title']}")

        content_editor, _ = self._find_first_visible(
            page, editor_cfg.get("content_editor", []), timeout_ms=el_timeout, root=editor_scope
        )
        self._fill_content_editor(page, content_editor, chapter["content"])
        self.emit_log("INFO", f"已填入正文（{chapter.get('word_count', len(chapter['content']))} 字）")

        self._check_control()
        self._verify_anti_mixup(page, book, selectors, stage_label="提交前", editor_scope=editor_scope)

        if mode == "draft":
            draft_btn, _ = self._find_first_visible(
                page, editor_cfg.get("save_draft_button", []), timeout_ms=el_timeout, root=editor_scope
            )
            if dry_run:
                draft_btn.scroll_into_view_if_needed()
                self.emit_log(
                    "SUCCESS",
                    f"【试跑模式】第 {ch_num_str} 章内容已填完并停在「存草稿」按钮前，未实际保存。",
                )
                return "dry_run"

            draft_btn.click()
            page.wait_for_timeout(after_submit_ms)
            self.emit_log("SUCCESS", f"第 {ch_num_str} 章《{chapter['title']}》已点击「存草稿」。")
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
        )

    def _process_existing_draft(
        self,
        page: Any,
        book: Dict[str, Any],
        draft: Dict[str, Any],
        dry_run: bool,
        teaser_keywords: str,
        selectors: Dict[str, Any],
    ) -> str:
        """打开草稿箱中已有的文章，不改正文，防发串核对后直接进入定时发布弹窗。"""
        timeouts = selectors.get("timeouts_ms", {})
        page_timeout = int(timeouts.get("page_load", 30000))
        el_timeout = int(timeouts.get("element_wait", 10000))
        draft_cfg = selectors.get("draft_box", {})
        editor_cfg = selectors.get("editor", {})

        edit_url = (draft.get("edit_url") or "").strip()
        if edit_url:
            page.goto(edit_url, wait_until="domcontentloaded", timeout=page_timeout)
            page.wait_for_timeout(1500)
        else:
            page.goto(book["writer_url"], wait_until="domcontentloaded", timeout=page_timeout)
            page.wait_for_timeout(1500)
            for sel in draft_cfg.get("draft_tab_button", []):
                try:
                    tab = page.locator(sel).first
                    if tab.count() > 0 and tab.is_visible():
                        tab.click()
                        page.wait_for_timeout(2000)
                        break
                except Exception:
                    continue
            # 按草稿标题定位所在行并点击「编辑」
            title_text = draft.get("title", "")
            row = page.locator(f"tr:has-text('{title_text}')").first
            edit_btn, _ = self._find_first_visible(
                page, draft_cfg.get("draft_edit_button", []), timeout_ms=el_timeout, root=row
            )
            edit_btn.click()
            page.wait_for_timeout(1800)

        login_keywords = selectors.get("urls", {}).get("login_check_keywords", ["login", "passport"])
        if any(kw in page.url.lower() for kw in login_keywords):
            storage.save_session_state(False, "")
            raise RuntimeError("检测到登录态已失效，请先重新登录番茄作家专区。")

        # 确认编辑器已加载完成
        self._find_first_visible(page, editor_cfg.get("next_step_button", []), timeout_ms=el_timeout)
        self._verify_anti_mixup(page, book, selectors, stage_label="草稿定时发布前")

        return self._complete_publish_modal(
            page=page,
            book=book,
            chapter=draft,
            mode="scheduled",
            dry_run=dry_run,
            teaser_keywords=teaser_keywords,
            selectors=selectors,
        )

    # -------------------- 启动草稿箱批量定时发布 --------------------

    def start_draft_schedule_batch(
        self,
        book_id: str,
        drafts: List[Dict[str, Any]],
        dry_run: bool = True,
        min_delay: int = 5,
        max_delay: int = 15,
        teaser_keywords: str = "",
    ) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍配置")
        drafts = catalog.merge_drafts(drafts)
        if not drafts:
            raise ValueError("请至少勾选一篇草稿箱文章")
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("随机间隔范围无效")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("已有任务正在运行中，请先等待完成或点击停止。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先关闭登录浏览器窗口。")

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

                    for idx, dr in enumerate(drafts):
                        self._check_control()
                        ch_num = int(dr.get("chapter_num") or (idx + 1))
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
                            )
                            storage.record_chapter_result(
                                book_id=book_id,
                                chapter_num=ch_num,
                                title=title,
                                mode="scheduled",
                                status=result_status,
                                scheduled_at=scheduled_at,
                                message="草稿试跑通过" if result_status == "dry_run" else "草稿定时发布成功",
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
                        except TaskStoppedError:
                            raise
                        except Exception as ch_exc:
                            self.emit_log("ERROR", f"草稿《{title}》定时发布失败：{ch_exc}")
                            with self._lock:
                                self._status.completed += 1
                                self._status.failed += 1

                        if idx < len(drafts) - 1 and not dry_run:
                            wait_sec = random.uniform(min_delay, max_delay)
                            self.emit_log("INFO", f"下一篇草稿将在 {wait_sec:.1f} 秒后处理。")
                            self._sleep_with_control(wait_sec)

                    ctx.close()

                with self._lock:
                    if self._status.state not in ("stopped", "alarm", "error"):
                        self._status.state = "completed"
                self.emit_log(
                    "SUCCESS",
                    f"草稿箱定时发布结束：成功 {self._status.succeeded} 篇，失败 {self._status.failed} 篇。",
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

    def start_batch(
        self,
        book_id: str,
        chapters: List[Dict[str, Any]],
        mode: str,
        dry_run: bool = True,
        min_delay: int = 5,
        max_delay: int = 15,
        teaser_keywords: str = "",
    ) -> Dict[str, Any]:
        book = storage.get_book(book_id)
        if not book:
            raise ValueError("未找到指定书籍配置")
        if not chapters:
            raise ValueError("请至少勾选一个章节")
        if min_delay < 0 or max_delay < min_delay:
            raise ValueError("随机间隔范围无效，请确保 最小秒数 <= 最大秒数 且 >= 0")

        with self._lock:
            if self._worker_thread and self._worker_thread.is_alive():
                raise RuntimeError("已有任务正在运行中，请先等待完成或点击停止。")
            if self._login_thread and self._login_thread.is_alive():
                raise RuntimeError("请先完成登录或关闭登录浏览器窗口，再启动自动发布任务。")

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

                    for idx, ch in enumerate(chapters):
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
                            result_status = self._process_single_chapter(
                                page=page,
                                book=book,
                                chapter=ch,
                                mode=mode,
                                dry_run=dry_run,
                                teaser_keywords=teaser_keywords,
                                selectors=selectors,
                            )
                            storage.record_chapter_result(
                                book_id=book_id,
                                chapter_num=ch_num,
                                title=ch_title,
                                mode=mode,
                                status=result_status,
                                scheduled_at=scheduled_at,
                                message="试跑通过" if result_status == "dry_run" else "执行成功",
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

                        except EditorNavigationError as exc:
                            self.emit_log("ERROR", f"第 {ch_num} 章：{exc} 后续章节未执行，进度未改写。")
                            with self._lock:
                                self._status.state = "error"
                                self._status.alarm_message = str(exc)
                            break

                        except Exception as ch_exc:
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
                    if self._status.state not in ("stopped", "alarm", "error"):
                        self._status.state = "completed"
                if self._status.state == "completed":
                    self.emit_log("SUCCESS", f"批量任务结束：成功 {self._status.succeeded} 章，失败 {self._status.failed} 章。")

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
