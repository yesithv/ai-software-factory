"""Development run contracts (Slice 8): agent attempts, project checks, changed files and the stored record."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ..domain.coding_agents import cost_text

CheckStatus = Literal["passed", "failed", "timeout", "error"]
AttemptStatus = Literal["completed", "failed", "timeout", "error"]
# "continued": a later feedback run took over this run's worktree (it owns it now).
WorkspaceState = Literal["none", "present", "continued", "discarded"]
MAX_FEEDBACK_CHARS = 2000

CHECK_STATUS_LABELS = {
    "passed": ("Passed", "success"),
    "failed": ("Failed", "danger"),
    "timeout": ("Timed out", "danger"),
    "error": ("Could not run", "danger"),
}
ATTEMPT_STATUS_LABELS = {
    "completed": ("Completed", "success"),
    "failed": ("Agent failed", "danger"),
    "timeout": ("Timed out", "danger"),
    "error": ("Could not start", "danger"),
}
FILE_STATUS_LABELS = {"A": "Added", "M": "Modified", "D": "Deleted", "R": "Renamed", "C": "Copied", "T": "Type changed"}


class CheckResult(BaseModel):
    name: str
    command: list[str]
    status: CheckStatus
    exit_code: int | None = None
    duration_ms: int = 0
    log: str  # path of the full log, relative to the run directory
    tail: str = ""  # last lines of the log, shown in the UI

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    @property
    def label(self) -> tuple[str, str]:
        return CHECK_STATUS_LABELS[self.status]


class AgentAttempt(BaseModel):
    number: int = Field(ge=1)
    status: AttemptStatus
    exit_code: int | None = None
    duration_ms: int = 0
    ai_credits: float | None = None  # GitHub Copilot CLI
    estimated_cost_usd: float | None = None  # Claude Code, estimated at API prices
    models: list[str] = Field(default_factory=list)
    started_at: datetime
    folder: str  # relative to the run directory, for example "attempt-1"
    retry_context: bool = False  # the prompt included the output of failed checks
    checks: list[CheckResult] = Field(default_factory=list)

    @property
    def cost_text(self) -> str | None:
        return cost_text(self.ai_credits, self.estimated_cost_usd)

    @property
    def label(self) -> tuple[str, str]:
        return ATTEMPT_STATUS_LABELS[self.status]


class ChangedFile(BaseModel):
    path: str
    status: str = "M"
    added: int | None = None  # None for binary files
    removed: int | None = None

    @property
    def status_label(self) -> str:
        return FILE_STATUS_LABELS.get(self.status[:1], self.status)


class DevelopmentRecord(BaseModel):
    run_id: int
    proposal_id: str
    approval_hash: str
    approval_comment_url: str | None = None
    base_branch: str
    base_sha: str | None = None
    branch: str | None = None
    worktree_path: str | None = None
    run_dir: str
    workspace_state: WorkspaceState = "none"
    cli_version: str | None = None
    requested_model: str | None = None
    models_used: list[str] = Field(default_factory=list)
    ai_credits: float | None = None  # GitHub Copilot CLI
    estimated_cost_usd: float | None = None  # Claude Code, estimated at API prices
    attempts: list[AgentAttempt] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    guard_failures: list[str] = Field(default_factory=list)
    changed_files: list[ChangedFile] = Field(default_factory=list)
    lines_added: int = 0
    lines_removed: int = 0
    diff_sha256: str | None = None
    agent_pid: int | None = None
    parent_run_id: int | None = None
    feedback: str | None = None
    feedback_round: int = 0
    created_at: datetime
    updated_at: datetime

    @property
    def cost_text(self) -> str | None:
        return cost_text(self.ai_credits, self.estimated_cost_usd)

    @property
    def has_workspace(self) -> bool:
        return self.workspace_state == "present"

    @property
    def is_feedback_round(self) -> bool:
        return self.parent_run_id is not None

    @property
    def checks_passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)

    @property
    def model_text(self) -> str:
        if self.models_used:
            return ", ".join(self.models_used)
        return self.requested_model or "CLI default"

    @property
    def total_agent_ms(self) -> int:
        return sum(attempt.duration_ms for attempt in self.attempts)
