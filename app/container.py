"""Dependency wiring. Adapters are injectable so tests (and future providers) can replace them."""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app

from .adapters.github_rest import GitHubRestReader
from .adapters.tls import build_ssl_context
from .config import Settings
from .ports.github import GitHubReader
from .services.health_service import HealthService
from .services.issue_service import IssueService
from .services.project_service import JsonProjectRegistry


@dataclass
class Services:
    settings: Settings
    github: GitHubReader
    projects: JsonProjectRegistry
    issues: IssueService
    health: HealthService


def build_services(settings: Settings, *, github_reader: GitHubReader | None = None) -> Services:
    github = github_reader or GitHubRestReader(
        token=settings.github_token,
        api_url=settings.github_api_url,
        timeout_s=settings.github_timeout_s,
        cache_ttl_s=settings.issue_cache_ttl_s,
        verify=build_ssl_context(settings.ca_bundle),
    )
    return Services(
        settings=settings,
        github=github,
        projects=JsonProjectRegistry(settings.projects_file),
        issues=IssueService(github),
        health=HealthService(github),
    )


def services() -> Services:
    return current_app.extensions["factory"]
