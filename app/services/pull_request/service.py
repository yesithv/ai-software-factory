"""Opening a pull request for a succeeded development run (Slice 9). The Factory, not the coding agent, does it.

Preconditions, checked when the preview opens and again on confirm:
- the development run succeeded, all checks passed and no guard failed;
- diff.patch exists and its SHA-256 equals the stored value;
- it is the latest succeeded development run of that Issue and approval hash (later feedback rounds win);
- the approval is verified again on GitHub (GET only): the current proposal, Approved, same hash;
- no pull request is recorded for the run; one found on GitHub for `<owner>:<branch>` is recorded and shown instead;
- the branch does not exist on GitHub yet, or it is exactly the commit that an earlier attempt of this run created
  (then the pull request is resumed without a push); any other branch without a pull request is refused and the owner
  decides what to do with it;
- pull request readiness passes (App configuration, key file, installation and permissions).

Publication (one lock per development run, synchronous within FACTORY_PR_TIMEOUT_SECONDS):
1. retire the run's worktree (refuse if its diff changed; otherwise the same removal as Discard workspace);
2. `git fetch origin <dev>` and a temporary worktree at the run's base SHA on `factory/issue-<n>-<hash8>`;
3. `git apply --check` and `git apply --index` of the stored patch;
4. commit as the App's bot (`--no-verify`, `commit.gpgsign=false`, message file without BOM, no closing keywords);
5. mint an installation token and push only that branch (token in GIT_CONFIG_* environment variables only);
6. open the pull request to the development branch; 7. remove the temporary worktree; 8. record the result.
When the pull request is resumed, steps 2 to 5 are skipped: only the token is minted and the pull request opened.
"""

from __future__ import annotations

import base64
import hashlib
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from ...config import Settings
from ...db.development import SqlDevelopmentStore
from ...db.pull_requests import SqlPullRequestStore
from ...db.runs import DuplicateRunError, RunRecord, RunRepository
from ...domain.errors import DevelopmentError, FactoryError, GitHubError, PolicyViolation, PullRequestError, WriteNotAllowed
from ...domain.states import KIND_DEVELOPMENT, KIND_PULL_REQUEST, RunState
from ...logging_setup import forget_secret, get_logger, redact
from ...ports.github import GitHubWriter, PullRequestReader
from ...schemas.analysis import AnalysisProposal
from ...schemas.development import DevelopmentRecord
from ...schemas.issue import IssueSnapshot
from ...schemas.project import ProjectConfig
from ...schemas.pull_request import (AppInstallation, InstallationToken, PullRequestContent, PullRequestInfo,
                                     PullRequestRecord)
from ..development.env import git_config_environment
from ..development.git import push_refspec
from ..development.service import DevelopmentService
from ..development.workspace import WorkspaceInUse, WorkspaceManager, branch_name
from .content import PullRequestInputs, build_content
from .readiness import PullRequestReadinessProbe

log = get_logger("pull_request")

PROMPT_VERSION = "pull-request/v1"
LOCK_MARGIN_S = 30.0
GITHUB_EXTRAHEADER_KEY = "http.https://github.com/.extraheader"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def refused(message: str) -> PullRequestError:
    return PullRequestError(message, code="PULL_REQUEST_REFUSED")


def push_environment(token: str, hooks_path: Path) -> dict[str, str]:
    """git configuration for the single push, passed only through the environment: the installation token as an
    Authorization header for github.com, no credential helper (so Git Credential Manager can never fall back to the
    owner's stored credentials) and an empty hooks folder (no hook sees the token)."""
    basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return git_config_environment([(GITHUB_EXTRAHEADER_KEY, f"AUTHORIZATION: basic {basic}"),
                                   ("credential.helper", ""),
                                   ("core.hooksPath", str(hooks_path))])


def bot_identity(installation: AppInstallation) -> dict[str, str]:
    login, email = installation.bot_login, installation.bot_email
    return {"GIT_AUTHOR_NAME": login, "GIT_AUTHOR_EMAIL": email, "GIT_COMMITTER_NAME": login,
            "GIT_COMMITTER_EMAIL": email}


class Deadline:
    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.seconds = seconds
        self._clock = clock
        self._end = clock() + seconds

    def check(self, step: str) -> float:
        """The seconds left for the next step; raises when the operation ran out of time."""
        remaining = self._end - self._clock()
        if remaining <= 0:
            raise PullRequestError(f"Opening the pull request took longer than {self.seconds:g} seconds "
                                   f"(FACTORY_PR_TIMEOUT_SECONDS); it stopped before: {step}.")
        return max(1.0, remaining)


@dataclass
class PullRequestPlan:
    """Everything the preview shows and the confirm step publishes."""

    project: ProjectConfig
    run: RunRecord
    record: DevelopmentRecord
    branch: str
    existing: PullRequestRecord | None = None
    installation: AppInstallation | None = None
    proposal: AnalysisProposal | None = None
    issue: IssueSnapshot | None = None
    content: PullRequestContent | None = None
    resume_sha: str | None = None  # the commit already on GitHub: open the pull request without a push
    # Preview only: commits on the development branch after the run's base commit (None: GitHub could not tell).
    base_moved_by: int | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PublishResult:
    record: PullRequestRecord
    created: bool
    warnings: list[str] = field(default_factory=list)


class PullRequestService:
    def __init__(self, *, settings: Settings, runs: RunRepository, store: SqlPullRequestStore,
                 development: DevelopmentService, development_store: SqlDevelopmentStore,
                 github: PullRequestReader, writer: GitHubWriter, workspace: WorkspaceManager,
                 readiness: PullRequestReadinessProbe, clock: Callable[[], datetime] = _utcnow,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._runs = runs
        self._store = store
        self._development = development
        self._development_store = development_store
        self._github = github
        self._writer = writer
        self._workspace = workspace
        self._readiness = readiness
        self._clock = clock
        self._monotonic = monotonic
        self._locks: dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    @property
    def readiness(self) -> PullRequestReadinessProbe:
        return self._readiness

    # ------------------------------------------------------------------ queries for pages (no network)

    def recorded_for(self, development_run_id: int) -> PullRequestRecord | None:
        return self._store.recorded_for(development_run_id)

    def latest_attempt(self, development_run_id: int) -> tuple[PullRequestRecord, RunRecord] | None:
        record = self._store.latest_for(development_run_id)
        run = self._runs.get(record.run_id) if record else None
        return (record, run) if record and run else None

    def for_issue(self, project_slug: str, issue_number: int) -> PullRequestRecord | None:
        found = self._store.recorded_for_issue(project_slug, issue_number)
        return found[0] if found else None

    def latest_succeeded(self, run: RunRecord, record: DevelopmentRecord) -> int | None:
        """The newest succeeded development run of the same Issue and approval hash."""
        runs = self._runs.list(project_slug=run.project_slug, kind=KIND_DEVELOPMENT, issue_number=run.issue_number,
                               states={RunState.SUCCEEDED}, limit=500)
        records = self._development_store.for_runs([item.id for item in runs])
        return next((item.id for item in runs
                     if records.get(item.id) and records[item.id].approval_hash == record.approval_hash), None)

    def _active_development(self, run: RunRecord) -> RunRecord | None:
        """A queued or running development run of the same Issue (for example a feedback round that works in the
        same worktree), which must finish before the worktree may be removed."""
        return self._runs.active_by_issue(run.project_slug, kind=KIND_DEVELOPMENT).get(run.issue_number)

    @staticmethod
    def patch_problem(record: DevelopmentRecord) -> str | None:
        patch = Path(record.run_dir) / "diff.patch"
        if not record.diff_sha256 or not patch.is_file():
            return "The run's diff.patch is missing."
        if hashlib.sha256(patch.read_bytes()).hexdigest() != record.diff_sha256:
            return "diff.patch changed after the run: its SHA-256 no longer matches the stored value."
        return None

    def local_blocker(self, run: RunRecord, record: DevelopmentRecord | None) -> str | None:
        """Why Open pull request is disabled on the run page (checks without any request to GitHub)."""
        blocker = self._blocker(run, record)
        return blocker[0] if blocker else None

    def _blocker(self, run: RunRecord, record: DevelopmentRecord | None) -> tuple[str, str] | None:
        refuse = "PULL_REQUEST_REFUSED"
        if not run.is_development or record is None:
            return "This execution is not a development run.", refuse
        if run.state != RunState.SUCCEEDED:
            return "Only a succeeded development run can be opened as a pull request.", refuse
        if record.guard_failures:
            return "Safety rules failed for this run.", refuse
        if not record.checks_passed:
            return "Not all project checks passed.", refuse
        problem = self.patch_problem(record)
        if problem:
            return problem, refuse
        latest = self.latest_succeeded(run, record)
        if latest != run.id:
            return (f"Execution #{latest} is a later succeeded run of the same approval; open the pull request from "
                    "that run."), refuse
        active = self._runs.active_by_issue(run.project_slug, kind=KIND_PULL_REQUEST).get(run.issue_number)
        if active is not None:
            return f"A pull request for this Issue is being opened (execution #{active.id}).", refuse
        developing = self._active_development(run)
        if developing is not None:
            return (f"Development run #{developing.id} for this Issue is in progress. Open the pull request when it "
                    "has finished."), refuse
        live = self._development.live_agent()
        if live is not None and live.worktree_path == record.worktree_path:  # an interrupted feedback round
            return live.message, refuse
        config = self._readiness.config_problem()
        if config:
            return (f"The GitHub App is not configured: {config} See Settings → Pull request readiness.",
                    "PULL_REQUEST_NOT_READY")
        return None

    # ------------------------------------------------------------------ preview (GET requests only)

    def _load(self, project: ProjectConfig, run_id: int) -> tuple[RunRecord, DevelopmentRecord]:
        run = self._runs.get(run_id)
        record = self._development_store.get(run_id)
        if run is None or record is None or not run.is_development or run.project_slug != project.slug:
            raise PullRequestError(f"Execution #{run_id} is not a development run of {project.name}.",
                                   code="INVALID_INPUT")
        return run, record

    def preview(self, project: ProjectConfig, run_id: int) -> PullRequestPlan:
        """Check every precondition (GitHub is only read) and build the pull request content. When GitHub already
        has a pull request for the branch, it is recorded and returned instead (idempotent)."""
        with self._hold(run_id):
            plan = self._preview(project, run_id)
        if plan.existing is None:
            plan.base_moved_by = self._base_moved_by(plan)
        return plan

    def _base_moved_by(self, plan: PullRequestPlan) -> int | None:
        """Information for the owner only: a failed comparison never blocks the pull request."""
        try:
            return self._github.compare(plan.project.repository, plan.record.base_sha or "",
                                        plan.record.base_branch).ahead_by
        except GitHubError as exc:
            log.warning("Could not compare the base commit with %s: %s", plan.record.base_branch, exc.message,
                        extra={"run_id": plan.run.id})
            return None

    def _preview(self, project: ProjectConfig, run_id: int) -> PullRequestPlan:
        run, record = self._load(project, run_id)
        branch = record.branch or branch_name(run.issue_number, record.approval_hash)
        plan = PullRequestPlan(project=project, run=run, record=record, branch=branch,
                               existing=self._store.recorded_for(run_id))
        if plan.existing is not None:
            return plan
        blocker = self._blocker(run, record)
        if blocker:
            raise PullRequestError(blocker[0], code=blocker[1])
        self._ensure_worktree_unchanged(run, record)
        readiness = self._readiness.check(project)
        if not readiness.ok or readiness.installation is None:
            raise PullRequestError(f"Pull request readiness failed. {readiness.reason}",
                                   code="PULL_REQUEST_NOT_READY")
        plan.installation = readiness.installation
        plan.warnings = [item.text for item in readiness.warnings]
        try:
            view, proposal = self._development.verify_approval(project, run.issue_number, record.approval_hash)
        except DevelopmentError as exc:
            raise refused(exc.message) from exc
        plan.proposal = proposal
        owner = project.repository.split("/", 1)[0]
        found = self._github.find_pull_requests(project.repository, owner, branch)
        if found:
            other = self._store.recorded_by_number(project.slug, found[0].number)
            if other is not None and other.development_run_id != run.id:
                raise refused(f"Pull request #{found[0].number} on {branch} was opened for execution "
                              f"#{other.development_run_id}, not for this run. The branch name comes from the approval, "
                              "so one approval has one pull request: update that pull request on GitHub, or analyze "
                              "and approve the Issue again to get a new branch.")
            plan.existing = self._record_existing(plan, found[0])
            return plan
        remote_sha = self._github.branch_sha(project.repository, branch)
        if remote_sha is not None:
            if not self._is_own_commit(plan, remote_sha):
                raise refused(f"The branch {branch} already exists on GitHub, without a pull request, and its commit "
                              f"{remote_sha[:12]} is not one that the Factory recorded for execution #{run.id}. Check "
                              "what it contains. If you do not need it, delete that branch on GitHub (the Factory "
                              "never deletes branches or pushes with --force), then try again.")
            plan.resume_sha = remote_sha
        plan.issue = self._github.get_issue(project.repository, run.issue_number)
        history = self._development.history(run)
        summary = self._development.agent_summary(record)
        decision = view.decision
        try:
            plan.content = build_content(PullRequestInputs(
                issue_number=run.issue_number, issue_title=plan.issue.title, issue_body=plan.issue.body,
                proposal=proposal, record=record, run_id=run.id, agent_summary=summary.text if summary else None,
                approval_comment_url=decision.comment_url if decision else record.approval_comment_url,
                verified_at=decision.verified_at if decision else None,
                issue_cost_text=history.issue_cost_text, issue_runs=history.issue_runs))
        except ValueError as exc:
            raise refused(str(exc)) from exc
        return plan

    def _is_own_commit(self, plan: PullRequestPlan, sha: str) -> bool:
        """True when an earlier attempt of this same run created that commit from the same approval, base and diff."""
        record = plan.record
        return any(item.head_sha == sha and item.branch == plan.branch and item.approval_hash == record.approval_hash
                   and item.base_branch == record.base_branch and item.base_sha == record.base_sha
                   and item.diff_sha256 == record.diff_sha256 for item in self._store.commits_for(plan.run.id))

    def _ensure_worktree_unchanged(self, run: RunRecord, record: DevelopmentRecord) -> None:
        worktree = self._valid_worktree(run, record)
        if worktree is None or not record.base_sha:
            return
        scratch = Path(record.run_dir) / "tmp"
        changes = self._workspace.changes(worktree, record.base_sha, scratch)
        shutil.rmtree(scratch, ignore_errors=True)
        if changes.sha256 != record.diff_sha256:
            raise refused("The worktree changed after the run. Discard it or start a new run.")

    def _valid_worktree(self, run: RunRecord, record: DevelopmentRecord) -> Path | None:
        if not record.worktree_path:
            return None
        try:
            worktree = self._workspace.ensure_worktree_path(run.repository, Path(record.worktree_path))
        except PolicyViolation:
            return None
        return worktree if self._workspace.is_worktree(worktree) else None

    def _record_existing(self, plan: PullRequestPlan, info: PullRequestInfo) -> PullRequestRecord:
        """A pull request already on GitHub for the branch is recorded and shown, never opened a second time."""
        run, record = plan.run, plan.record
        pr_run = self._create_run(plan, bot_login=info.author_login or "GitHub")
        self._store.create(pr_run.id, development_run_id=run.id, approval_hash=record.approval_hash,
                           branch=plan.branch, base_branch=record.base_branch, base_sha=record.base_sha or "",
                           diff_sha256=record.diff_sha256 or "", title=f"Pull request #{info.number}",
                           bot_login=info.author_login, result="existing")
        stored = self._store.update(pr_run.id, number=info.number, url=info.url, head_sha=info.head_sha or None,
                                    state=info.state, merged_at=info.merged_at, pushed=True,
                                    status_checked_at=self._clock())
        self._runs.succeed(pr_run.id, proposal_id=None, attempts=0, warnings_count=0)
        log.info("Pull request #%d already exists for %s; recorded", info.number, plan.branch,
                 extra={"run_id": pr_run.id, "project": run.project_slug, "issue": run.issue_number})
        return stored

    def _create_run(self, plan: PullRequestPlan, *, bot_login: str) -> RunRecord:
        try:
            pr_run = self._runs.create(plan.project.slug, plan.run.issue_number, provider="github-app",
                                       model=bot_login[:100], prompt_version=PROMPT_VERSION, trigger="manual",
                                       issue_title=plan.run.issue_title, kind=KIND_PULL_REQUEST)
        except DuplicateRunError as exc:
            raise refused(f"A pull request for Issue #{plan.run.issue_number} is already being opened.") from exc
        return self._runs.start(pr_run.id)

    # ------------------------------------------------------------------ publish (the confirmed writes)

    def _lock_for(self, run_id: int) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(run_id, threading.RLock())

    @contextmanager
    def _hold(self, run_id: int) -> Iterator[None]:
        lock = self._lock_for(run_id)
        if not lock.acquire(timeout=self._settings.pr_timeout_s + LOCK_MARGIN_S):
            raise refused("This pull request is already being opened. Reload the execution page in a minute.")
        try:
            yield
        finally:
            lock.release()

    def publish(self, project: ProjectConfig, run_id: int, *, expected_diff_sha256: str | None = None,
                expected_resume_sha: str | None = None) -> PublishResult:
        """Push the branch and open the pull request. A second request for the same run waits for the first and
        returns its result; it never opens a second pull request. `expected_resume_sha` is the commit the preview
        showed as already on GitHub: a confirmation that promised no push never pushes."""
        with self._hold(run_id):
            existing = self._store.recorded_for(run_id)
            if existing is not None:
                return PublishResult(existing, created=False)
            plan = self._preview(project, run_id)
            if plan.existing is not None:
                return PublishResult(plan.existing, created=False)
            if expected_diff_sha256 and expected_diff_sha256 != plan.record.diff_sha256:
                raise refused("The change is not the one shown in the preview. Open the preview again.")
            if expected_resume_sha and expected_resume_sha != plan.resume_sha:
                raise refused(f"The branch {plan.branch} changed on GitHub after the preview. Open the preview again.")
            return self._publish(plan)

    def _publish(self, plan: PullRequestPlan) -> PublishResult:
        run, record, installation, content = plan.run, plan.record, plan.installation, plan.content
        assert installation is not None and content is not None
        pr_run = self._create_run(plan, bot_login=installation.bot_login)
        self._store.create(pr_run.id, development_run_id=run.id, approval_hash=record.approval_hash, branch=plan.branch,
                           base_branch=record.base_branch, base_sha=record.base_sha or "",
                           diff_sha256=record.diff_sha256 or "", title=content.title, bot_login=installation.bot_login,
                           head_sha=plan.resume_sha, pushed=plan.resume_sha is not None)
        context = {"run_id": pr_run.id, "project": run.project_slug, "issue": run.issue_number}
        warnings = list(plan.warnings)
        try:
            info, opened = self._steps(plan, pr_run.id, Deadline(self._settings.pr_timeout_s, self._monotonic),
                                       warnings)
        except FactoryError as exc:
            message, detail = redact(exc.message), redact(exc.detail) if exc.detail else None
            log.warning("Pull request run %d failed: %s", pr_run.id, message, extra={**context, "error_code": exc.code})
            self._runs.fail(pr_run.id, code=exc.code, message=message, detail=detail, attempts=1)
            self._store.update(pr_run.id, result="failed", warnings=warnings)
            raise PullRequestError(message, code=exc.code, detail=detail) from None
        except Exception as exc:  # never leave the run in progress
            log.exception("Pull request run %d crashed", pr_run.id, extra={**context,
                                                                           "error_class": exc.__class__.__name__})
            message = f"Unexpected error ({exc.__class__.__name__}) while opening the pull request."
            self._runs.fail(pr_run.id, code="PULL_REQUEST_FAILED", message=message, attempts=1)
            self._store.update(pr_run.id, result="failed", warnings=warnings)
            raise PullRequestError(message) from None
        stored = self._store.update(pr_run.id, result="opened" if opened else "existing", number=info.number,
                                    url=info.url, head_sha=info.head_sha or None, state=info.state,
                                    merged_at=info.merged_at, pushed=True, warnings=warnings,
                                    status_checked_at=self._clock())
        self._runs.succeed(pr_run.id, proposal_id=None, attempts=1, warnings_count=len(warnings))
        log.info("Pull request #%d opened for %s", info.number, plan.branch, extra=context)
        return PublishResult(stored, created=opened, warnings=warnings)

    def _steps(self, plan: PullRequestPlan, pr_run_id: int, deadline: Deadline,
               warnings: list[str]) -> tuple[PullRequestInfo, bool]:
        project, run, record = plan.project, plan.run, plan.record
        installation, content = plan.installation, plan.content
        repository, base_sha, branch = project.repository, record.base_sha or "", plan.branch
        git = self._workspace.git
        self._runs.set_progress(pr_run_id, "Removing the development worktree")
        self._retire_worktree(run, record, deadline)

        if plan.resume_sha:
            return self._resume(plan, pr_run_id, deadline, warnings)

        clone = self._workspace.ensure_clone(repository, timeout_s=deadline.check("cloning the repository"))
        worktree = self._workspace.ensure_worktree_path(
            repository, self._workspace.publish_worktree_dir(repository, run.issue_number, run.id))
        self._workspace.discard(repository, worktree, branch)  # also prunes stale registrations for missing folders
        self._runs.set_progress(pr_run_id, f"Fetching origin/{record.base_branch}")
        self._workspace.fetch(clone, record.base_branch, timeout_s=deadline.check("git fetch"))
        known = git.run(["-C", str(clone), "rev-parse", "--verify", "--quiet", f"{base_sha}^{{commit}}"], cwd=clone,
                        check=False, timeout_s=deadline.check("git rev-parse"))
        if not known.ok or known.stdout.strip() != base_sha:
            raise refused(f"The run's base commit {base_sha[:12]} is not in the repository any more.")
        worktree.parent.mkdir(parents=True, exist_ok=True)
        try:
            git.run(["-C", str(clone), "worktree", "add", "-b", branch, str(worktree), base_sha], cwd=clone,
                    timeout_s=deadline.check("git worktree add"))
            return self._commit_push_open(plan, pr_run_id, worktree, deadline)
        finally:
            try:
                self._workspace.discard(repository, worktree, branch)
            except FactoryError as exc:
                warning = f"Could not clean up the temporary worktree or local branch at {worktree}: {exc.message}"
                warnings.append(warning)
                log.warning("%s", warning, extra={"run_id": pr_run_id})

    def _commit_push_open(self, plan: PullRequestPlan, pr_run_id: int, worktree: Path,
                          deadline: Deadline) -> tuple[PullRequestInfo, bool]:
        project, run, record = plan.project, plan.run, plan.record
        installation, content = plan.installation, plan.content
        assert installation is not None and content is not None
        repository, base_sha, branch = project.repository, record.base_sha or "", plan.branch
        git = self._workspace.git
        if git.rev_parse(worktree, "HEAD") != base_sha:
            raise PullRequestError(f"The temporary worktree is not at the base commit {base_sha[:12]}.")

        self._runs.set_progress(pr_run_id, "Applying the stored patch")
        problem = self.patch_problem(record)
        if problem:
            raise refused(problem)
        patch = Path(record.run_dir) / "diff.patch"
        check = git.run(["-C", str(worktree), "apply", "--check", str(patch)], cwd=worktree, check=False,
                        timeout_s=deadline.check("git apply --check"))
        if not check.ok:
            reason = redact((check.stderr.strip().splitlines() or ["unknown reason"])[0])[:300]
            raise refused(f"The stored patch does not apply to {base_sha[:12]}: {reason}")
        git.run(["-C", str(worktree), "apply", "--index", str(patch)], cwd=worktree,
                timeout_s=deadline.check("git apply"))

        self._runs.set_progress(pr_run_id, f"Committing as {installation.bot_login}")
        folder = Path(record.run_dir) / f"pull-request-r{pr_run_id}"
        folder.mkdir(parents=True, exist_ok=True)
        message_file = folder / "commit-message.txt"
        message_file.write_bytes(content.commit_message.encode("utf-8"))  # UTF-8 without BOM
        hooks = folder / "no-hooks"  # never created: no hook runs while the Factory commits or pushes
        git.run(["-C", str(worktree), "-c", "commit.gpgsign=false", "commit", "--no-verify", "-F", str(message_file)],
                cwd=worktree, timeout_s=deadline.check("git commit"),
                env={**bot_identity(installation), **git_config_environment([("core.hooksPath", str(hooks))])})
        head_sha = git.rev_parse(worktree, "HEAD")
        if git.rev_parse(worktree, "HEAD^") != base_sha:
            raise PullRequestError("The commit's parent is not the run's base commit.")
        self._store.update(pr_run_id, head_sha=head_sha)

        self._runs.set_progress(pr_run_id, f"Pushing {branch}")
        token = self._writer.mint_token(installation, repository)
        try:
            git.run(["-C", str(worktree), "push", "--no-verify", self._workspace.push_url(repository),
                     push_refspec(branch)], cwd=worktree, timeout_s=deadline.check("git push"),
                    env=push_environment(token.value, hooks))
            self._store.update(pr_run_id, pushed=True)
            return self._create(plan, pr_run_id, token, deadline)
        finally:
            forget_secret(token.value)

    def _resume(self, plan: PullRequestPlan, pr_run_id: int, deadline: Deadline,
                warnings: list[str]) -> tuple[PullRequestInfo, bool]:
        """Finish an attempt that stopped after its push: the branch on GitHub is already this run's own commit."""
        repository = plan.project.repository
        worktree = self._workspace.publish_worktree_dir(repository, plan.run.issue_number, plan.run.id)
        try:
            self._workspace.discard(repository, worktree, plan.branch)  # what the interrupted attempt left behind
        except FactoryError as exc:
            warnings.append(f"Could not clean up the temporary worktree or local branch at {worktree}: {exc.message}")
            log.warning("%s", warnings[-1], extra={"run_id": pr_run_id})
        deadline.check("creating the installation token")
        assert plan.installation is not None
        token = self._writer.mint_token(plan.installation, repository)
        try:
            return self._create(plan, pr_run_id, token, deadline)
        finally:
            forget_secret(token.value)

    def _create(self, plan: PullRequestPlan, pr_run_id: int, token: InstallationToken,
                deadline: Deadline) -> tuple[PullRequestInfo, bool]:
        """Open the pull request for the branch on GitHub, or return the one that GitHub already has."""
        repository, branch, base, content = plan.project.repository, plan.branch, plan.record.base_branch, plan.content
        assert content is not None
        self._runs.set_progress(pr_run_id, f"Opening the pull request to {base}")
        deadline.check("opening the pull request")
        try:
            return self._writer.create_pull_request(repository, token, head=branch, base=base, title=content.title,
                                                    body=content.body), True
        except (GitHubError, WriteNotAllowed) as exc:
            if isinstance(exc, GitHubError) and exc.status_code == 422:
                found = self._github.find_pull_requests(repository, repository.split("/", 1)[0], branch)
                if found:
                    return found[0], False
            raise PullRequestError(f"The branch {branch} was pushed, but the pull request could not be opened: "
                                   f"{exc}", detail=exc.detail if isinstance(exc, GitHubError) else None) from None

    def _retire_worktree(self, run: RunRecord, record: DevelopmentRecord, deadline: Deadline) -> None:
        """Step 1: the stored patch is the source of truth, so the run's own worktree is removed first (after
        checking that it still holds exactly that diff)."""
        deadline.check("removing the development worktree")
        repository = run.repository
        developing = self._active_development(run)
        if developing is not None:  # checked again right before anything is removed
            raise refused(f"Development run #{developing.id} for this Issue is in progress. Open the pull request when "
                          "it has finished.")
        worktree = self._valid_worktree(run, record)
        if worktree is not None:
            self._ensure_worktree_unchanged(run, record)
            try:
                self._workspace.discard(repository, worktree, record.branch)
            except WorkspaceInUse as exc:
                raise refused("Windows could not delete the development worktree because a program is using it (for "
                              "example a terminal running flutter run, or a terminal whose current folder is inside "
                              "the worktree). Close it and open the pull request again.") from exc
        if record.worktree_path:
            for owner in self._development_store.with_workspace(run.project_slug, run.issue_number):
                if owner.worktree_path == record.worktree_path:
                    self._development_store.update(owner.run_id, workspace_state="discarded", agent_pid=None)

    # ------------------------------------------------------------------ status (GET requests only)

    def refresh(self, project: ProjectConfig, pr_run_id: int) -> PullRequestRecord:
        record = self._store.get(pr_run_id)
        run = self._runs.get(pr_run_id)
        if record is None or run is None or run.project_slug != project.slug or record.number is None:
            raise PullRequestError("This pull request is not recorded for the active project.", code="INVALID_INPUT")
        info = self._github.get_pull_request(project.repository, record.number)
        checks = self._github.check_runs(project.repository, info.head_sha) if info.head_sha else []
        return self._store.update(pr_run_id, state=info.state, merged_at=info.merged_at,
                                  head_sha=info.head_sha or record.head_sha, check_runs=checks,
                                  status_checked_at=self._clock())
