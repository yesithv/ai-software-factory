"""Shared helpers for route handlers."""

from __future__ import annotations

from urllib.parse import urlparse

from flask import g, session

from ..container import services
from ..schemas.project import ProjectConfig

ACTIVE_PROJECT_KEY = "project_slug"


def active_project() -> ProjectConfig | None:
    if "active_project" not in g:
        registry = services().projects
        g.active_project = registry.get(session.get(ACTIVE_PROJECT_KEY)) or registry.default()
    return g.active_project


def safe_next_url(candidate: str | None, fallback: str) -> str:
    """Only allow local, relative redirect targets."""
    if not candidate:
        return fallback
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc or not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    return candidate
