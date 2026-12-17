"""FastAPI 本地 Web 服务（Windows 单文件 .exe 专用版）：可视化控制界面、草稿箱定时发布、自动登录识别与一键获取书籍。"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import parser, scheduler, storage, txt_import
from .automator import automator
from .maintenance import MaintenanceGate

STATIC_DIR = storage.RESOURCE_DIR / "app" / "static"

from .version import VERSION

app = FastAPI(title="番茄小说多书可视化自动发布工具（Windows版）", version=VERSION)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
update_gate = MaintenanceGate()


@app.middleware("http")
async def protect_update_shutdown(request, call_next):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return await call_next(request)
    with update_gate.mutation() as allowed:
        if not allowed:
            return JSONResponse({"detail": "正在准备安装更新，未开始该操作。"}, status_code=503)
        return await call_next(request)


class BookPayload(BaseModel):
    id: Optional[str] = None
    fanqie_book_id: str = ""
    book_name: str
    writer_url: str
    default_volume: str = ""
    use_ai: bool = False
    default_manuscript_path: str = ""
    expected_last_chapter: str = ""
    strict_last_chapter_check: bool = False


class ParsePathRequest(BaseModel):
    path: str


class PickPathRequest(BaseModel):
    kind: str = Field(default="folder", pattern="^(file|folder)$")


class RangeFilterRequest(BaseModel):
    expr: str


class SchedulePreviewRequest(BaseModel):
    chapters: List[Dict[str, Any]]
    start_date: str
    chapters_per_day: int = Field(default=2, ge=1, le=50)
    time_slots: str = "00:01, 12:00"


class RunBatchRequest(BaseModel):
    book_id: str
    chapters: List[Dict[str, Any]]
    mode: str = Field(default="draft", pattern="^(draft|publish_now|scheduled)$")
    dry_run: bool = True
    min_delay: int = Field(default=5, ge=0, le=300)
    max_delay: int = Field(default=15, ge=0, le=600)
    teaser_keywords: str = ""
    allow_full_check: bool = Field(default=False, strict=True)
    allow_typo_continue: bool = Field(default=False, strict=True)


class RunDraftScheduleRequest(BaseModel):
    book_id: str
    drafts: List[Dict[str, Any]]
    dry_run: bool = True
    min_delay: int = Field(default=5, ge=0, le=300)
    max_delay: int = Field(default=15, ge=0, le=600)
    teaser_keywords: str = ""
    allow_full_check: bool = Field(default=False, strict=True)
    allow_typo_continue: bool = Field(default=False, strict=True)


class OpenLoginRequest(BaseModel):
    url: Optional[str] = None


class ClearProgressRequest(BaseModel):
    chapter_nums: Optional[List[int]] = None


@app.get("/api/health")
def api_health() -> Dict[str, Any]:
    return {"ok": True}


class DisplaySettings(BaseModel):
    model_config = {"extra": "forbid"}
    accent: Literal["tomato", "jade", "blue"] = "tomato"
    density: Literal["normal", "compact"] = "normal"
    start: Literal["workspace", "drafts", "books"] = "workspace"
    log_size: Literal[12, 14, 16] = 14
    follow_logs: bool = Field(default=True, strict=True)


_display_lock = threading.Lock()


@app.get("/api/display-settings")
def display_settings():
    with _display_lock:
        try:
            saved = storage._read_json(storage.DATA_DIR / "display.json", {})
            settings = DisplaySettings.model_validate(saved)
        except (ValueError, OSError):
            settings = DisplaySettings()
    return {"settings": settings.model_dump(), "version": VERSION}


@app.post("/api/display-settings")
def save_display_settings(settings: DisplaySettings):
    with _display_lock:
        storage._write_json(storage.DATA_DIR / "display.json", settings.model_dump())
    return {"settings": settings.model_dump()}


@app.get("/api/session")
def api_session() -> Dict[str, Any]:
    return storage.get_session_state()


@app.post("/api/system/shutdown")
def api_shutdown() -> Dict[str, Any]:
    desktop_shutdown = getattr(app.state, "desktop_shutdown", None)
    if desktop_shutdown is not None:
        timer = threading.Timer(0.25, desktop_shutdown)
        timer.daemon = True
        timer.start()
        return {"ok": True}

    def _exit_later() -> None:
        time.sleep(0.3)
        os._exit(0)

    threading.Thread(target=_exit_later, daemon=True).start()
    return {"ok": True}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.post("/api/system/pick-path")
def api_pick_path(req: PickPathRequest) -> Dict[str, Any]:
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        if req.kind == "file":
            selected = filedialog.askopenfilename(
                title="选择合并 .txt 稿件文件",
                filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")],
            )
        else:
            selected = filedialog.askdirectory(title="选择按章 .txt 所在文件夹")
        root.destroy()
        return {"path": selected or ""}
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"无法打开系统文件选择框，请手动粘贴路径：{exc}",
        ) from exc


@app.get("/api/books")
def api_list_books() -> Dict[str, Any]:
    books = storage.list_books()
    enriched = []
    for b in books:
        prog = storage.get_book_progress(b["id"])
        enriched.append(
            {
                **b,
                "published_count": b.get("published_count"),
                "can_create_chapter": b.get("can_create_chapter"),
                "last_submitted_chapter": prog.get("last_submitted_chapter"),
            }
        )
    return {"books": enriched}


@app.post("/api/books/sync")
def api_sync_books() -> Dict[str, Any]:
    try:
        return automator.sync_books_async()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/books/{book_id}/drafts/fetch")
def api_fetch_drafts(book_id: str) -> Dict[str, Any]:
    try:
        return automator.fetch_drafts_async(book_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/books/{book_id}/drafts")
def api_get_drafts(book_id: str) -> Dict[str, Any]:
    return {"drafts": automator.get_cached_drafts(book_id)}


@app.post("/api/books")
def api_save_book(payload: BookPayload) -> Dict[str, Any]:
    try:
        saved = storage.save_book(payload.model_dump())
        return {"book": saved}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/books/{book_id}")
def api_delete_book(book_id: str) -> Dict[str, Any]:
    ok = storage.delete_book(book_id)
    if not ok:
        raise HTTPException(status_code=404, detail="书籍不存在")
    return {"ok": True}


@app.get("/api/books/{book_id}/progress")
def api_get_progress(book_id: str) -> Dict[str, Any]:
    return storage.get_book_progress(book_id)


@app.post("/api/books/{book_id}/progress/clear")
def api_clear_progress(book_id: str, req: ClearProgressRequest) -> Dict[str, Any]:
    return storage.clear_book_progress(book_id, req.chapter_nums)


@app.post("/api/manuscript/parse-path")
def api_parse_path(req: ParsePathRequest) -> Dict[str, Any]:
    try:
        chapters = parser.parse_manuscript_path(req.path)
        return {
            "count": len(chapters),
            "chapters": [c.to_dict() for c in chapters],
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class TxtChapter(BaseModel):
    model_config = {"extra": "forbid"}
    chapter_num: int = Field(strict=True, ge=1, le=999999)
    title: str = Field(max_length=200)
    content: str


class TxtDraftRequest(BaseModel):
    model_config = {"extra": "forbid"}
    book_id: str
    book_name: str
    fanqie_book_id: str
    chapters: List[TxtChapter] = Field(min_length=1, max_length=txt_import.MAX_CHAPTERS)


class DeleteTarget(BaseModel):
    draft_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    chapter_num: int | None
    word_count: int = Field(ge=0)


class DeleteDraftsRequest(BaseModel):
    book_id: str
    fanqie_book_id: str = Field(pattern=r"^[0-9]+$")
    book_name: str
    drafts: List[DeleteTarget] = Field(min_length=1, max_length=100)
    confirmed: bool = Field(strict=True)


@app.post("/api/drafts/delete")
def delete_drafts(req: DeleteDraftsRequest):
    try:
        if not req.confirmed:
            raise ValueError("请先确认要删除的官网草稿。")
        return automator.start_draft_delete(req.book_id, req.fanqie_book_id, req.book_name,
                                            [d.model_dump() for d in req.drafts])
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/drafts/preview-txt")
async def preview_txt(files: List[UploadFile] = File(...)):
    result = []
    left = txt_import.MAX_BYTES
    try:
        if not files or len(files) > txt_import.MAX_CHAPTERS:
            raise ValueError("请选择 1 至 500 个 TXT 文件。")
        for file in files:
            raw = await file.read(left + 1)
            left -= len(raw)
            if left < 0:
                raise ValueError("文件合计超过 20 MB，请分批导入。")
            result.extend(txt_import.preview_file(file.filename, raw))
            if len(result) > txt_import.MAX_CHAPTERS:
                raise ValueError("每次最多导入 500 章，请分批导入。")
        return {"chapters": sorted(result, key=lambda c: c["chapter_num"] or 1000000)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/drafts/import-txt")
def import_txt(req: TxtDraftRequest):
    try:
        chapters = [c.model_dump() for c in req.chapters]
        txt_import.validate(chapters)
        return automator.start_batch(
            book_id=req.book_id, chapters=sorted(chapters, key=lambda c: c["chapter_num"]),
            mode="draft", dry_run=False, import_target=(req.fanqie_book_id, req.book_name))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/manuscript/upload")
async def api_upload_manuscript(files: List[UploadFile] = File(...)) -> Dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="请至少选择一个 .txt 文件")

    chapters: List[parser.ChapterItem] = []
    for idx, f in enumerate(files, start=1):
        filename = f.filename or f"chapter_{idx}.txt"
        if not filename.lower().endswith(".txt"):
            continue
        raw = await f.read()
        text = parser.read_text_auto_encoding(raw)
        if len(files) == 1:
            multi = parser.parse_merged_text(text, source_name=filename)
            if multi:
                chapters.extend(multi)
            else:
                chapters.append(parser.parse_single_chapter_text(text, filename, fallback_index=1))
        else:
            multi = parser.parse_merged_text(text, source_name=filename)
            if len(multi) > 1:
                chapters.extend(multi)
            else:
                chapters.append(parser.parse_single_chapter_text(text, filename, fallback_index=idx))

    if not chapters:
        raise HTTPException(status_code=400, detail="未能从上传文件中解析出有效章节，请确认为 .txt 格式。")

    chapters.sort(key=lambda c: (c.chapter_num, c.source_name))
    return {
        "count": len(chapters),
        "chapters": [c.to_dict() for c in chapters],
    }


@app.post("/api/chapters/parse-range")
def api_parse_range(req: RangeFilterRequest) -> Dict[str, Any]:
    try:
        nums = sorted(scheduler.parse_chapter_range_expr(req.expr))
        return {"chapter_nums": nums}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/schedule/preview")
def api_schedule_preview(req: SchedulePreviewRequest) -> Dict[str, Any]:
    try:
        preview = scheduler.generate_schedule_preview(
            chapters=req.chapters,
            start_date_str=req.start_date,
            chapters_per_day=req.chapters_per_day,
            time_slots=req.time_slots,
        )
        return {"schedule": preview}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/browser/login")
def api_open_login(req: OpenLoginRequest) -> Dict[str, Any]:
    try:
        return automator.open_login_browser(req.url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class VerifyPublishedRequest(BaseModel):
    model_config = {"extra": "forbid"}
    book_id: str
    fanqie_book_id: str = Field(pattern=r"^[0-9]+$")
    book_name: str = Field(min_length=1)
    chapter_num: int = Field(strict=True, ge=1, le=999999)
    title: str = Field(min_length=1, max_length=200)


@app.post("/api/chapters/verify-published")
def verify_published(req: VerifyPublishedRequest):
    try:
        return automator.reconcile_published(**req.model_dump())
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/start")
def api_start_task(req: RunBatchRequest) -> Dict[str, Any]:
    try:
        return automator.start_batch(
            book_id=req.book_id,
            chapters=req.chapters,
            mode=req.mode,
            dry_run=req.dry_run,
            min_delay=req.min_delay,
            max_delay=req.max_delay,
            teaser_keywords=req.teaser_keywords,
            allow_full_check=req.allow_full_check,
            allow_typo_continue=req.allow_typo_continue,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/start-draft-schedule")
def api_start_draft_schedule(req: RunDraftScheduleRequest) -> Dict[str, Any]:
    try:
        return automator.start_draft_schedule_batch(
            book_id=req.book_id,
            drafts=req.drafts,
            dry_run=req.dry_run,
            min_delay=req.min_delay,
            max_delay=req.max_delay,
            teaser_keywords=req.teaser_keywords,
            allow_full_check=req.allow_full_check,
            allow_typo_continue=req.allow_typo_continue,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/tasks/pause")
def api_pause_task() -> Dict[str, Any]:
    automator.pause()
    return automator.get_status()


@app.post("/api/tasks/resume")
def api_resume_task() -> Dict[str, Any]:
    automator.resume()
    return automator.get_status()


@app.post("/api/tasks/stop")
def api_stop_task() -> Dict[str, Any]:
    automator.stop()
    return automator.get_status()


@app.get("/api/tasks/status")
def api_task_status(after_seq: int = 0) -> Dict[str, Any]:
    return {
        "status": automator.get_status(),
        "logs": automator.get_logs(after_seq=after_seq),
    }


@app.get("/api/selectors")
def api_get_selectors() -> Dict[str, Any]:
    return {"selectors": storage.get_selectors()}


@app.put("/api/selectors")
def api_save_selectors(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        saved = storage.save_selectors(payload)
        return {"selectors": saved}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
