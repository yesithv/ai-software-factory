"""Project configuration contract shared by the seed file, the UI forms and persistence."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config import HARD_MAX_BATCH_SIZE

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
    max_batch_size: int = Field(default=5, ge=1, le=HARD_MAX_BATCH_SIZE)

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

    @property
    def repository_url(self) -> str:
        return f"https://github.com/{self.repository}"
