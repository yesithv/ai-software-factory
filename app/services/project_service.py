"""Project seed file and project form helpers.

Projects are configuration data: any repository can be managed, Run For Win is only the first
entry of the seed file. No project-specific code paths exist in the Factory. The seed file is read
once, when the database has no projects; afterwards projects are managed on the Projects page.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from pydantic import ValidationError

from ..config import HARD_MAX_BATCH_SIZE, ConfigError
from ..schemas.project import ProjectConfig

FORM_FIELDS = ("name", "slug", "repository", "dev_branch", "stable_branch", "stack", "description",
               "github_project_url", "dev_site_url", "stable_site_url", "max_batch_size")
# GitHub Project single-select field names (edited in Settings).
BOARD_FIELDS = ("project_status_field", "project_approval_type_field", "project_approval_decision_field")

_GENERIC_FIELD_MESSAGES = {
    "name": "Enter a project name of up to 80 characters.",
    "description": "Keep the description under 500 characters.",
    "max_batch_size": f"Enter a whole number between 1 and {HARD_MAX_BATCH_SIZE}.",
}


def slugify(value: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:50].strip("-")


def form_errors(exc: ValidationError) -> dict[str, str]:
    """English, field-level messages for the project form."""
    errors: dict[str, str] = {}
    for error in exc.errors():
        field = str(error["loc"][0]) if error.get("loc") else "form"
        if field in errors:
            continue
        if error.get("type") == "value_error":
            errors[field] = str(error["msg"]).removeprefix("Value error, ")
        else:
            errors[field] = _GENERIC_FIELD_MESSAGES.get(field, "Enter a valid value.")
    return errors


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
