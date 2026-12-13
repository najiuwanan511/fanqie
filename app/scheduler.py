"""章号区间筛选与定时发布排期计算模块。"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Set


def parse_chapter_range_expr(expr: str) -> Set[int]:
    """解析章号区间表达式，例如 '1-10', '11-78', '1-5, 8, 12-15'。"""
    result: Set[int] = set()
    cleaned = expr.replace("，", ",").replace("～", "-").replace("~", "-").strip()
    if not cleaned:
        return result

    for token in cleaned.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            parts = [p.strip() for p in token.split("-", 1)]
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                start, end = int(parts[0]), int(parts[1])
                if start > end:
                    start, end = end, start
                result.update(range(start, end + 1))
            else:
                raise ValueError(f"无效的章号区间：{token}")
        elif token.isdigit():
            result.add(int(token))
        else:
            raise ValueError(f"无效的章号：{token}")
    return result


def parse_time_slots(raw_slots: List[str] | str) -> List[str]:
    """规范化并校验固定发布时间点列表，返回 ['00:01', '12:00'] 格式。"""
    if isinstance(raw_slots, str):
        items = re.split(r"[,，\s;；]+", raw_slots.strip())
    else:
        items = [str(s).strip() for s in raw_slots]

    valid_slots: List[str] = []
    for item in items:
        if not item:
            continue
        normalized = item.replace("：", ":")
        m = re.match(r"^(\d{1,2}):(\d{2})$", normalized)
        if not m:
            raise ValueError(f"时间格式不正确（应为 HH:MM，例如 00:01）：{item}")
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"时间超出范围：{item}")
        valid_slots.append(f"{hh:02d}:{mm:02d}")

    if not valid_slots:
        raise ValueError("请至少设置一个固定发布时间点（例如 00:01, 12:00）")
    return valid_slots


def generate_schedule_preview(
    chapters: List[Dict[str, Any]],
    start_date_str: str,
    chapters_per_day: int,
    time_slots: List[str] | str,
) -> List[Dict[str, Any]]:
    """
    为选中章节生成定时发布排期预览表。
    - 每日发布章数 chapters_per_day >= 1
    - 若时间点数量少于每日章数，则复用最后一个时间点并顺延或按模分配（提示清晰）
    """
    if chapters_per_day < 1:
        raise ValueError("每日发布章数必须大于等于 1")

    try:
        base_date = datetime.strptime(start_date_str.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("起始日期格式必须为 YYYY-MM-DD") from exc

    slots = parse_time_slots(time_slots)
    # 如果时间点数量不足每日发布章数，自动补齐（以最后一个时间点每次 +1 分钟或循环），保证不报错
    effective_slots: List[str] = []
    for i in range(chapters_per_day):
        if i < len(slots):
            effective_slots.append(slots[i])
        else:
            effective_slots.append(slots[-1])

    preview: List[Dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        day_offset = idx // chapters_per_day
        slot_idx = idx % chapters_per_day
        pub_date: date = base_date + timedelta(days=day_offset)
        pub_time = effective_slots[slot_idx]
        preview.append(
            {
                "chapter_num": ch["chapter_num"],
                "title": ch["title"],
                "word_count": ch.get("word_count", 0),
                "publish_date": pub_date.strftime("%Y-%m-%d"),
                "publish_time": pub_time,
                "scheduled_at": f"{pub_date.strftime('%Y-%m-%d')} {pub_time}",
            }
        )
    return preview
