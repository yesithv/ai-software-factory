"""Connectivity checks used by the Settings page and the Dashboard indicators."""

from __future__ import annotations

import threading
import time

from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..ports.llm import LLMHealth, LLMProvider
from ..schemas.issue import GitHubStatus
from ..schemas.project import ProjectConfig

log = get_logger("health")


class HealthService:
    def __init__(self, github: GitHubReader, llm: LLMProvider | None = None, *, llm_cache_ttl_s: float = 30.0) -> None:
        self._github = github
        self._llm = llm
        self._llm_cache_ttl_s = llm_cache_ttl_s
        self._llm_cache: tuple[float, LLMHealth] | None = None
        self._lock = threading.Lock()

    def check_github(self, project: ProjectConfig | None) -> GitHubStatus:
        return self._github.check_status(project.repository if project else None)

    def check_llm(self, *, force: bool = False) -> LLMHealth | None:
        """Ollama health, cached briefly so page loads do not query the model server every time."""
        if self._llm is None:
            return None
        with self._lock:
            if not force and self._llm_cache and time.monotonic() - self._llm_cache[0] < self._llm_cache_ttl_s:
                return self._llm_cache[1]
        try:
            health = self._llm.check_health()
        except Exception as exc:  # a health indicator must never break a page
            log.exception("LLM health check failed unexpectedly")
            health = LLMHealth(ok=False, provider=self._llm.provider_name, base_url="", model=self._llm.model,
                               error_code="LLM_UNAVAILABLE",
                               message=f"The model server check failed ({exc.__class__.__name__}).")
        with self._lock:
            self._llm_cache = (time.monotonic(), health)
        return health
