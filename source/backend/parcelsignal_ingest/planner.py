"""Ingestion job planning helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from uuid import uuid4

from .models import IngestionTask


@dataclass(frozen=True)
class DateWindow:
    start: date
    end: date

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError("window end must be after start")


def month_start(value: date) -> date:
    return value.replace(day=1)


def add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, 1)


def split_monthly_windows(start: date, end: date) -> list[DateWindow]:
    """Split a half-open date range into month-aligned half-open windows."""

    if end <= start:
        raise ValueError("end must be after start")

    windows: list[DateWindow] = []
    cursor = start
    while cursor < end:
        next_month = add_months(month_start(cursor), 1)
        window_end = min(next_month, end)
        windows.append(DateWindow(start=cursor, end=window_end))
        cursor = window_end
    return windows


def historical_backfill_windows(today: date, years: int = 10) -> list[DateWindow]:
    """Plan a target historical backfill as monthly chunks."""

    if years <= 0:
        raise ValueError("years must be positive")
    start = month_start(date(today.year - years, today.month, 1))
    end = add_months(month_start(today), 1)
    return split_monthly_windows(start, end)


def monthly_update_window(today: date, overlap_days: int = 7) -> DateWindow:
    """Return a current-month update window with a small overlap for late records."""

    if overlap_days < 0:
        raise ValueError("overlap_days must be non-negative")
    start = month_start(today) - timedelta(days=overlap_days)
    end = today + timedelta(days=1)
    return DateWindow(start=start, end=end)


def build_tasks(
    source_ids: tuple[str, ...],
    windows: list[DateWindow],
    mode: str,
) -> tuple[IngestionTask, ...]:
    """Create placeholder task records for source/window pairs."""

    if mode not in {"backfill", "monthly"}:
        raise ValueError("mode must be backfill or monthly")
    tasks: list[IngestionTask] = []
    for source_id in source_ids:
        for window in windows:
            tasks.append(
                IngestionTask(
                    task_id=f"{mode}-{source_id}-{window.start:%Y%m}-{uuid4().hex[:8]}",
                    source_id=source_id,
                    window_start=window.start,
                    window_end=window.end,
                    mode=mode,  # type: ignore[arg-type]
                )
            )
    return tuple(tasks)
