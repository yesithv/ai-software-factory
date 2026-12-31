"""Jinja helpers: date formatting and small presentation utilities (English output only)."""

from __future__ import annotations

from datetime import datetime, timezone

from .domain.coding_agents import analysis_label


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


def filesize_text(size: int | None) -> str:
    if size is None:
        return "—"
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def diff_line_class(line: str) -> str:
    """CSS class of one line of a unified diff (the text itself is always escaped by Jinja)."""
    if line.startswith("diff --git "):
        return "diff-line diff-file"
    if line.startswith("@@"):
        return "diff-line diff-hunk"
    if line.startswith(("+++ ", "--- ")):
        return "diff-line diff-meta"
    if line.startswith("+"):
        return "diff-line diff-add"
    if line.startswith("-"):
        return "diff-line diff-del"
    return "diff-line"


def register_template_helpers(app) -> None:
    from .schemas.project_status import TOKEN_KIND_LABELS
    from .services.evidence import VALIDATION_FLAG_LABELS
    from .services.evidence_retrieval import SOURCE_LABELS

    app.add_template_filter(utc_text, "utc")
    app.add_template_filter(relative_time, "reltime")
    app.add_template_filter(duration_text, "duration")
    app.add_template_filter(filesize_text, "filesize")
    app.add_template_filter(diff_line_class, "diff_class")
    app.add_template_filter(candidate_state, "candidate_state")
    app.jinja_env.globals.update(
        RELATION_LABELS=RELATION_LABELS,
        CANDIDATE_SOURCE_LABELS=CANDIDATE_SOURCE_LABELS,
        EVIDENCE_STATUS=EVIDENCE_STATUS,
        SEARCHED_SOURCE_LABELS=SOURCE_LABELS,
        VALIDATION_FLAG_LABELS=VALIDATION_FLAG_LABELS,
        TOKEN_KIND_LABELS=TOKEN_KIND_LABELS,
        analysis_label=analysis_label,
    )


# Fixed labels: a candidate is never presented as confirmed (no "duplicate of", "fixed by" or "confirmed").
RELATION_LABELS = {
    "possible_duplicate": "Possible duplicate",
    "possibly_resolved_by": "Possibly resolved by",
    "related": "Related",
    "not_related": "Not related",
}
CANDIDATE_SOURCE_LABELS = {
    "closing_reference": "Closing reference",
    "timeline": "GitHub timeline",
    "body_mention": "Mentioned in the issue",
    "keyword_search": "Keyword search",
    "open_issue_list": "Open issue list",
}
EVIDENCE_STATUS = {
    "complete": ("Complete", "success"),
    "partial": ("Partial", "warning"),
    "failed": ("Failed", "danger"),
    "skipped": ("Skipped", "neutral"),
}


def candidate_state(candidate) -> str:
    """GitHub state of a candidate in plain English, exactly as GitHub reports it."""
    if candidate.kind == "pr":
        if candidate.merged_at is not None:
            return "Merged"
        return "Open" if candidate.state == "open" else "Closed without merging"
    if candidate.state == "open":
        return "Open"
    reason = (candidate.state_reason or "").replace("_", " ")
    return f"Closed as {reason}" if reason else "Closed"
