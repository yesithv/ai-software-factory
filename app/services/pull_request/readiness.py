"""Pull request readiness (Slice 9): the App configuration, its private key file and what GitHub reports about the
App's installation. A check only uses GET requests (it never mints a token) and runs when the owner clicks Check,
when the preview opens and again on confirm; the last result is kept in memory for the Settings page."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ...config import PROJECT_ROOT, Settings, is_within
from ...domain.errors import FactoryError
from ...logging_setup import get_logger
from ...ports.github import GitHubWriter
from ...schemas.project import ProjectConfig
from ...schemas.pull_request import (EXPECTED_PERMISSIONS, REQUIRED_PERMISSIONS, AppInstallation,
                                     PullRequestReadiness, ReadinessItem)

log = get_logger("pull_request.readiness")

PERMISSION_LABELS = {"contents": "Contents", "pull_requests": "Pull requests", "metadata": "Metadata"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def key_path_problem(path: Path | None, *, factory_root: Path, workspaces_dir: Path) -> str | None:
    """Why the private key path cannot be used, or None. Only the path is inspected, never the file's content."""
    if path is None:
        return "FACTORY_GITHUB_APP_PRIVATE_KEY_PATH is not set."
    if not path.is_absolute():
        return "FACTORY_GITHUB_APP_PRIVATE_KEY_PATH must be an absolute path."
    if not path.is_file():
        return f"No private key file was found at {path}."
    if is_within(path, factory_root):
        return "The private key file must be outside the Factory repository."
    if is_within(path, workspaces_dir):
        return "The private key file must be outside FACTORY_WORKSPACES_DIR (where the coding agent works)."
    return None


def evaluate_installation(installation: AppInstallation, repository: str) -> list[ReadinessItem]:
    """Rules on what GitHub reports: Contents and Pull requests must be write; anything besides metadata, contents
    and pull requests is a warning, and so is an installation on all repositories."""
    items = [
        ReadinessItem("GitHub App", "ok", f"{installation.slug} (commits and pull requests by "
                                          f"{installation.bot_login})"),
        ReadinessItem("Installation", "ok", f"Installed on {repository} (installation {installation.installation_id})."),
    ]
    if installation.repository_selection == "all":
        items.append(ReadinessItem("Repository access", "warn", "The App is installed on all repositories of the "
                                   "account. Select only the managed repository in the App's installation settings."))
    else:
        items.append(ReadinessItem("Repository access", "ok",
                                   f"Only selected repositories ({installation.repository_selection})."))
    permissions = installation.permissions
    missing = [name for name in REQUIRED_PERMISSIONS if permissions.get(name) != "write"]
    for name in missing:
        level = permissions.get(name)
        items.append(ReadinessItem(f"{PERMISSION_LABELS[name]} permission", "fail",
                                   f"{PERMISSION_LABELS[name]} is {'Read-only' if level == 'read' else 'not granted'}; "
                                   "it must be Read and write."))
    if not missing:
        items.append(ReadinessItem("Permissions", "ok", "Contents and Pull requests: Read and write."))
    extra = sorted(name for name in permissions if name not in EXPECTED_PERMISSIONS)
    if extra:
        listed = ", ".join(f"{name} ({permissions[name]})" for name in extra)
        items.append(ReadinessItem("Extra permissions", "warn", f"The App also has {listed}. Remove them: the "
                                   "Factory needs only Contents and Pull requests (and the mandatory Metadata)."))
    return items


class PullRequestReadinessProbe:
    def __init__(self, writer: GitHubWriter, settings: Settings, *, factory_root: Path = PROJECT_ROOT,
                 clock: Callable[[], datetime] = _utcnow) -> None:
        self._writer = writer
        self._settings = settings
        self._factory_root = factory_root
        self._clock = clock
        self._last: dict[str, PullRequestReadiness] = {}
        self._lock = threading.Lock()

    def config_problem(self) -> str | None:
        """Problems found without any request to GitHub (shown on the run page)."""
        if not self._settings.github_app_client_id:
            return "FACTORY_GITHUB_APP_CLIENT_ID is not set."
        return key_path_problem(self._settings.github_app_private_key_path, factory_root=self._factory_root,
                                workspaces_dir=self._settings.workspaces_dir)

    def last(self, project: ProjectConfig) -> PullRequestReadiness | None:
        with self._lock:
            return self._last.get(project.slug)

    def check(self, project: ProjectConfig) -> PullRequestReadiness:
        settings = self._settings
        key = settings.github_app_private_key_path
        items: list[ReadinessItem] = []
        installation = None
        if settings.github_app_client_id:
            items.append(ReadinessItem("Client ID", "ok", settings.github_app_client_id))
        else:
            items.append(ReadinessItem("Client ID", "fail", "FACTORY_GITHUB_APP_CLIENT_ID is not set."))
        problem = key_path_problem(key, factory_root=self._factory_root, workspaces_dir=settings.workspaces_dir)
        items.append(ReadinessItem("Private key file", "fail" if problem else "ok",
                                   problem or f"Found at {key} (outside the Factory repository and the workspaces "
                                              "folder)."))
        if all(item.level == "ok" for item in items):
            try:
                installation = self._writer.discover(project.repository)
            except FactoryError as exc:
                log.warning("Pull request readiness: %s", exc.message, extra={"project": project.slug,
                                                                               "error_code": exc.code})
                items.append(ReadinessItem("GitHub App", "fail", exc.message))
            else:
                items += evaluate_installation(installation, project.repository)
        readiness = PullRequestReadiness(items=items, checked_at=self._clock(), installation=installation,
                                         key_path=str(key) if key else None)
        with self._lock:
            self._last[project.slug] = readiness
        return readiness
