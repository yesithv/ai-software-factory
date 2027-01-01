"""Connectivity checks used by the Settings page and the Dashboard indicators."""

from __future__ import annotations

import threading
import time

from ..domain.coding_agents import CLAUDE, COPILOT
from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..ports.llm import LLMHealth, LLMProvider
from ..schemas.issue import GitHubStatus
from ..schemas.project import ProjectConfig
from .stage_models import StageModels

log = get_logger("health")


class HealthService:
    def __init__(self, github: GitHubReader, models: StageModels | None = None, *,
                 llm_cache_ttl_s: float = 30.0, cli_cache_ttl_s: float = 300.0) -> None:
        self._github = github
        self._models = models
        self._llm_cache_ttl_s = llm_cache_ttl_s
        self._cli_cache_ttl_s = cli_cache_ttl_s  # checking a CLI starts processes
        self._llm_cache: tuple[float, LLMHealth, tuple[str, str]] | None = None
        self._lock = threading.Lock()

    def check_github(self, project: ProjectConfig | None) -> GitHubStatus:
        return self._github.check_status(project.repository if project else None)

    def check_llm(self, *, force: bool = False) -> LLMHealth | None:
        """Health of the analysis model, cached briefly so page loads do not check it every time."""
        if self._models is None:
            return None
        llm = self._models.llm()
        key = (llm.provider_name, llm.model)
        is_cli = llm.provider_name in (CLAUDE.provider, COPILOT.provider)
        ttl = self._cli_cache_ttl_s if is_cli else self._llm_cache_ttl_s
        with self._lock:
            cached = self._llm_cache
            if not force and cached and cached[2] == key and time.monotonic() - cached[0] < ttl:
                return cached[1]
        health = self._probe(llm)
        with self._lock:
            self._llm_cache = (time.monotonic(), health, key)
        return health

    def check_ollama(self) -> LLMHealth | None:
        """Ollama itself, also when the analysis uses another provider."""
        return self._probe(self._models.ollama()) if self._models else None

    def _probe(self, llm: LLMProvider) -> LLMHealth:
        try:
            return llm.check_health()
        except Exception as exc:  # a health indicator must never break a page
            log.exception("LLM health check failed unexpectedly")
            return LLMHealth(ok=False, provider=llm.provider_name, base_url="", model=llm.model,
                             error_code="LLM_UNAVAILABLE",
                             message=f"The model check failed ({exc.__class__.__name__}).")
