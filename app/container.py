"""Dependency wiring. Adapters are injectable so tests (and future providers) can replace them."""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app

from .adapters.github_rest import GitHubRestReader
from .adapters.ollama import OllamaProvider
from .adapters.tls import build_ssl_context
from .config import Settings
from .ports.github import GitHubReader
from .ports.llm import LLMProvider
from .services.analysis_service import AnalysisService
from .services.health_service import HealthService
from .services.issue_service import IssueService
from .services.project_service import JsonProjectRegistry
from .services.proposal_store import InMemoryProposalStore, ProposalStore


@dataclass
class Services:
    settings: Settings
    github: GitHubReader
    llm: LLMProvider
    projects: JsonProjectRegistry
    issues: IssueService
    health: HealthService
    analysis: AnalysisService
    proposals: ProposalStore


def build_services(
    settings: Settings,
    *,
    github_reader: GitHubReader | None = None,
    llm_provider: LLMProvider | None = None,
) -> Services:
    github = github_reader or GitHubRestReader(
        token=settings.github_token,
        api_url=settings.github_api_url,
        timeout_s=settings.github_timeout_s,
        cache_ttl_s=settings.issue_cache_ttl_s,
        verify=build_ssl_context(settings.ca_bundle),
    )
    llm = llm_provider or OllamaProvider(
        base_url=settings.ollama_base_url,
        model=settings.ollama_model,
        timeout_s=settings.ollama_timeout_s,
        allow_remote=settings.ollama_allow_remote,
    )
    return Services(
        settings=settings,
        github=github,
        llm=llm,
        projects=JsonProjectRegistry(settings.projects_file),
        issues=IssueService(github),
        health=HealthService(github, llm),
        analysis=AnalysisService(github, llm, max_attempts=settings.llm_max_attempts),
        proposals=InMemoryProposalStore(),
    )


def services() -> Services:
    return current_app.extensions["factory"]
