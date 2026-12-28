"""Promotion of the development branch to the stable branch (Slice 10): one pull request `dev` → `main` opened by the
GitHub App's bot after the owner's confirm click. The owner reviews, approves and merges it on GitHub (a merge into the
default branch closes the ticked Issues); the Factory never merges, approves, closes or touches either branch.

Preconditions, checked when the preview opens and again on confirm (GitHub is only read):
- pull request readiness passes (App configuration, key file, installation and permissions);
- no development or pull request run of the project is queued or running;
- no open pull request from the development branch to the stable branch exists; one found on GitHub is recorded and
  shown instead (idempotent);
- the development branch is ahead of the stable branch (GET compare);
- on confirm, the development branch's head SHA still equals the one shown in the preview.

The single write: mint an installation token with Pull requests (write) only, then POST one pull request.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Callable, Iterator

from ...adapters.github_app import PROMOTION_TOKEN_PERMISSIONS
from ...config import Settings
from ...db.promotions import SqlPromotionStore
from ...db.pull_requests import SqlPullRequestStore
from ...db.runs import DuplicateRunError, RunRecord, RunRepository
from ...domain.errors import FactoryError, GitHubError, PullRequestError, WriteNotAllowed
from ...domain.states import ACTIVE_STATES, KIND_DEVELOPMENT, KIND_PROMOTION, KIND_PULL_REQUEST
from ...logging_setup import forget_secret, get_logger, redact
from ...ports.github import GitHubWriter, PromotionReader
from ...schemas.project import ProjectConfig
from ...schemas.promotion import CompareCommit, CompareResult, PromotionIssue, PromotionRecord
from ...schemas.pull_request import AppInstallation, PullRequestInfo
from ..pull_request.readiness import PullRequestReadinessProbe
from .content import (PromotionContent, PromotionInputs, build_promotion_content, closing_references,
                      referenced_issues)

log = get_logger("promotion")

PROMPT_VERSION = "promotion/v1"
PROMOTION_ISSUE_NUMBER = 0  # promotion runs are not tied to one Issue
MAX_CANDIDATES = 20
MAX_KEYWORD_LOOKUPS = 20
LOCK_MARGIN_S = 30.0
DEV_MOVED = "{dev} moved since the preview. Prepare the promotion again."


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _local_today() -> date:
    """The owner's local date: the Factory runs on the owner's PC."""
    return datetime.now().astimezone().date()


def refused(message: str) -> PullRequestError:
    return PullRequestError(message, code="PROMOTION_REFUSED")


@dataclass
class PromotionOverview:
    """What the project page's "Promotion to main" card shows (one GET compare, the rest from the database)."""

    project: ProjectConfig
    compare: CompareResult | None = None
    error: FactoryError | None = None
    latest: PromotionRecord | None = None
    blocker: str | None = None

    @property
    def can_prepare(self) -> bool:
        return self.blocker is None


@dataclass
class PromotionPlan:
    """Everything the preview shows and the confirm step sends."""

    project: ProjectConfig
    head_sha: str = ""
    compare: CompareResult | None = None
    installation: AppInstallation | None = None
    candidates: list[PromotionIssue] = field(default_factory=list)
    keyword_issues: list[PromotionIssue] = field(default_factory=list)
    ticked: list[int] = field(default_factory=list)
    content: PromotionContent | None = None
    existing: PromotionRecord | None = None
    warnings: list[str] = field(default_factory=list)

    def is_ticked(self, number: int) -> bool:
        return number in self.ticked


@dataclass(frozen=True)
class PromotionResult:
    record: PromotionRecord
    created: bool
    warnings: list[str] = field(default_factory=list)


class PromotionService:
    def __init__(self, *, settings: Settings, runs: RunRepository, store: SqlPromotionStore,
                 pull_request_store: SqlPullRequestStore, github: PromotionReader, writer: GitHubWriter,
                 readiness: PullRequestReadinessProbe, clock: Callable[[], datetime] = _utcnow,
                 today: Callable[[], date] = _local_today) -> None:
        self._settings = settings
        self._runs = runs
        self._store = store
        self._pull_requests = pull_request_store
        self._github = github
        self._writer = writer
        self._readiness = readiness
        self._clock = clock
        self._today = today
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    # ------------------------------------------------------------------ the project page card

    def latest(self, project: ProjectConfig) -> PromotionRecord | None:
        return self._store.latest(project.slug)

    def get(self, run_id: int) -> PromotionRecord | None:
        return self._store.get(run_id)

    def local_blocker(self, project: ProjectConfig) -> str | None:
        """Why Prepare promotion is disabled, from checks without a request to GitHub."""
        active = self._active_run(project)
        if active is not None:
            what = {KIND_DEVELOPMENT: "Development run", KIND_PULL_REQUEST: "Pull request run",
                    KIND_PROMOTION: "Promotion run"}[active.kind]
            return f"{what} #{active.id} of this project is in progress. Prepare the promotion when it has finished."
        recorded = self._store.open_for(project.slug)
        if recorded is not None:
            return (f"Promotion pull request #{recorded.number} is open. Review and merge it on GitHub, then click "
                    "Refresh status.")
        config = self._readiness.config_problem()
        if config:
            return f"The GitHub App is not configured: {config} See Settings → Pull request readiness."
        last = self._readiness.last(project)
        if last is not None and not last.ok:
            return f"Pull request readiness failed: {last.reason} See Settings → Pull request readiness."
        return None

    def overview(self, project: ProjectConfig) -> PromotionOverview:
        overview = PromotionOverview(project=project, latest=self._store.latest(project.slug))
        try:
            overview.compare = self._github.compare(project.repository, project.stable_branch, project.dev_branch)
        except FactoryError as exc:
            overview.error = exc
        overview.blocker = self.local_blocker(project)
        if overview.blocker is None:
            if overview.error is not None:
                overview.blocker = f"GitHub could not compare {project.dev_branch} with {project.stable_branch}."
            elif overview.compare is not None and overview.compare.ahead_by == 0:
                overview.blocker = (f"{project.dev_branch} has no commits that {project.stable_branch} does not have; "
                                    "there is nothing to promote.")
        return overview

    # ------------------------------------------------------------------ preview (GET requests only)

    def _active_run(self, project: ProjectConfig) -> RunRecord | None:
        kinds = {KIND_DEVELOPMENT, KIND_PULL_REQUEST, KIND_PROMOTION}
        runs = self._runs.list(project_slug=project.slug, states=set(ACTIVE_STATES), limit=500)
        return next((run for run in runs if run.kind in kinds), None)

    def preview(self, project: ProjectConfig, ticked: list[int] | None = None) -> PromotionPlan:
        """Check every precondition (GitHub is only read) and render the pull request. `ticked` replaces the default
        selection (Issues with a Factory pull request merged into the development branch)."""
        with self._hold(project.slug):
            return self._preview(project, ticked)

    def _preview(self, project: ProjectConfig, ticked: list[int] | None) -> PromotionPlan:
        plan = PromotionPlan(project=project)
        active = self._active_run(project)
        if active is not None:
            raise refused(f"{active.kind_label} run #{active.id} of this project is in progress. Prepare the "
                          "promotion when it has finished.")
        readiness = self._readiness.check(project)
        if not readiness.ok or readiness.installation is None:
            raise PullRequestError(f"Pull request readiness failed. {readiness.reason}",
                                   code="PULL_REQUEST_NOT_READY")
        plan.installation = readiness.installation
        plan.warnings = [item.text for item in readiness.warnings]
        repository, dev, stable = project.repository, project.dev_branch, project.stable_branch
        owner = repository.split("/", 1)[0]
        found = self._github.find_pull_requests(repository, owner, dev, base=stable, state="open")
        if found:
            plan.existing = self._record_existing(project, found[0])
            return plan
        head_sha = self._github.branch_sha(repository, dev)
        if head_sha is None:
            raise refused(f"The branch {dev} does not exist on GitHub.")
        plan.head_sha = head_sha
        plan.compare = self._github.compare(repository, stable, head_sha)
        if plan.compare.ahead_by == 0:
            raise refused(f"{dev} has no commits that {stable} does not have; there is nothing to promote.")
        if not plan.compare.complete:
            plan.warnings.append(f"GitHub listed {len(plan.compare.commits)} of {plan.compare.total_commits} commits. "
                                 "Closing keywords and Issue references in the other commits were not read.")
        self._collect_issues(plan)
        candidates = {issue.number for issue in plan.candidates}
        if ticked is None:
            plan.ticked = [issue.number for issue in plan.candidates if issue.default_ticked]
        else:
            plan.ticked = [number for number in dict.fromkeys(ticked) if number in candidates]
        plan.content = self._content(plan)
        return plan

    def _collect_issues(self, plan: PromotionPlan) -> None:
        project, commits = plan.project, plan.compare.commits if plan.compare else []
        keywords, elsewhere = closing_references(commits, project.repository)
        if elsewhere:
            plan.warnings.append(f"Commit messages also close Issues in other repositories when merged into "
                                 f"{project.stable_branch}: {', '.join(elsewhere[:10])}"
                                 f"{' and more' if len(elsewhere) > 10 else ''}.")
        references = referenced_issues(commits)
        promoted = self._factory_issues_in(project, commits, references)
        numbers = [number for number in dict.fromkeys([*promoted, *references]) if number not in keywords]
        if len(numbers) > MAX_CANDIDATES:
            plan.warnings.append(f"Only the first {MAX_CANDIDATES} of {len(numbers)} Issues were checked as "
                                 "candidates.")
        for number in numbers[:MAX_CANDIDATES]:
            item = self._read_item(project, number)
            if item is not None and item.kind == "issue" and item.state == "open":
                plan.candidates.append(PromotionIssue(number=number, title=item.title, url=item.url,
                                                      source=promoted.get(number, "reference")))
        if len(keywords) > MAX_KEYWORD_LOOKUPS:
            plan.warnings.append(f"Titles were read for the first {MAX_KEYWORD_LOOKUPS} of {len(keywords)} Issues "
                                 "that commit messages close.")
        for index, number in enumerate(keywords):
            item = self._read_item(project, number) if index < MAX_KEYWORD_LOOKUPS else None
            plan.keyword_issues.append(PromotionIssue(
                number=number, title=item.title if item else "", source="keyword",
                url=item.url if item else f"https://github.com/{project.repository}/issues/{number}",
                state=item.state if item else "unknown"))

    def _factory_issues_in(self, project: ProjectConfig, commits: list[CompareCommit],
                           references: list[int]) -> dict[int, str]:
        """Issues with a Factory pull request recorded as merged into the development branch: `factory` (ticked by
        default) when the change is among this promotion's commits (the Issue is referenced, the pull request's head
        commit is listed, or its merge or squash commit names the pull request), otherwise `factory-elsewhere`
        (already on the stable branch, reverted, or beyond the commits GitHub lists), which is never ticked."""
        shas = {commit.sha for commit in commits}
        messages = "\n".join(commit.message for commit in commits)
        found: dict[int, str] = {}
        for issue_number, record in self._pull_requests.merged_into(project.slug, project.dev_branch):
            if found.get(issue_number) == "factory":
                continue
            named = record.number is not None and re.search(
                rf"(?:\bMerge pull request #|\(#){record.number}\b", messages) is not None
            in_promotion = issue_number in references or bool(record.head_sha and record.head_sha in shas) or named
            found[issue_number] = "factory" if in_promotion else "factory-elsewhere"
        return found

    def _read_item(self, project: ProjectConfig, number: int):
        try:
            return self._github.get_item(project.repository, number)
        except GitHubError as exc:
            if exc.code == "GITHUB_NOT_FOUND":
                return None
            raise

    def _content(self, plan: PromotionPlan) -> PromotionContent:
        assert plan.compare is not None
        ticked = set(plan.ticked)
        try:
            return build_promotion_content(PromotionInputs(
                dev_branch=plan.project.dev_branch, stable_branch=plan.project.stable_branch, head_sha=plan.head_sha,
                total_commits=plan.compare.total_commits or plan.compare.ahead_by, commits=plan.compare.commits,
                closing=[issue for issue in plan.candidates if issue.number in ticked],
                keyword=plan.keyword_issues,
                referenced=[issue for issue in plan.candidates if issue.number not in ticked],
                today=self._today()))
        except ValueError as exc:
            raise refused(str(exc)) from exc

    def _record_existing(self, project: ProjectConfig, info: PullRequestInfo) -> PromotionRecord:
        """An open pull request from the development branch to the stable branch is recorded and shown, never opened
        a second time."""
        recorded = self._store.recorded_by_number(project.slug, info.number)
        if recorded is not None:
            return self._store.update(recorded.run_id, state=info.state, merged_at=info.merged_at,
                                      pr_head_sha=info.head_sha or recorded.pr_head_sha)
        run = self._create_run(project, bot_login=info.author_login or "GitHub")
        self._store.create(run.id, dev_branch=project.dev_branch, stable_branch=project.stable_branch,
                           head_sha=info.head_sha or "", title=f"Pull request #{info.number}",
                           bot_login=info.author_login, result="existing")
        stored = self._store.update(run.id, number=info.number, url=info.url, state=info.state,
                                    merged_at=info.merged_at, pr_head_sha=info.head_sha or None)
        self._runs.succeed(run.id, proposal_id=None, attempts=0, warnings_count=0)
        log.info("Promotion pull request #%d already exists; recorded", info.number,
                 extra={"run_id": run.id, "project": project.slug})
        return stored

    def _create_run(self, project: ProjectConfig, *, bot_login: str) -> RunRecord:
        try:
            run = self._runs.create(project.slug, PROMOTION_ISSUE_NUMBER, provider="github-app",
                                    model=bot_login[:100], prompt_version=PROMPT_VERSION, trigger="manual",
                                    issue_title=f"Promote {project.dev_branch} to {project.stable_branch}",
                                    kind=KIND_PROMOTION)
        except DuplicateRunError as exc:
            raise refused("A promotion pull request is already being opened for this project.") from exc
        return self._runs.start(run.id)

    # ------------------------------------------------------------------ open (the confirmed write)

    def _lock_for(self, slug: str) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(slug, threading.RLock())

    @contextmanager
    def _hold(self, slug: str) -> Iterator[None]:
        lock = self._lock_for(slug)
        if not lock.acquire(timeout=self._settings.pr_timeout_s + LOCK_MARGIN_S):
            raise refused("The promotion is already being opened. Reload the project page in a minute.")
        try:
            yield
        finally:
            lock.release()

    def open(self, project: ProjectConfig, *, expected_head_sha: str, ticked: list[int]) -> PromotionResult:
        """Open the promotion pull request. A second request waits for the first and returns its pull request; it
        never opens a second one."""
        with self._hold(project.slug):
            recorded = self._store.open_for(project.slug)
            if recorded is not None:
                return PromotionResult(recorded, created=False)
            plan = self._preview(project, ticked)
            if plan.existing is not None:
                return PromotionResult(plan.existing, created=False)
            if plan.head_sha != expected_head_sha:
                raise refused(DEV_MOVED.format(dev=project.dev_branch))
            if sorted(plan.ticked) != sorted(set(ticked)):
                raise refused("The Issues to close changed since the preview. Prepare the promotion again.")
            return self._open(plan)

    def _open(self, plan: PromotionPlan) -> PromotionResult:
        project, installation, content, compare = plan.project, plan.installation, plan.content, plan.compare
        assert installation is not None and content is not None and compare is not None
        ticked = set(plan.ticked)
        run = self._create_run(project, bot_login=installation.bot_login)
        titles = {str(issue.number): issue.title for issue in [*plan.candidates, *plan.keyword_issues]}
        self._store.create(run.id, dev_branch=project.dev_branch, stable_branch=project.stable_branch,
                           head_sha=plan.head_sha, title=content.title, bot_login=installation.bot_login,
                           ahead_by=compare.ahead_by, behind_by=compare.behind_by, closing_issues=content.closes,
                           keyword_issues=[issue.number for issue in plan.keyword_issues],
                           referenced_issues=[issue.number for issue in plan.candidates if issue.number not in ticked],
                           issue_titles=titles, warnings=plan.warnings)
        context = {"run_id": run.id, "project": project.slug}
        try:
            info, opened = self._send(plan)
        except FactoryError as exc:
            message, detail = redact(exc.message), redact(exc.detail) if exc.detail else None
            log.warning("Promotion run %d failed: %s", run.id, message, extra={**context, "error_code": exc.code})
            self._runs.fail(run.id, code=exc.code, message=message, detail=detail, attempts=1)
            self._store.update(run.id, result="failed")
            raise PullRequestError(message, code=exc.code, detail=detail) from None
        except Exception as exc:  # never leave the run in progress
            log.exception("Promotion run %d crashed", run.id, extra={**context,
                                                                     "error_class": exc.__class__.__name__})
            message = f"Unexpected error ({exc.__class__.__name__}) while opening the promotion pull request."
            self._runs.fail(run.id, code="PROMOTION_FAILED", message=message, attempts=1)
            self._store.update(run.id, result="failed")
            raise PullRequestError(message, code="PROMOTION_FAILED") from None
        stored = self._store.update(run.id, result="opened" if opened else "existing", number=info.number,
                                    url=info.url, state=info.state, merged_at=info.merged_at,
                                    pr_head_sha=info.head_sha or plan.head_sha, status_checked_at=self._clock())
        self._runs.succeed(run.id, proposal_id=None, attempts=1, warnings_count=len(plan.warnings))
        log.info("Promotion pull request #%d opened from %s to %s", info.number, project.dev_branch,
                 project.stable_branch, extra=context)
        return PromotionResult(stored, created=opened, warnings=plan.warnings)

    def _send(self, plan: PromotionPlan) -> tuple[PullRequestInfo, bool]:
        project, installation, content = plan.project, plan.installation, plan.content
        assert installation is not None and content is not None
        repository, dev, stable = project.repository, project.dev_branch, project.stable_branch
        token = self._writer.mint_token(installation, repository, permissions=PROMOTION_TOKEN_PERMISSIONS)
        try:
            return self._writer.create_pull_request(repository, token, head=dev, base=stable, title=content.title,
                                                    body=content.body), True
        except (GitHubError, WriteNotAllowed) as exc:
            if isinstance(exc, GitHubError) and exc.status_code == 422:
                found = self._github.find_pull_requests(repository, repository.split("/", 1)[0], dev, base=stable,
                                                        state="open")
                if found:
                    return found[0], False
            raise PullRequestError(f"The promotion pull request could not be opened: {exc}", code="PROMOTION_FAILED",
                                   detail=exc.detail if isinstance(exc, GitHubError) else None) from None
        finally:
            forget_secret(token.value)

    # ------------------------------------------------------------------ status (GET requests only)

    def refresh(self, project: ProjectConfig, run_id: int) -> PromotionRecord:
        record = self._store.get(run_id)
        run = self._runs.get(run_id)
        if record is None or run is None or run.project_slug != project.slug or record.number is None:
            raise PullRequestError("This promotion is not recorded for the project.", code="INVALID_INPUT")
        repository = project.repository
        info = self._github.get_pull_request(repository, record.number)
        checks = self._github.check_runs(repository, info.head_sha) if info.head_sha else []
        states = dict(record.issue_states)
        for number in record.closing_issues:
            item = self._read_item(project, number)
            states[str(number)] = item.state if item is not None else "unknown"
        dev_exists = record.dev_branch_exists
        if info.state == "merged":
            dev_exists = self._github.branch_exists(repository, record.dev_branch)
        return self._store.update(run_id, state=info.state, merged_at=info.merged_at,
                                  pr_head_sha=info.head_sha or record.pr_head_sha, check_runs=checks,
                                  issue_states=states, dev_branch_exists=dev_exists, status_checked_at=self._clock())
