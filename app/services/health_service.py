"""Connectivity checks used by the Settings page and the Dashboard indicators."""

from __future__ import annotations

from ..ports.github import GitHubReader
from ..schemas.issue import GitHubStatus
from ..schemas.project import ProjectConfig


class HealthService:
    def __init__(self, github: GitHubReader) -> None:
        self._github = github

    def check_github(self, project: ProjectConfig | None) -> GitHubStatus:
        return self._github.check_status(project.repository if project else None)
