"""Jinja helpers: date formatting and small presentation utilities (English output only)."""

from __future__ import annotations

from datetime import datetime, timezone


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def utc_text(value: datetime | None) -> str:
    if value is None:
        return "—"
    return _as_utc(value).strftime("%Y-%m-%d %H:%M UTC")


def relative_time(value: datetime | None, now: datetime | None = None) -> str:
    if value is None:
        return "never"
    now = now or datetime.now(timezone.utc)
    seconds = int((now - _as_utc(value)).total_seconds())
    future = seconds < 0
    seconds = abs(seconds)
    if seconds < 45:
        return "just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            amount = round(seconds / size)
            text = f"{amount} {unit}{'s' if amount != 1 else ''}"
            return f"in {text}" if future else f"{text} ago"
    return "just now"


def duration_text(milliseconds: int | float | None) -> str:
    if milliseconds is None:
        return "—"
    seconds = milliseconds / 1000
    if seconds < 1:
        return f"{int(milliseconds)} ms"
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} min {rest} s"


def register_template_helpers(app) -> None:
    app.add_template_filter(utc_text, "utc")
    app.add_template_filter(relative_time, "reltime")
    app.add_template_filter(duration_text, "duration")
