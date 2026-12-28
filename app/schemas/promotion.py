"""Promotion contracts (Slice 10): what the development branch has that the stable branch does not (GET compare),
the Issues a promotion pull request may close and the stored record of a `promotion` run."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel, Field

from .pull_request import PR_STATE_LABELS, CheckRun, PullRequestState


class CompareCommit(BaseModel):
    sha: str
    message: str = ""
    author: str | None = None

    @property
    def short_sha(self) -> str:
        return self.sha[:7]

    @property
    def first_line(self) -> str:
        return (self.message or "").strip().splitlines()[0].strip() if (self.message or "").strip() else ""


class CompareResult(BaseModel):
    """GET /repos/{owner}/{repo}/compare/{base}...{head}: `ahead_by` commits are on head only, `behind_by` on base
    only. GitHub lists at most 250 commits, oldest first; `total_commits` counts all of them."""

    base: str
    head: str
    status: str = "unknown"
    ahead_by: int = 0
    behind_by: int = 0
    total_commits: int = 0
    commits: list[CompareCommit] = Field(default_factory=list)
    url: str | None = None

    @property
    def complete(self) -> bool:
        return len(self.commits) >= self.total_commits


@dataclass(frozen=True)
class PromotionIssue:
    """An Issue the promotion lists. `source` is `factory` (a Factory pull request merged into the development
    branch whose change is among the promotion's commits, ticked by default), `factory-elsewhere` (such a pull
    request whose commits are not in the promotion, never ticked by default), `reference` (`(#N)` or `Refs #N` in a
    commit) or `keyword` (a closing keyword in a commit message: GitHub closes it when the promotion is merged,
    whatever the owner ticks)."""

    number: int
    title: str
    url: str
    source: str
    state: str = "open"

    @property
    def default_ticked(self) -> bool:
        return self.source == "factory"


ISSUE_STATE_LABELS = {"closed": ("Closed", "success"), "open": ("Still open", "warning")}


class PromotionRecord(BaseModel):
    run_id: int
    dev_branch: str
    stable_branch: str
    head_sha: str
    ahead_by: int = 0
    behind_by: int = 0
    title: str
    closing_issues: list[int] = Field(default_factory=list)
    keyword_issues: list[int] = Field(default_factory=list)
    referenced_issues: list[int] = Field(default_factory=list)
    issue_titles: dict[str, str] = Field(default_factory=dict)
    issue_states: dict[str, str] = Field(default_factory=dict)
    bot_login: str | None = None
    result: str = "pending"
    number: int | None = None
    url: str | None = None
    state: PullRequestState | None = None
    merged_at: datetime | None = None
    pr_head_sha: str | None = None
    check_runs: list[CheckRun] = Field(default_factory=list)
    dev_branch_exists: bool | None = None
    status_checked_at: datetime | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @property
    def is_recorded(self) -> bool:
        return self.number is not None

    @property
    def state_label(self) -> tuple[str, str]:
        return PR_STATE_LABELS.get(self.state or "open", ("Open", "info"))

    def issue_title(self, number: int) -> str:
        return self.issue_titles.get(str(number), "")

    def issue_state_label(self, number: int) -> tuple[str, str] | None:
        state = self.issue_states.get(str(number))
        return ISSUE_STATE_LABELS.get(state) if state else None
