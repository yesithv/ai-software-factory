"""Issue retrieval and filtering for a managed project (read-only)."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..schemas.issue import IssueListResult, IssueSnapshot
from ..schemas.project import ProjectConfig

log = get_logger("issues")


@dataclass
class IssueListView:
    result: IssueListResult | None
    issues: list[IssueSnapshot] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    error: FactoryError | None = None
    query: str = ""
    label: str = ""

    @property
    def total(self) -> int:
        return len(self.result.issues) if self.result else 0


class IssueService:
    def __init__(self, github: GitHubReader) -> None:
        self._github = github

    def list_issues(
        self, project: ProjectConfig, *, force_refresh: bool = False, query: str = "", label: str = ""
    ) -> IssueListView:
        query = (query or "").strip()[:200]
        label = (label or "").strip()[:100]
        try:
            result = self._github.list_open_issues(project.repository, force_refresh=force_refresh)
        except FactoryError as exc:
            log.warning("Could not list issues: %s", exc.message, extra={"project": project.slug, "error_code": exc.code})
            return IssueListView(result=None, error=exc, query=query, label=label)

        labels = sorted({name for issue in result.issues for name in issue.labels}, key=str.lower)
        issues = [issue for issue in result.issues if _matches(issue, query, label)]
        return IssueListView(result=result, issues=issues, labels=labels, query=query, label=label)

    def get_issue(self, project: ProjectConfig, number: int) -> IssueSnapshot:
        return self._github.get_issue(project.repository, number)


def _matches(issue: IssueSnapshot, query: str, label: str) -> bool:
    if label and label not in issue.labels:
        return False
    if not query:
        return True
    needle = query.lower().lstrip("#")
    return needle == str(issue.number) or needle in issue.title.lower() or needle in issue.body.lower()
