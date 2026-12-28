"""Project registry stored in SQLite. Seeded once from projects.json; editable from the Projects page."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..domain.errors import InputError
from ..logging_setup import get_logger
from ..schemas.project import ProjectConfig
from .database import Database
from .models import ProjectRow

log = get_logger("projects")

_FIELDS = ("slug", "name", "repository", "dev_branch", "stable_branch", "stack", "description",
           "github_project_url", "dev_site_url", "stable_site_url", "max_batch_size", "project_status_field",
           "project_approval_type_field", "project_approval_decision_field")


class ProjectConflict(InputError):
    """A project with the same slug or repository already exists."""

    def __init__(self, message: str, *, field: str) -> None:
        super().__init__(message)
        self.field = field


def _to_config(row: ProjectRow) -> ProjectConfig:
    return ProjectConfig.model_validate({name: getattr(row, name) for name in _FIELDS})


def project_id_for(session: Session, slug: str) -> int:
    project_id = session.scalar(select(ProjectRow.id).where(ProjectRow.slug == slug))
    if project_id is None:
        raise InputError(f"The project {slug!r} does not exist.")
    return project_id


class SqlProjectRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def list(self) -> list[ProjectConfig]:
        with self._db.session() as session:
            rows = session.scalars(select(ProjectRow).order_by(ProjectRow.created_at, ProjectRow.id)).all()
            return [_to_config(row) for row in rows]

    def get(self, slug: str | None) -> ProjectConfig | None:
        if not slug:
            return None
        with self._db.session() as session:
            row = session.scalar(select(ProjectRow).where(ProjectRow.slug == slug))
            return _to_config(row) if row else None

    def default(self) -> ProjectConfig | None:
        with self._db.session() as session:
            row = session.scalar(select(ProjectRow).order_by(ProjectRow.created_at, ProjectRow.id).limit(1))
            return _to_config(row) if row else None

    def branches_for(self, repository: str) -> tuple[str, str] | None:
        """The (development, stable) branches of the project that manages this repository, if one does. The GitHub
        App writer only opens pull requests between these branches (Slice 10)."""
        with self._db.session() as session:
            row = session.scalar(select(ProjectRow).where(func.lower(ProjectRow.repository) ==
                                                          (repository or "").lower()))
            return (row.dev_branch, row.stable_branch) if row else None

    def count(self) -> int:
        with self._db.session() as session:
            return session.scalar(select(func.count(ProjectRow.id))) or 0

    def create(self, project: ProjectConfig) -> ProjectConfig:
        with self._db.session() as session:
            self._check_conflicts(session, project, current_slug=None)
            session.add(ProjectRow(**project.model_dump(include=set(_FIELDS))))
        log.info("Project %s added (%s)", project.slug, project.repository, extra={"project": project.slug})
        return project

    def update(self, slug: str, project: ProjectConfig) -> ProjectConfig:
        if project.slug != slug:
            raise InputError("The project slug cannot be changed.")
        with self._db.session() as session:
            row = session.scalar(select(ProjectRow).where(ProjectRow.slug == slug))
            if row is None:
                raise InputError(f"The project {slug!r} does not exist.")
            self._check_conflicts(session, project, current_slug=slug)
            for name in _FIELDS:
                setattr(row, name, getattr(project, name))
        log.info("Project %s updated", slug, extra={"project": slug})
        return project

    def seed(self, projects: list[ProjectConfig]) -> int:
        """Insert the seed projects only when the registry is empty (first start)."""
        if not projects or self.count():
            return 0
        for project in projects:
            self.create(project)
        return len(projects)

    @staticmethod
    def _check_conflicts(session: Session, project: ProjectConfig, *, current_slug: str | None) -> None:
        if current_slug is None and session.scalar(select(ProjectRow.id).where(ProjectRow.slug == project.slug)):
            raise ProjectConflict("Another project already uses this slug. Choose a different one.", field="slug")
        owner = session.scalar(
            select(ProjectRow).where(func.lower(ProjectRow.repository) == project.repository.lower())
        )
        if owner is not None and owner.slug != current_slug:
            raise ProjectConflict(f"This repository is already registered as the project {owner.name}.",
                                  field="repository")
