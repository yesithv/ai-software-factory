"""Project configuration contract shared by the seed file, the UI forms and persistence."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import HARD_MAX_BATCH_SIZE
from .project_status import (
    DEFAULT_APPROVAL_DECISION_FIELD,
    DEFAULT_APPROVAL_TYPE_FIELD,
    DEFAULT_STATUS_FIELD,
    ProjectBoard,
    parse_project_url,
)

REPOSITORY_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
STACK_RE = re.compile(r"^[a-z0-9_+.-]{1,30}$")


def validate_repository(value: str) -> str:
    value = (value or "").strip()
    if not REPOSITORY_RE.match(value) or value.split("/", 1)[1] in {".", ".."}:
        raise ValueError("Use the format owner/repository, for example octocat/hello-world.")
    return value


def validate_branch(value: str) -> str:
    value = (value or "").strip()
    invalid = (
        not BRANCH_RE.match(value)
        or value.startswith(("/", "-", "."))
        or value.endswith(("/", ".", ".lock"))
        or ".." in value
        or "//" in value
    )
    if invalid:
        raise ValueError("Enter a valid Git branch name, for example dev or main.")
    return value


class ProjectConfig(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    slug: str
    name: str = Field(min_length=1, max_length=80)
    repository: str
    dev_branch: str = "dev"
    stable_branch: str = "main"
    stack: str = "generic"
    description: str = Field(default="", max_length=500)
    github_project_url: str | None = None
    # Shown after a pull request is merged into the development branch, for example a GitHub Pages /dev/ site.
    dev_site_url: str | None = None
    # Shown after a promotion is merged into the stable branch (the production site).
    stable_site_url: str | None = None
    max_batch_size: int = Field(default=5, ge=1, le=HARD_MAX_BATCH_SIZE)
    # Single-select fields read from the GitHub Project (owner and number come from github_project_url).
    project_status_field: str = Field(default=DEFAULT_STATUS_FIELD, min_length=1, max_length=100)
    project_approval_type_field: str = Field(default=DEFAULT_APPROVAL_TYPE_FIELD, min_length=1, max_length=100)
    project_approval_decision_field: str = Field(default=DEFAULT_APPROVAL_DECISION_FIELD, min_length=1,
                                                 max_length=100)

    @field_validator("project_status_field", "project_approval_type_field", "project_approval_decision_field")
    @classmethod
    def _field_name(cls, value: str) -> str:
        if any(ord(ch) < 32 for ch in value):
            raise ValueError("Use the field name exactly as it appears in the GitHub Project.")
        return value

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not SLUG_RE.match(value or ""):
            raise ValueError("Use lowercase letters, numbers and hyphens only (for example run-for-win).")
        return value

    @field_validator("repository")
    @classmethod
    def _repository(cls, value: str) -> str:
        return validate_repository(value)

    @field_validator("dev_branch", "stable_branch")
    @classmethod
    def _branch(cls, value: str) -> str:
        return validate_branch(value)

    @field_validator("stack")
    @classmethod
    def _stack(cls, value: str) -> str:
        value = (value or "generic").lower()
        if not STACK_RE.match(value):
            raise ValueError("Use a short identifier such as flutter, python-flask or spring-boot.")
        return value

    @field_validator("github_project_url")
    @classmethod
    def _project_url(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        parsed = urlparse(value)
        if parsed.scheme != "https" or parsed.hostname != "github.com":
            raise ValueError("Enter an https://github.com/... URL for the GitHub Project, or leave it empty.")
        return value

    @field_validator("dev_site_url", "stable_site_url")
    @classmethod
    def _site_url(cls, value: str | None, info) -> str | None:
        if value is None or value == "":
            return None
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or len(value) > 300:
            site = "dev" if info.field_name == "dev_site_url" else "production"
            raise ValueError(f"Enter an https:// URL of up to 300 characters for the {site} site, or leave it empty.")
        return value

    @property
    def actions_url(self) -> str:
        return f"https://github.com/{self.repository}/actions"

    @property
    def repository_url(self) -> str:
        return f"https://github.com/{self.repository}"

    @property
    def board(self) -> ProjectBoard | None:
        """The GitHub Project to read status from, when github_project_url points to a Project."""
        parsed = parse_project_url(self.github_project_url)
        if parsed is None:
            return None
        owner_type, login, number = parsed
        return ProjectBoard(owner_type=owner_type, owner_login=login, number=number,
                            status_field=self.project_status_field,
                            approval_type_field=self.project_approval_type_field,
                            approval_decision_field=self.project_approval_decision_field)
