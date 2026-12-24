"""Project registry.

The registry is configuration data: any repository can be managed, Run For Win is only the first
entry of the seed file. No project-specific code paths exist in the Factory.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import ValidationError

from ..config import ConfigError
from ..schemas.project import ProjectConfig


def load_projects_file(path: Path) -> list[ProjectConfig]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid JSON: {exc}") from exc
    entries = data.get("projects", []) if isinstance(data, dict) else []
    projects: list[ProjectConfig] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        try:
            project = ProjectConfig.model_validate(entry)
        except ValidationError as exc:
            raise ConfigError(f"Project #{index + 1} in {path.name} is invalid: {exc.errors()[0]['msg']}") from exc
        if project.slug in seen:
            raise ConfigError(f"Duplicate project slug {project.slug!r} in {path.name}.")
        seen.add(project.slug)
        projects.append(project)
    return projects


class JsonProjectRegistry:
    """Read-only registry backed by projects.json."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._projects = load_projects_file(path)

    def list(self) -> list[ProjectConfig]:
        return list(self._projects)

    def get(self, slug: str | None) -> ProjectConfig | None:
        return next((p for p in self._projects if p.slug == slug), None)

    def default(self) -> ProjectConfig | None:
        return self._projects[0] if self._projects else None
