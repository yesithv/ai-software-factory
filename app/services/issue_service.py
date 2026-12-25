"""Issue retrieval and filtering for a managed project (read-only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ..ports.github import GitHubReader
from ..schemas.analysis import AnalysisProposal
from ..schemas.evidence import EvidenceCheck
from ..schemas.issue import IssueListResult, IssueSnapshot
from ..schemas.project import ProjectConfig

if TYPE_CHECKING:
    from ..db.runs import RunRecord

log = get_logger("issues")


@dataclass(frozen=True)
class IssueRow:
    """An open issue together with its latest AI proposal, Evidence Check and any analysis in progress."""

    issue: IssueSnapshot
    proposal: AnalysisProposal | None = None
    active_run: RunRecord | None = None
    evidence: EvidenceCheck | None = None

    @property
    def outdated(self) -> bool:
        return bool(self.proposal and self.proposal.is_outdated_for(self.issue.body_hash))

    @property
    def needs_analysis(self) -> bool:
        """True when the issue was never analyzed or changed after its current analysis."""
        return self.proposal is None or self.outdated

    @property
    def analysis_key(self) -> str:
        if self.active_run is not None:
            return "active"
        return "pending" if self.needs_analysis else "analyzed"

    def matches_evidence(self, key: str) -> bool:
        if self.evidence is None:
            return False
        if key == "duplicates":
            return self.evidence.has_possible_duplicates
        if key == "resolved":
            return self.evidence.has_possible_resolution
        return self.evidence.has_candidates


def build_rows(issues: list[IssueSnapshot], proposals: dict[int, AnalysisProposal],
               active_runs: dict[int, RunRecord],
               evidence: dict[int, EvidenceCheck] | None = None) -> list[IssueRow]:
    evidence = evidence or {}
    return [IssueRow(issue, proposals.get(issue.number), active_runs.get(issue.number), evidence.get(issue.number))
            for issue in issues]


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
