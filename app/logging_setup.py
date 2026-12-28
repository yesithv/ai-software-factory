"""Logging setup: readable console output, JSON-lines file log and secret redaction."""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

CONTEXT_FIELDS = ("run_id", "project", "issue", "provider", "model", "stage", "candidates", "duration_ms",
                  "error_class", "error_code")

_TOKEN_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*-----[\s\S]*?(?:-----END [A-Z ]*-----|\Z)"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"ghs_[A-Za-z0-9_]*"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+"),  # JSON Web Tokens (App JWTs)
    re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9_\-.]{20,}"),
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/]{16,}={0,2}"),
]

_secrets: set[str] = set()
_secrets_lock = threading.Lock()  # tokens are added and removed at runtime while other threads log


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        with _secrets_lock:
            _secrets.add(value)


def forget_secret(value: str | None) -> None:
    """Drop a short-lived secret (for example an installation token) once it is no longer used."""
    if value:
        with _secrets_lock:
            _secrets.discard(value)


def redact(text: str) -> str:
    with _secrets_lock:
        secrets = tuple(_secrets)
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


class RedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed log call
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        for name in CONTEXT_FIELDS:
            value = getattr(record, name, None)
            if isinstance(value, str):
                setattr(record, name, redact(value))
        return True


class ConsoleFormatter(logging.Formatter):
    def formatException(self, exc_info) -> str:
        return redact(super().formatException(exc_info))

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        ctx = " ".join(
            f"{name}={getattr(record, name)}" for name in CONTEXT_FIELDS if getattr(record, name, None) is not None
        )
        return f"{base} [{ctx}]" if ctx else base


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in CONTEXT_FIELDS:
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = value
        if record.exc_info:
            payload["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str, log_dir: Path | None, *, console: bool = True) -> None:
    logger = logging.getLogger("factory")
    logger.setLevel(level)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    redaction = RedactionFilter()

    if console:
        stream = sys.stderr
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):  # pragma: no cover - non-reconfigurable stream
                pass
        handler = logging.StreamHandler(stream)
        handler.setFormatter(ConsoleFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        handler.addFilter(redaction)
        logger.addHandler(handler)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(log_dir / "factory.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        file_handler.setFormatter(JsonFormatter())
        file_handler.addFilter(redaction)
        logger.addHandler(file_handler)

    if not logger.handlers:
        logger.addHandler(logging.NullHandler())


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"factory.{name}")
