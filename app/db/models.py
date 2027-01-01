"""Database tables.

- projects: managed repositories (configuration, seeded once from projects.json).
- issue_snapshots: the exact issue text each analysis or Evidence Check was based on (traceability).
- proposals: AI analysis proposals. `analysis_status` (current/superseded) is independent from
  `approval_status` (always "pending"; approvals happen in GitHub).
- runs: execution history. `state` follows app.domain.states; at most one active run per issue and kind, and at
  most one active development run across the Factory.
- development_runs: details of each development run (Slice 8): approval hash, workspace, agent attempts, checks,
  guards and the SHA-256 of the resulting diff.
- pull_requests: the branch and pull request a `pull_request` run published for one development run (Slice 9), with
  the last status read from GitHub. At most one pull request is recorded per development run.
- promotions: the pull request from the development branch to the stable branch a `promotion` run opened or recorded
  (Slice 10), the Issues it closes and the last status read from GitHub.
- evidence_checks / evidence_candidates: immutable Evidence Check records (a re-run inserts a new record);
  SQLite triggers reject any UPDATE or DELETE.
- approval_decisions: append-only log of the approval commands the Factory verified in Issue comments (Slice 7).
  The latest record per comment counts; the proposals' `approval_status` column stays "pending" and the verified
  state is derived from this log. SQLite triggers reject any UPDATE or DELETE.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (DDL, JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text,
                        event, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Stores naive UTC in SQLite and always returns timezone-aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect):
        return value.replace(tzinfo=timezone.utc) if value is not None else None


class Base(DeclarativeBase):
    pass


# Active (queued or in-progress) run states, as used by the partial unique indexes on `runs`.
ACTIVE_RUN_CONDITION = ("state IN ('queued', 'running', 'preparing_workspace', 'agent_running', "
                        "'checks_running')")


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True)
    name: Mapped[str] = mapped_column(String(80))
    repository: Mapped[str] = mapped_column(String(140))
    dev_branch: Mapped[str] = mapped_column(String(100))
    stable_branch: Mapped[str] = mapped_column(String(100))
    stack: Mapped[str] = mapped_column(String(30))
    description: Mapped[str] = mapped_column(Text, default="")
    github_project_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    max_batch_size: Mapped[int] = mapped_column(Integer)
    project_status_field: Mapped[str] = mapped_column(String(100), default="Status", server_default="Status")
    project_approval_type_field: Mapped[str] = mapped_column(String(100), default="Approval Type",
                                                             server_default="Approval Type")
    project_approval_decision_field: Mapped[str] = mapped_column(String(100), default="Approval Decision",
                                                                 server_default="Approval Decision")
    # Slice 9 (schema v6): the dev site shown after a pull request is merged into the development branch.
    dev_site_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Slice 10 (schema v7): the production site shown after a promotion is merged into the stable branch.
    stable_site_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (Index("ux_projects_repository", text("lower(repository)"), unique=True),)


class IssueSnapshotRow(Base):
    __tablename__ = "issue_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    issue_number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str] = mapped_column(Text, default="")
    body_hash: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(20))
    labels: Mapped[list] = mapped_column(JSON, default=list)
    author: Mapped[str | None] = mapped_column(String(100), nullable=True)
    url: Mapped[str] = mapped_column(String(300))
    source_id: Mapped[str] = mapped_column(String(100))
    gh_created_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    gh_updated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    retrieved_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ProposalRow(Base):
    __tablename__ = "proposals"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    issue_number: Mapped[int] = mapped_column(Integer)
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("issue_snapshots.id"), nullable=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    analysis_status: Mapped[str] = mapped_column(String(20), default="current")
    approval_status: Mapped[str] = mapped_column(String(20), default="pending")
    content_hash: Mapped[str] = mapped_column(String(64))
    issue_body_hash: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(40))
    classification: Mapped[str] = mapped_column(String(20))
    recommendation: Mapped[str] = mapped_column(String(40))
    confidence: Mapped[str] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    payload: Mapped[str] = mapped_column(Text)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_proposals_issue", "project_id", "issue_number", "created_at"),
        Index(
            "ux_proposals_current_per_issue",
            "project_id",
            "issue_number",
            unique=True,
            sqlite_where=text("analysis_status = 'current'"),
        ),
    )


class RunRow(Base):
    __tablename__ = "runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    issue_number: Mapped[int] = mapped_column(Integer)
    issue_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str] = mapped_column(String(30), default="issue_analysis")
    trigger: Mapped[str] = mapped_column(String(20), default="manual")
    batch_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    state: Mapped[str] = mapped_column(String(20), index=True)
    provider: Mapped[str] = mapped_column(String(40))
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(40))
    queued_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    progress: Mapped[str | None] = mapped_column(String(200), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposal_id: Mapped[str | None] = mapped_column(ForeignKey("proposals.id"), nullable=True)
    warnings_count: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        Index("ix_runs_issue", "project_id", "issue_number", "queued_at"),
        Index(
            "ux_runs_one_active_per_issue",
            "project_id",
            "issue_number",
            "kind",
            unique=True,
            sqlite_where=text(ACTIVE_RUN_CONDITION),
        ),
        # At most one development run at a time across the whole Factory (Slice 8).
        Index(
            "ux_runs_one_active_development",
            "kind",
            unique=True,
            sqlite_where=text(f"kind = 'development' AND {ACTIVE_RUN_CONDITION}"),
        ),
    )


class DevelopmentRunRow(Base):
    """Details of a `development` run (1:1 with runs). Updated while the run progresses; never deleted."""

    __tablename__ = "development_runs"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("proposals.id"))
    approval_hash: Mapped[str] = mapped_column(String(64))
    approval_comment_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    base_branch: Mapped[str] = mapped_column(String(100))
    base_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    branch: Mapped[str | None] = mapped_column(String(200), nullable=True)
    worktree_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_dir: Mapped[str] = mapped_column(Text)
    workspace_state: Mapped[str] = mapped_column(String(20), default="none")
    cli_version: Mapped[str | None] = mapped_column(String(60), nullable=True)
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    models_used: Mapped[list] = mapped_column(JSON, default=list)
    ai_credits: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # schema v8 (Claude Code)
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    checks: Mapped[list] = mapped_column(JSON, default=list)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    guard_failures: Mapped[list] = mapped_column(JSON, default=list)
    changed_files: Mapped[list] = mapped_column(JSON, default=list)
    lines_added: Mapped[int] = mapped_column(Integer, default=0)
    lines_removed: Mapped[int] = mapped_column(Integer, default=0)
    diff_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    agent_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Feedback rounds (schema v5): a run that continues an earlier run's worktree with the owner's feedback.
    parent_run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"), nullable=True)
    feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    feedback_round: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class PullRequestRow(Base):
    """A `pull_request` run (1:1 with runs, Slice 9): the branch pushed and the pull request opened with the GitHub
    App for one development run. At most one pull request is recorded per development run."""

    __tablename__ = "pull_requests"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    development_run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    approval_hash: Mapped[str] = mapped_column(String(64))
    branch: Mapped[str] = mapped_column(String(200))
    base_branch: Mapped[str] = mapped_column(String(100))
    base_sha: Mapped[str] = mapped_column(String(64))
    diff_sha256: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(Text)
    bot_login: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # "opened" (by this run), "existing" (found on GitHub and recorded), "failed".
    result: Mapped[str] = mapped_column(String(20), default="pending")
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pushed: Mapped[bool] = mapped_column(Boolean, default=False)
    state: Mapped[str | None] = mapped_column(String(20), nullable=True)  # open / closed / merged
    merged_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    check_runs: Mapped[list] = mapped_column(JSON, default=list)
    status_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (
        Index("ux_pull_requests_one_per_development", "development_run_id", unique=True,
              sqlite_where=text("number IS NOT NULL")),
    )


class PromotionRow(Base):
    """A `promotion` run (1:1 with runs, Slice 10): the pull request from the development branch to the stable
    branch opened with the GitHub App (or found on GitHub and recorded), the Issues it closes and its last status."""

    __tablename__ = "promotions"

    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    dev_branch: Mapped[str] = mapped_column(String(100))
    stable_branch: Mapped[str] = mapped_column(String(100))
    # The development branch's head SHA shown in the preview and confirmed when the pull request was opened.
    head_sha: Mapped[str] = mapped_column(String(64))
    ahead_by: Mapped[int] = mapped_column(Integer, default=0)
    behind_by: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(Text)
    closing_issues: Mapped[list] = mapped_column(JSON, default=list)      # ticked by the owner: `Closes #N`
    keyword_issues: Mapped[list] = mapped_column(JSON, default=list)      # closed by commit message keywords
    referenced_issues: Mapped[list] = mapped_column(JSON, default=list)   # not ticked: `Refs #N`
    issue_titles: Mapped[dict] = mapped_column(JSON, default=dict)
    issue_states: Mapped[dict] = mapped_column(JSON, default=dict)        # read on Refresh status
    bot_login: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # "opened" (by this run), "existing" (found on GitHub and recorded), "failed".
    result: Mapped[str] = mapped_column(String(20), default="pending")
    number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    state: Mapped[str | None] = mapped_column(String(20), nullable=True)  # open / closed / merged
    merged_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    pr_head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    check_runs: Mapped[list] = mapped_column(JSON, default=list)
    dev_branch_exists: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    __table_args__ = (Index("ix_promotions_number", "number"),)


class EvidenceCheckRow(Base):
    __tablename__ = "evidence_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"), index=True)
    issue_number: Mapped[int] = mapped_column(Integer)
    issue_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("issue_snapshots.id"), nullable=True)
    proposal_id: Mapped[str | None] = mapped_column(ForeignKey("proposals.id"), nullable=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"), nullable=True, index=True)
    prompt_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    terms: Mapped[list] = mapped_column(JSON, default=list)
    queries: Mapped[list] = mapped_column(JSON, default=list)
    sources_searched: Mapped[list] = mapped_column(JSON, default=list)
    messages: Mapped[list] = mapped_column(JSON, default=list)
    note: Mapped[str] = mapped_column(Text, default="")
    uncertainty: Mapped[str | None] = mapped_column(String(10), nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime] = mapped_column(UTCDateTime)
    retrieval_ms: Mapped[int] = mapped_column(Integer, default=0)
    assessment_ms: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    dropped_for_context: Mapped[int] = mapped_column(Integer, default=0)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_model_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    __table_args__ = (Index("ix_evidence_checks_issue", "project_id", "issue_number", "created_at"),)


class EvidenceCandidateRow(Base):
    __tablename__ = "evidence_candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    evidence_check_id: Mapped[int] = mapped_column(ForeignKey("evidence_checks.id"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    number: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10))
    title: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(20))
    state_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    merged_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    url: Mapped[str] = mapped_column(String(300))
    labels: Mapped[list] = mapped_column(JSON, default=list)
    excerpt: Mapped[str] = mapped_column(Text, default="")
    sources: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    sent_to_model: Mapped[bool] = mapped_column(Boolean, default=False)
    relation: Mapped[str | None] = mapped_column(String(30), nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    quote_from_target: Mapped[str] = mapped_column(Text, default="")
    quote_from_candidate: Mapped[str] = mapped_column(Text, default="")
    validation_flags: Mapped[list] = mapped_column(JSON, default=list)
    retrieved_at: Mapped[datetime] = mapped_column(UTCDateTime)


class StageModelRow(Base):
    """The provider and model chosen in Settings for a stage (`analysis` or `development`)."""

    __tablename__ = "stage_models"

    stage: Mapped[str] = mapped_column(String(20), primary_key=True)
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ApprovalDecisionRow(Base):
    __tablename__ = "approval_decisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id"))
    issue_number: Mapped[int] = mapped_column(Integer)
    proposal_id: Mapped[str | None] = mapped_column(ForeignKey("proposals.id"), nullable=True)
    proposal_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_hash: Mapped[str] = mapped_column(String(64))
    decision: Mapped[str] = mapped_column(String(20))
    note: Mapped[str] = mapped_column(Text, default="")
    actor_login: Mapped[str | None] = mapped_column(String(100), nullable=True)
    actor_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    comment_id: Mapped[int] = mapped_column(BigInteger)
    comment_url: Mapped[str] = mapped_column(String(300))
    comment_created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    verified_at: Mapped[datetime] = mapped_column(UTCDateTime)
    result: Mapped[str] = mapped_column(String(10))
    reason: Mapped[str | None] = mapped_column(String(30), nullable=True)

    __table_args__ = (Index("ix_approval_decisions_comment", "project_id", "issue_number", "comment_id"),)


IMMUTABLE_TABLES = ("evidence_checks", "evidence_candidates", "approval_decisions")


def immutability_triggers(table: str) -> list[DDL]:
    return [
        DDL(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{table} records are immutable'); END")
        for action in ("UPDATE", "DELETE")
    ]


for _table in (EvidenceCheckRow.__table__, EvidenceCandidateRow.__table__, ApprovalDecisionRow.__table__):
    for _ddl in immutability_triggers(_table.name):
        event.listen(_table, "after_create", _ddl)
