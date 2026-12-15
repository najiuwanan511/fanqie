"""本地持久化存储（全面兼容 PyInstaller .exe 打包）：
- 资源目录 RESOURCE_DIR：打包后指向 _MEIPASS（存放默认模板与前端静态文件）
- 运行目录 APP_DIR：打包后使用当前用户的本地应用数据目录（不写安装目录）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        local = os.environ.get("LOCALAPPDATA")
        return (Path(local) if local else Path.home() / "AppData" / "Local") / "FanqiePublisher"
    return Path(__file__).resolve().parent.parent


def get_resource_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS).resolve()
    return Path(__file__).resolve().parent.parent


APP_DIR = get_app_dir()
RESOURCE_DIR = get_resource_dir()

CONFIG_DIR = APP_DIR / "config"
DATA_DIR = APP_DIR / "data"
PROGRESS_DIR = DATA_DIR / "progress"
BROWSER_PROFILE_DIR = APP_DIR / "browser_profile"

BOOKS_FILE = DATA_DIR / "books.json"
SESSION_FILE = DATA_DIR / "session_state.json"
STORAGE_STATE_FILE = DATA_DIR / "browser_cookies.json"
SELECTORS_FILE = CONFIG_DIR / "selectors.json"
BUNDLED_SELECTORS_FILE = RESOURCE_DIR / "config" / "selectors.json"


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    if not SELECTORS_FILE.exists() and BUNDLED_SELECTORS_FILE.exists():
        shutil.copy2(BUNDLED_SELECTORS_FILE, SELECTORS_FILE)
    _refresh_stale_selectors()


SELECTORS_MARKER = CONFIG_DIR / ".selectors_bundled.sha256"


def _file_sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _refresh_stale_selectors() -> None:
    """Upgrade selectors.json when a new version ships new defaults.

    Unmodified copies of an older default are replaced silently. Files without a marker
    (installs before this fix) or with user edits are backed up first, then replaced, so
    old page locators can no longer survive an upgrade unnoticed.
    """
    try:
        if not (SELECTORS_FILE.exists() and BUNDLED_SELECTORS_FILE.exists()):
            return
        bundled = _file_sha(BUNDLED_SELECTORS_FILE)
        current = _file_sha(SELECTORS_FILE)
        recorded = SELECTORS_MARKER.read_text(encoding="utf-8").strip() if SELECTORS_MARKER.exists() else ""
        if recorded == bundled:
            return  # Already on this version's defaults (possibly with user edits since).
        if current != bundled:
            if current != recorded:
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                shutil.copy2(SELECTORS_FILE, SELECTORS_FILE.with_name(f"selectors.backup-{stamp}.json"))
            shutil.copy2(BUNDLED_SELECTORS_FILE, SELECTORS_FILE)
        SELECTORS_MARKER.write_text(bundled, encoding="utf-8")
    except OSError:
        pass


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp_path.replace(path)


def save_browser_state(state: Dict[str, Any]) -> None:
    _write_json(STORAGE_STATE_FILE, state)


# -------------------- 登录状态持久化 --------------------

def get_session_state() -> Dict[str, Any]:
    ensure_dirs()
    default = {
        "logged_in": False,
        "author_name": "",
        "updated_at": "",
    }
    data = _read_json(SESSION_FILE, default)
    return data if isinstance(data, dict) else default


def save_session_state(logged_in: bool, author_name: str = "") -> Dict[str, Any]:
    ensure_dirs()
    state = {
        "logged_in": bool(logged_in),
        "author_name": (author_name or "").strip(),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_json(SESSION_FILE, state)
    return state


# -------------------- 书籍管理 --------------------

def list_books() -> List[Dict[str, Any]]:
    ensure_dirs()
    books = _read_json(BOOKS_FILE, [])
    return books if isinstance(books, list) else []


def get_book(book_id: str) -> Optional[Dict[str, Any]]:
    for book in list_books():
        if book.get("id") == book_id:
            return book
    return None


def save_book(payload: Dict[str, Any]) -> Dict[str, Any]:
    ensure_dirs()
    books = list_books()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    book_id = (payload.get("id") or "").strip()

    book_data = {
        "id": book_id or f"book_{uuid.uuid4().hex[:8]}",
        "fanqie_book_id": (payload.get("fanqie_book_id") or "").strip(),
        "book_name": (payload.get("book_name") or "").strip(),
        "writer_url": (payload.get("writer_url") or "").strip(),
        "default_volume": (payload.get("default_volume") or "").strip(),
        "use_ai": bool(payload.get("use_ai", False)),
        "default_manuscript_path": (payload.get("default_manuscript_path") or "").strip(),
        "expected_last_chapter": (payload.get("expected_last_chapter") or "").strip(),
        "strict_last_chapter_check": bool(payload.get("strict_last_chapter_check", False)),
        "updated_at": now,
    }

    if not book_data["book_name"]:
        raise ValueError("书名不能为空")
    if not book_data["writer_url"]:
        raise ValueError("番茄作家后台章节管理/新建章节链接不能为空")

    replaced = False
    for idx, item in enumerate(books):
        if item.get("id") == book_data["id"]:
            book_data["created_at"] = item.get("created_at", now)
            if book_data["writer_url"] == item.get("writer_url") and book_data["fanqie_book_id"] == item.get("fanqie_book_id", ""):
                for key in ("published_count", "can_create_chapter"):
                    if key in item:
                        book_data[key] = item[key]
            books[idx] = book_data
            replaced = True
            break

    if not replaced:
        book_data["created_at"] = now
        books.append(book_data)

    _write_json(BOOKS_FILE, books)
    return book_data


def _site_book_id(book: Dict[str, Any]) -> str:
    bid = str(book.get("fanqie_book_id") or "").strip()
    if bid:
        return bid
    match = re.search(r"/main/writer/(?:chapter-manage|publish|book-info|volume-manage)/(\d{6,})(?:[/?#]|$)", str(book.get("writer_url") or ""))
    return match.group(1) if match else ""


def upsert_synced_books(synced_items: List[Dict[str, Any]], *, refresh_catalog: bool = False) -> Dict[str, Any]:
    """将从番茄作家后台抓取到的书籍合并到本地配置，不覆盖用户已填写的稿件路径/分卷/AI设置。"""
    ensure_dirs()
    books = list_books()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    updated = 0
    seen = set()

    for item in synced_items:
        name = (item.get("book_name") or "").strip()
        url = (item.get("writer_url") or "").strip()
        fq_id = str(item.get("fanqie_book_id") or "").strip()
        if not name or not url:
            continue

        existing = next((b for b in books if fq_id and _site_book_id(b) == fq_id), None)
        if existing is None:
            matches = [b for b in books if b.get("book_name") == name and not _site_book_id(b)]
            existing = matches[0] if len(matches) == 1 else None

        if existing:
            existing["book_name"] = name
            existing["writer_url"] = url
            if fq_id:
                existing["fanqie_book_id"] = fq_id
            existing["updated_at"] = now
            updated += 1
        else:
            existing = {
                    "id": f"book_{fq_id}" if fq_id else f"book_{uuid.uuid4().hex[:8]}",
                    "fanqie_book_id": fq_id,
                    "book_name": name,
                    "writer_url": url,
                    "default_volume": "",
                    "use_ai": False,
                    "default_manuscript_path": "",
                    "expected_last_chapter": "",
                    "strict_last_chapter_check": False,
                    "created_at": now,
                    "updated_at": now,
            }
            books.append(existing)
            added += 1
        for key in ("published_count", "can_create_chapter"):
            if key in item:
                existing[key] = item[key]
        seen.add(existing["id"])

    if refresh_catalog:
        for book in books:
            if book["id"] not in seen:
                book["can_create_chapter"] = None
                book["published_count"] = None

    _write_json(BOOKS_FILE, books)
    return {"added": added, "updated": updated, "total": len(books)}


def delete_book(book_id: str) -> bool:
    ensure_dirs()
    books = list_books()
    new_books = [b for b in books if b.get("id") != book_id]
    if len(new_books) == len(books):
        return False
    _write_json(BOOKS_FILE, new_books)
    return True


# -------------------- 独立发布进度 --------------------

def _progress_path(book_id: str) -> Path:
    safe_id = "".join(ch for ch in book_id if ch.isalnum() or ch in ("_", "-"))
    return PROGRESS_DIR / f"{safe_id}.json"


def get_book_progress(book_id: str) -> Dict[str, Any]:
    ensure_dirs()
    default = {
        "book_id": book_id,
        "last_submitted_chapter": None,
        "records": {},
    }
    data = _read_json(_progress_path(book_id), default)
    if not isinstance(data, dict):
        return default
    data.setdefault("book_id", book_id)
    data.setdefault("last_submitted_chapter", None)
    data.setdefault("records", {})
    return data


def record_chapter_result(
    book_id: str,
    chapter_num: int,
    title: str,
    mode: str,
    status: str,
    scheduled_at: str = "",
    message: str = "",
    *, advance_last: bool = True,
) -> Dict[str, Any]:
    ensure_dirs()
    progress = get_book_progress(book_id)
    key = str(chapter_num)
    progress["records"][key] = {
        "chapter_num": chapter_num,
        "title": title,
        "mode": mode,
        "status": status,
        "scheduled_at": scheduled_at,
        "message": message,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    if advance_last and status in ("success", "in_review"):
        prev = progress.get("last_submitted_chapter")
        if prev is None or chapter_num >= int(prev):
            progress["last_submitted_chapter"] = chapter_num
    _write_json(_progress_path(book_id), progress)
    return progress


def clear_book_progress(book_id: str, chapter_nums: Optional[List[int]] = None) -> Dict[str, Any]:
    ensure_dirs()
    progress = get_book_progress(book_id)
    if chapter_nums is None:
        progress["records"] = {}
        progress["last_submitted_chapter"] = None
    else:
        for num in chapter_nums:
            progress["records"].pop(str(num), None)
    _write_json(_progress_path(book_id), progress)
    return progress


# -------------------- 选择器配置 --------------------

def get_selectors() -> Dict[str, Any]:
    ensure_dirs()
    saved = _read_json(SELECTORS_FILE, {})
    defaults = _read_json(BUNDLED_SELECTORS_FILE, {})
    # 原用户自定义优先；旧配置也补充当前版本的三栏定位。
    for field in ("chapter_number_input", "chapter_title_input", "content_editor"):
        editor = saved.setdefault("editor", {})
        if isinstance(editor, dict) and isinstance(editor.get(field, []), list):
            editor[field] = list(dict.fromkeys(editor.get(field, []) + defaults.get("editor", {}).get(field, [])))
    return saved


def save_selectors(data: Dict[str, Any]) -> Dict[str, Any]:
    ensure_dirs()
    if not isinstance(data, dict):
        raise ValueError("选择器配置必须是 JSON 对象")
    _write_json(SELECTORS_FILE, data)
    return data
