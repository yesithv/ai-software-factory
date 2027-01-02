"""Approved development (Slice 8): start, feedback rounds, execute, discard and restart recovery of `development`
runs.

1. **Start** (web request): readiness, one development run at a time, no leftover workspace for the Issue, then the
   approval check is run again from GitHub (GET only). Only the current proposal, still Approved, can start.
2. **Try again with feedback** (web request): the same checks and approval re-verification for a finished run that
   still owns its worktree; a new run takes over the worktree and branch (the earlier run becomes `continued`).
3. **Execute** (development worker): worktree from origin/<dev> (or the continued worktree) → task prompt (plus the
   current diff and the owner's feedback) → agent attempts, each a new CLI session (never --resume). After each
   attempt the Factory runs the project checks itself; failed checks start one new session with their output, while
   attempts remain. Then the diff (including new files), its SHA-256 and the guards. Nothing is committed or pushed.
4. **Discard**: removes the worktree and its local branch; the run's artifacts stay. Idempotent: a missing or broken
   worktree is pruned, and a second click reports that the workspace was already discarded.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from ...config import Settings
from ...db.development import SqlDevelopmentStore
from ...db.proposals import SqlProposalStore
from ...db.runs import DuplicateRunError, RunRecord, RunRepository
from ...domain.coding_agents import COPILOT, CodingAgentInfo, agent_for_provider, cost_text
from ...domain.errors import DevelopmentError, FactoryError, InputError, PolicyViolation
from ...domain.states import ACTIVE_STATES, KIND_DEVELOPMENT, RunState
from ...logging_setup import get_logger
from ...ports.coding_agent import CodingAgentRunner
from ...ports.github import GitHubReader
from ...prompts.coding_task import PROMPT_VERSION, build_feedback_prompt, build_retry_prompt, build_task, strip_markup
from ...schemas.development import MAX_FEEDBACK_CHARS, AgentAttempt, DevelopmentRecord
from ...schemas.project import ProjectConfig
from ...domain.stages import CLI_DEFAULT
from ..approval_service import ApprovalService
from ..stage_models import StageModels
from ..worker import AnalysisWorker, QueueFullError
from .checks import RETRY_TAIL_LINES, CheckRunner, StackProfile, profile_for, read_tail
from .guards import result_warnings, scope_violations, secret_findings
from .images import ImageDownloader
from .process import pid_alive, process_name
from .readiness import Readiness, ReadinessProbe
from .workspace import PreparedWorkspace, WorkspaceManager, branch_name

log = get_logger("development")

MAX_SUMMARY_CHARS = 20_000
MAX_DIFF_VIEW_BYTES = 400_000
MAX_ARTIFACT_BYTES = 2_000_000
ATTEMPT_FILES = ("prompt.md", "stdout.log", "stderr.log", "session.md", "session.jsonl", "usage.json")
# Runs that "Try again with feedback" can continue (interrupted runs can only be discarded).
FEEDBACK_STATES = frozenset({RunState.SUCCEEDED, RunState.FAILED})


def _total(values: Iterable[float | None]) -> float | None:
    """The sum of the reported values, or None when none was reported."""
    reported = [value for value in values if value is not None]
    return round(sum(reported), 4) if reported else None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class DevelopmentView:
    run: RunRecord
    record: DevelopmentRecord | None


@dataclass(frozen=True)
class DevelopmentPanel:
    """What the Issue page shows about development: the latest run and, for an Approved proposal, whether
    Start Approved Development can be clicked (and why not)."""

    latest: DevelopmentView | None
    readiness: Readiness | None = None
    blocker: tuple[str, int] | None = None
    agent: CodingAgentInfo = COPILOT
    limit_text: str = ""
    max_attempts: int = 0
    dev_branch: str = "dev"

    @property
    def can_start(self) -> bool:
        return self.readiness is not None and self.readiness.ok and self.blocker is None


@dataclass(frozen=True)
class Artifact:
    name: str  # path relative to the run directory, with forward slashes
    size: int


@dataclass(frozen=True)
class TextExcerpt:
    text: str
    truncated: bool = False


@dataclass(frozen=True)
class FeedbackHistory:
    """The runs that worked in one worktree (the first implementation, then each feedback round), and what
    every development run of the Issue cost."""

    chain: list[DevelopmentView]
    previous_run_id: int | None
    next_run_id: int | None
    issue_ai_credits: float | None
    issue_estimated_cost_usd: float | None
    issue_runs: int

    @property
    def issue_cost_text(self) -> str:
        return cost_text(self.issue_ai_credits, self.issue_estimated_cost_usd) or "Not reported"


@dataclass
class _Progress:
    """What a run has done so far; kept when a stage fails, so the result can still be collected."""

    prepared: PreparedWorkspace | None = None
    attempts: list[AgentAttempt] = field(default_factory=list)


@dataclass(frozen=True)
class LiveAgent:
    """An agent process that outlived the Factory process that started it."""

    run_id: int
    worktree_path: str | None
    message: str


class DevelopmentService:
    def __init__(self, *, settings: Settings, runs: RunRepository, store: SqlDevelopmentStore,
                 proposals: SqlProposalStore, approvals: ApprovalService, github: GitHubReader,
                 workspace: WorkspaceManager, models: StageModels, checks: CheckRunner, images: ImageDownloader,
                 readiness: ReadinessProbe, is_alive: Callable[[int | None], bool] = pid_alive,
                 process_name: Callable[[int], str | None] = process_name) -> None:
        self._settings = settings
        self._runs = runs
        self._store = store
        self._proposals = proposals
        self._approvals = approvals
        self._github = github
        self._workspace = workspace
        self._models = models
        self._checks = checks
        self._images = images
        self._readiness = readiness
        self._is_alive = is_alive
        self._process_name = process_name
        self._worker: AnalysisWorker | None = None

    def attach_worker(self, worker: AnalysisWorker) -> None:
        self._worker = worker

    @property
    def worker(self) -> AnalysisWorker | None:
        return self._worker

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def workspace(self) -> WorkspaceManager:
        return self._workspace

    # ------------------------------------------------------------------ queries for pages

    def profile(self, project: ProjectConfig) -> StackProfile | None:
        return profile_for(project.stack, build_web=self._settings.check_build_web)

    def readiness(self, project: ProjectConfig, *, force: bool = False) -> Readiness:
        return self._readiness.check(project.stack, self.profile(project), force=force)

    def record(self, run_id: int) -> DevelopmentRecord | None:
        return self._store.get(run_id)

    def latest(self, project_slug: str, number: int) -> DevelopmentView | None:
        run = self._runs.latest_for_issue(project_slug, number, kind=KIND_DEVELOPMENT)
        return DevelopmentView(run, self._store.get(run.id)) if run else None

    def latest_for_project(self, project_slug: str) -> DevelopmentView | None:
        runs = self._runs.list(project_slug=project_slug, kind=KIND_DEVELOPMENT, limit=1)
        return DevelopmentView(runs[0], self._store.get(runs[0].id)) if runs else None

    def history(self, run: RunRecord) -> FeedbackHistory:
        runs = self._runs.list(project_slug=run.project_slug, kind=KIND_DEVELOPMENT, issue_number=run.issue_number,
                               limit=500)
        records = self._store.for_runs([item.id for item in runs])
        by_id = {item.id: item for item in runs}
        children = {record.parent_run_id: run_id for run_id, record in records.items() if record.parent_run_id}
        root = run.id
        while records.get(root) and records[root].parent_run_id in by_id:
            root = records[root].parent_run_id
        chain = []
        current: int | None = root
        while current is not None and current in by_id and len(chain) < 500:
            chain.append(DevelopmentView(by_id[current], records.get(current)))
            current = children.get(current)
        record = records.get(run.id)
        return FeedbackHistory(chain=chain, previous_run_id=record.parent_run_id if record else None,
                               next_run_id=children.get(run.id), issue_ai_credits=_total(item.ai_credits for item in records.values()),
                               issue_estimated_cost_usd=_total(item.estimated_cost_usd for item in records.values()),
                               issue_runs=len(runs))

    def panel(self, project: ProjectConfig, number: int, approved: bool) -> DevelopmentPanel:
        """Readiness is only probed for an Approved proposal (it starts local processes, cached for minutes)."""
        latest = self.latest(project.slug, number)
        if not approved:
            return DevelopmentPanel(latest=latest)
        return DevelopmentPanel(latest=latest, readiness=self.readiness(project), blocker=self.blocker(project, number),
                                agent=self._models.agent().info, limit_text=self._models.agent().limit_text,
                                max_attempts=self._settings.coding_max_attempts, dev_branch=project.dev_branch)

    def _agent_process(self, pid: int, provider: str) -> str | None:
        """The name of the process with an agent's recorded PID while that agent can still be running, or None.
        Windows reuses PIDs, so a process with another name is another program. An unreadable name counts as the
        agent (fail closed)."""
        if not self._is_alive(pid):
            return None
        executable = agent_for_provider(provider).executable
        name = self._process_name(pid)
        if name is None:
            return f"{executable}.exe"
        # An agent installed with npm runs as cmd.exe or node.exe.
        return name if name.lower().removesuffix(".exe") in {executable, "node", "cmd"} else None

    def live_agent(self) -> LiveAgent | None:
        """The agent of an interrupted run that is still working, or None. The Factory
        never kills it. A PID whose process ended is forgotten, so a later program with that PID blocks nothing."""
        for issue_number, provider, record in self._store.with_agent_pid():
            name = self._agent_process(record.agent_pid or 0, provider)
            if name is not None:
                return LiveAgent(record.run_id, record.worktree_path, (
                    f"The agent of execution #{record.run_id} (Issue #{issue_number}) is still running: {name}, PID "
                    f"{record.agent_pid}. Wait for it to finish, or end that process in Task Manager (Details tab)."))
            self._store.update(record.run_id, agent_pid=None)
        return None

    def _ensure_no_live_agent(self) -> None:
        live = self.live_agent()
        if live is not None:
            raise DevelopmentError(live.message, code="AGENT_STILL_RUNNING")

    def blocker(self, project: ProjectConfig, number: int) -> tuple[str, int] | None:
        """Why a new development run cannot start now (besides readiness and approval), with the run to open."""
        active = self._runs.active_development()
        if active is not None:
            where = "this Issue" if active.issue_number == number and active.project_slug == project.slug \
                else f"Issue #{active.issue_number}"
            return (f"Execution #{active.id} for {where} is in progress. Only one development run can run at a "
                    "time.", active.id)
        live = self.live_agent()
        if live is not None:
            return live.message, live.run_id
        leftover = self._store.with_workspace(project.slug, number)
        if leftover:
            return (f"The workspace of execution #{leftover[0].run_id} still exists. Discard it before starting "
                    "again.", leftover[0].run_id)
        return None

    # ------------------------------------------------------------------ start (web request)

    def _verify_approval(self, project: ProjectConfig, number: int, approval_hash: str):
        """Read the Issue and its comments from GitHub again (GET only) and require that the proposal with this
        approval hash is the current one and still Approved. Returns the approval view and the proposal."""
        view = self._approvals.check(project, number).view
        if view.approval_hash != approval_hash or view.state == "superseded":
            raise DevelopmentError("The proposal you started from was superseded by a newer analysis. Review and "
                                   "approve the current proposal first.", code="APPROVAL_NOT_VALID")
        if view.state == "stale":
            raise DevelopmentError("The Issue was edited or closed after the analysis, so the approval no longer "
                                   "counts (Stale). Analyze the Issue again and approve the new proposal.",
                                   code="APPROVAL_NOT_VALID")
        if not view.is_approved or view.decision is None:
            raise DevelopmentError(f"The proposal is {view.label}, not Approved. The latest check of the Issue "
                                   "comments on GitHub found no valid approval.", code="APPROVAL_NOT_VALID")
        proposal = self._proposals.get(project.slug, view.proposal.proposal_id)
        if proposal is None:
            raise DevelopmentError("The approved proposal could not be read.", code="APPROVAL_NOT_VALID")
        return view, proposal

    def verify_approval(self, project: ProjectConfig, number: int, approval_hash: str):
        """Public for pull requests (Slice 9): the same GET-only re-verification as Start Approved Development."""
        return self._verify_approval(project, number, approval_hash)

    def _ensure_ready(self, project: ProjectConfig) -> None:
        readiness = self.readiness(project, force=True)
        if not readiness.ok:
            raise DevelopmentError(f"This PC is not ready for development. {readiness.reason}",
                                   code="DEVELOPMENT_NOT_READY")

    def _create_run(self, project: ProjectConfig, number: int, issue_title: str, trigger: str) -> RunRecord:
        agent = self._models.agent()
        try:
            return self._runs.create(project.slug, number, provider=agent.name, model=agent.model or CLI_DEFAULT,
                                     prompt_version=PROMPT_VERSION, trigger=trigger, issue_title=issue_title,
                                     kind=KIND_DEVELOPMENT)
        except DuplicateRunError as exc:
            raise DevelopmentError("A development run is already in progress. Only one can run at a time.",
                                   code="DEVELOPMENT_BUSY") from exc

    def _submit(self, run: RunRecord, project: ProjectConfig) -> RunRecord:
        if self._worker is None:
            self._runs.fail(run.id, code="INTERNAL_ERROR", message="The development worker is not configured.")
            raise DevelopmentError("The development worker is not configured.")
        try:
            self._worker.submit(run.id, project)
        except QueueFullError as exc:
            self._runs.fail(run.id, code="DEVELOPMENT_BUSY", message=exc.message)
            raise DevelopmentError(exc.message, code="DEVELOPMENT_BUSY") from exc
        return run

    def start(self, project: ProjectConfig, number: int, approval_hash: str) -> RunRecord:
        self._ensure_ready(project)
        if self._runs.active_development() is None:
            self._ensure_no_live_agent()
        blocked = self.blocker(project, number)
        if blocked is not None:
            code = "DEVELOPMENT_BUSY" if self._runs.active_development() else "WORKSPACE_EXISTS"
            raise DevelopmentError(blocked[0], code=code)
        view, proposal = self._verify_approval(project, number, approval_hash)
        run = self._create_run(project, number, proposal.issue_title, "manual")
        self._store.create(run.id, proposal_id=proposal.proposal_id, approval_hash=view.approval_hash,
                           approval_comment_url=view.decision.comment_url, base_branch=project.dev_branch,
                           run_dir=str(self._workspace.run_dir(run.id)), requested_model=None if run.model == CLI_DEFAULT else run.model)
        log.info("Development run %d queued for an approved proposal", run.id,
                 extra={"run_id": run.id, "project": project.slug, "issue": number})
        return self._submit(run, project)

    def feedback_blocker(self, run: RunRecord, record: DevelopmentRecord) -> str | None:
        """Why "Try again with feedback" cannot be used for this run now, or None. Callers show the form only for
        finished runs that still own their worktree."""
        active = self._runs.active_development()
        if active is not None:
            return (f"Execution #{active.id} (Issue #{active.issue_number}) is in progress. Only one development run "
                    "can run at a time.")
        live = self.live_agent()
        if live is not None:
            return live.message
        if not record.worktree_path or not Path(record.worktree_path).is_dir():
            return "The worktree folder no longer exists. Discard the workspace and start again from the Issue."
        return None

    def start_feedback(self, project: ProjectConfig, run_id: int, feedback: str) -> RunRecord:
        """A new agent session in the same worktree and branch as a finished run, with the owner's feedback."""
        feedback = (feedback or "").replace("\r\n", "\n").strip()
        if not feedback:
            raise InputError("Write your feedback for the agent before trying again.")
        if len(feedback) > MAX_FEEDBACK_CHARS:
            raise InputError(f"The feedback is {len(feedback)} characters long; the limit is {MAX_FEEDBACK_CHARS}.")
        previous = self._runs.get(run_id)
        record = self._store.get(run_id)
        if previous is None or record is None or previous.project_slug != project.slug:
            raise InputError(f"Execution #{run_id} is not a development run of {project.name}.")
        if previous.state not in FEEDBACK_STATES:
            raise InputError(f"Execution #{run_id} has not succeeded or failed, so it cannot be continued.")
        if not record.has_workspace or not record.base_sha or not record.branch:
            raise InputError(f"Execution #{run_id} has no workspace to continue (it was discarded or continued "
                             "by a later run).")
        if self._runs.active_development() is None:
            self._ensure_no_live_agent()
        blocked = self.feedback_blocker(previous, record)
        if blocked is not None:
            busy = self._runs.active_development() is not None
            raise DevelopmentError(blocked, code="DEVELOPMENT_BUSY" if busy else "WORKSPACE_FAILED")
        self._ensure_ready(project)
        view, proposal = self._verify_approval(project, previous.issue_number, record.approval_hash)
        run = self._create_run(project, previous.issue_number, proposal.issue_title, "feedback")
        self._store.create(run.id, proposal_id=proposal.proposal_id, approval_hash=record.approval_hash,
                           approval_comment_url=view.decision.comment_url, base_branch=record.base_branch,
                           run_dir=str(self._workspace.run_dir(run.id)), requested_model=None if run.model == CLI_DEFAULT else run.model,
                           parent_run_id=run_id, feedback=feedback, feedback_round=record.feedback_round + 1,
                           base_sha=record.base_sha, branch=record.branch, worktree_path=record.worktree_path,
                           workspace_state="present")
        self._store.update(run_id, workspace_state="continued")  # the new run owns the worktree from now on
        log.info("Development run %d queued: feedback round %d on execution #%d", run.id, record.feedback_round + 1,
                 run_id, extra={"run_id": run.id, "project": project.slug, "issue": previous.issue_number})
        return self._submit(run, project)

    # ------------------------------------------------------------------ execute (development worker)

    def execute(self, run_id: int, project: ProjectConfig) -> RunRecord:
        run = self._runs.get(run_id)
        record = self._store.get(run_id)
        if run is None or record is None:
            raise InputError(f"Development run {run_id} does not exist.")
        context = {"run_id": run_id, "project": project.slug, "issue": run.issue_number}
        run_dir = Path(record.run_dir)
        progress = _Progress()
        error: FactoryError | None = None
        try:
            self._run_stages(run, record, project, run_dir, progress)
        except FactoryError as exc:
            error = exc
            log.warning("Development run %d stopped: %s", run_id, exc.message, extra={**context, "error_code": exc.code})
        except Exception as exc:  # never leave a run stuck in progress
            log.exception("Development run %d crashed", run_id, extra={**context, "error_class": exc.__class__.__name__})
            error = DevelopmentError(f"Unexpected error ({exc.__class__.__name__}) during the development run.")
        attempts = progress.attempts
        if progress.prepared is None and record.is_feedback_round:
            progress.prepared = self._existing_workspace(run.repository, record)
        if progress.prepared is None:
            self._register_leftover_worktree(run, record)
        else:
            error = self._collect(run_id, progress.prepared, run_dir, error)
        models = sorted({model for attempt in attempts for model in attempt.models})
        current = self._store.update(run_id, ai_credits=_total(attempt.ai_credits for attempt in attempts),
                                     estimated_cost_usd=_total(attempt.estimated_cost_usd for attempt in attempts),
                                     models_used=models, agent_pid=None)
        if error is not None:
            return self._runs.fail(run_id, code=error.code, message=error.message, detail=error.detail,
                                   attempts=len(attempts))
        return self._runs.succeed(run_id, proposal_id=None, attempts=len(attempts),
                                  warnings_count=len(current.warnings))

    def _run_stages(self, run: RunRecord, record: DevelopmentRecord, project: ProjectConfig, run_dir: Path,
                    progress: _Progress) -> None:
        run_id = run.id
        agent = self._models.agent_for_run(run)
        self._runs.advance(run_id, RunState.PREPARING_WORKSPACE, f"Checking {agent.info.label} and the Issue")
        profile = self.profile(project)
        if profile is None:
            raise DevelopmentError(f"Development supports Flutter projects only (stack: {project.stack}).",
                                   code="DEVELOPMENT_NOT_READY")
        run_dir.mkdir(parents=True, exist_ok=True)
        self._store.update(run_id, cli_version=agent.version(run_dir))
        proposal = self._proposals.get(project.slug, record.proposal_id)
        issue = self._github.get_issue(project.repository, run.issue_number)
        if proposal is None or issue.state != "open" or issue.body_hash != proposal.issue_body_hash:
            raise DevelopmentError("The Issue was edited or closed after the approval.", code="ISSUE_CHANGED")
        if record.is_feedback_round:
            prepared, prompt, images = self._prepare_feedback(run, record, project, issue, proposal, profile,
                                                              run_dir, progress)
        else:
            prepared = self._workspace.prepare(project.repository, record.base_branch, run.issue_number, run_id,
                                               record.approval_hash,
                                               progress=lambda message: self._runs.set_progress(run_id, message))
            progress.prepared = prepared
            self._store.update(run_id, base_sha=prepared.base_sha, branch=prepared.branch,
                               worktree_path=str(prepared.worktree), workspace_state="present")
            images = self._download_images(run_id, issue, run_dir)
            task = build_task(project=project, issue=issue, proposal=proposal, approval_hash=record.approval_hash,
                              profile=profile, attached=images)
            (run_dir / "task.md").write_text(task, encoding="utf-8")
            prompt = task
        self._agent_loop(run_id, agent, prepared, profile, run_dir, prompt, images, progress.attempts)

    def _download_images(self, run_id: int, issue, run_dir: Path) -> list[Path]:
        self._runs.set_progress(run_id, "Downloading the Issue images")
        _, urls = strip_markup(issue.body)
        downloaded = self._images.download(urls, run_dir / "images")
        for warning in downloaded.warnings:
            self._store.add_warning(run_id, warning)
        return downloaded.images

    def _prepare_feedback(self, run: RunRecord, record: DevelopmentRecord, project: ProjectConfig, issue, proposal,
                          profile: StackProfile, run_dir: Path,
                          progress: _Progress) -> tuple[PreparedWorkspace, str, list[Path]]:
        """Reuse the earlier run's worktree, branch, task and images; the prompt adds the current diff and the
        owner's feedback. Nothing is reset or committed."""
        run_id = run.id
        prepared = self._existing_workspace(project.repository, record)
        if prepared is None:
            raise DevelopmentError("The worktree of the earlier run no longer exists.", code="WORKSPACE_FAILED")
        worktree = prepared.worktree
        head_problems = self._head_problems(prepared)
        if head_problems:
            raise DevelopmentError(" ".join(head_problems), code="SCOPE_GUARD_FAILED")
        progress.prepared = prepared
        self._runs.set_progress(run_id, f"Reading the current diff for feedback round {record.feedback_round}")
        parent = self._store.get(record.parent_run_id) if record.parent_run_id else None
        parent_dir = Path(parent.run_dir) if parent else None
        images: list[Path] = []
        if parent_dir is not None and (parent_dir / "images").is_dir():
            (run_dir / "images").mkdir(parents=True, exist_ok=True)
            for image in sorted((parent_dir / "images").iterdir()):
                if image.is_file():
                    images.append(Path(shutil.copy2(image, run_dir / "images" / image.name)))
        if parent_dir is not None and (parent_dir / "task.md").is_file():
            task = (parent_dir / "task.md").read_text(encoding="utf-8")
        else:
            images = self._download_images(run_id, issue, run_dir)
            task = build_task(project=project, issue=issue, proposal=proposal, approval_hash=record.approval_hash,
                              profile=profile, attached=images)
        (run_dir / "task.md").write_text(task, encoding="utf-8")
        current = self._workspace.changes(worktree, record.base_sha, run_dir / "tmp")
        prompt = build_feedback_prompt(task, diff=current.patch_text, base_sha=record.base_sha,
                                       feedback=record.feedback or "", round_number=record.feedback_round)
        return prepared, prompt, images

    def _agent_loop(self, run_id: int, agent: CodingAgentRunner, prepared: PreparedWorkspace,
                    profile: StackProfile, run_dir: Path, first_prompt: str, images: list[Path], attempts: list[AgentAttempt]) -> None:
        """Agent attempts in new sessions; after each one the Factory runs the checks itself. Failed checks start
        one more session with their output while attempts remain (the limit counts per run, so per feedback round)."""
        prompt = first_prompt
        limit = self._settings.coding_max_attempts
        for number in range(1, limit + 1):
            self._runs.advance(run_id, RunState.AGENT_RUNNING, f"Agent attempt {number} of {limit}")
            started = _utcnow()
            result = agent.run(prompt, worktree=prepared.worktree, attempt_dir=run_dir / f"attempt-{number}",
                                     run_dir=run_dir, shell_tools=profile.shell_tools,
                                     timeout_s=self._settings.coding_timeout_s, attachments=images,
                                     on_start=lambda pid: self._store.update(run_id, agent_pid=pid))
            self._store.update(run_id, agent_pid=None)
            attempt = AgentAttempt(number=number, status=result.status, exit_code=result.process.exit_code,
                                   duration_ms=result.process.duration_ms, ai_credits=result.usage.ai_credits,
                                   estimated_cost_usd=result.usage.estimated_cost_usd,
                                   models=result.usage.models, started_at=started, folder=f"attempt-{number}",
                                   retry_context=number > 1)
            attempts.append(attempt)
            self._store.update(run_id, attempts=attempts)
            if result.status == "timeout":
                raise DevelopmentError(f"Agent attempt {number} did not finish within "
                                       f"{self._settings.coding_timeout_s} seconds; its process tree was stopped.",
                                       code="CODING_AGENT_TIMEOUT")
            if result.status == "error":
                raise DevelopmentError(f"{agent.info.label} could not be started: {result.process.error}",
                                       code="CODING_AGENT_FAILED")
            if result.status != "completed":
                outcome = f"ended with exit code {result.process.exit_code}" if result.process.exit_code else "failed"
                raise DevelopmentError(f"Agent attempt {number} {outcome}.",
                                       code="CODING_AGENT_FAILED",
                                       detail=read_tail(run_dir / attempt.folder / "stderr.log", 3)[:300] or None)
            head_problems = self._head_problems(prepared)
            if head_problems:
                raise DevelopmentError(" ".join(head_problems), code="SCOPE_GUARD_FAILED")
            self._runs.advance(run_id, RunState.CHECKS_RUNNING, f"Running the project checks (attempt {number})")
            checks = self._checks.run_all(profile, prepared.worktree, run_dir, number)
            attempt.checks = checks
            self._store.update(run_id, attempts=attempts, checks=checks)
            failed = [check for check in checks if not check.passed]
            if not failed:
                return
            if number == limit:
                raise DevelopmentError(f"{', '.join(check.name for check in failed)} failed after {number} agent "
                                       f"attempt{'s' if number != 1 else ''}.", code="CHECKS_FAILED")
            prompt = build_retry_prompt(first_prompt, attempt=number, failures=[
                (check.name, read_tail(run_dir / check.log, RETRY_TAIL_LINES)) for check in failed])

    def _head_problems(self, prepared: PreparedWorkspace) -> list[str]:
        head, current_branch = self._workspace.head(prepared.worktree)
        return scope_violations(head=head, base_sha=prepared.base_sha, current_branch=current_branch,
                                expected_branch=prepared.branch, files=[], worktree=prepared.worktree)

    def _existing_workspace(self, repository: str, record: DevelopmentRecord) -> PreparedWorkspace | None:
        """The worktree a feedback round continues, when it still exists under the workspaces folder."""
        if not record.worktree_path or not record.base_sha or not record.branch:
            return None
        try:
            worktree = self._workspace.ensure_worktree_path(repository, Path(record.worktree_path))
        except PolicyViolation:
            log.warning("Development run %d: the stored worktree path is not a Factory worktree", record.run_id)
            return None
        if not (worktree / ".git").exists():
            return None
        return PreparedWorkspace(clone=self._workspace.clone_dir(repository), worktree=worktree,
                                 branch=record.branch, base_sha=record.base_sha)

    def _register_leftover_worktree(self, run: RunRecord, record: DevelopmentRecord) -> None:
        """A worktree created before preparation failed must still be discardable (no diff: the base is unknown)."""
        current = self._store.get(run.id)
        if current is None or current.workspace_state != "none":
            return
        worktree = self._workspace.worktree_dir(run.repository, run.issue_number, run.id)
        if worktree.exists():
            self._store.update(run.id, worktree_path=str(worktree), workspace_state="present",
                               branch=branch_name(run.issue_number, record.approval_hash))

    def _collect(self, run_id: int, prepared: PreparedWorkspace, run_dir: Path,
                 error: FactoryError | None) -> FactoryError | None:
        """Store diff.patch, its SHA-256, the changed files, guard failures and warnings. Returns the run's error."""
        try:
            changes = self._workspace.changes(prepared.worktree, prepared.base_sha, run_dir / "tmp")
        except FactoryError as exc:
            log.warning("Development run %d: the result could not be collected", run_id, extra={"run_id": run_id})
            return error or DevelopmentError(f"The result could not be collected: {exc.message}",
                                             code="WORKSPACE_FAILED")
        (run_dir / "diff.patch").write_bytes(changes.patch)
        try:
            (run_dir / "tmp").rmdir()
        except OSError:
            pass
        violations = scope_violations(head=changes.head, base_sha=prepared.base_sha,
                                      current_branch=changes.current_branch, expected_branch=prepared.branch,
                                      files=changes.files, worktree=prepared.worktree)
        violations += secret_findings(changes.patch_text)
        warnings = result_warnings(changes.files, lines_added=changes.lines_added, lines_removed=changes.lines_removed)
        current = self._store.get(run_id)
        parent = self._store.get(current.parent_run_id) if current and current.parent_run_id else None
        if parent is not None and parent.diff_sha256 == changes.sha256:
            warnings.append(f"This feedback round did not change the diff of execution #{parent.run_id}.")
        self._store.update(run_id, changed_files=changes.files, lines_added=changes.lines_added,
                           lines_removed=changes.lines_removed, diff_sha256=changes.sha256, guard_failures=violations,
                           warnings=[*(current.warnings if current else []), *warnings])
        if violations:
            return DevelopmentError(f"{len(violations)} safety rule{'s' if len(violations) != 1 else ''} failed: "
                                    f"{violations[0]}", code="SCOPE_GUARD_FAILED")
        if error is None and not changes.files:
            return DevelopmentError("The agent finished without changing any file.", code="CODING_AGENT_FAILED")
        return error

    # ------------------------------------------------------------------ discard and restart recovery

    def discard(self, run_id: int) -> tuple[DevelopmentRecord, str]:
        """Remove the worktree and local branch. Returns the record and "removed", "pruned" (the folder was missing
        or no longer a valid worktree: git forgot it with `git worktree prune`) or "already" (discarded before)."""
        run = self._runs.get(run_id)
        record = self._store.get(run_id)
        if run is None or record is None:
            raise InputError(f"Execution #{run_id} is not a development run.")
        if run.is_active:
            raise DevelopmentError("The run is still in progress; its workspace can be discarded when it ends.",
                                   code="DEVELOPMENT_BUSY")
        if record.workspace_state == "discarded":
            return record, "already"
        if record.workspace_state != "present" or not record.worktree_path:
            raise InputError(f"Execution #{run_id} has no workspace to discard.")
        live = self.live_agent()
        if live is not None and live.run_id == run_id:
            raise DevelopmentError(live.message, code="AGENT_STILL_RUNNING")
        outcome = self._workspace.discard(run.repository, Path(record.worktree_path), record.branch)
        log.info("Development run %d: workspace discarded (%s)", run_id, outcome, extra={"run_id": run_id})
        return self._store.update(run_id, workspace_state="discarded", agent_pid=None), outcome

    def recover_interrupted(self) -> int:
        """Before unfinished runs are marked interrupted: report agent processes that are still alive (they are
        never killed, because the PID may belong to another program by now) and keep the worktrees."""
        count = 0
        for run in self._runs.list(states=set(ACTIVE_STATES), kind=KIND_DEVELOPMENT, limit=500):
            record = self._store.get(run.id)
            if record is None:
                continue
            count += 1
            name = self._agent_process(record.agent_pid, run.provider) if record.agent_pid else None
            if name is not None:
                message = (f"When the Factory restarted, the agent ({name}) with PID {record.agent_pid} was still "
                           "running. The Factory did not stop it. Until it ends, this workspace cannot be discarded "
                           "and no development can start: wait for it, or end it in Task Manager.")
                self._store.add_warning(run.id, message)
                log.warning("Development run %d: agent PID %d still alive after a restart", run.id, record.agent_pid,
                            extra={"run_id": run.id})
            if record.workspace_state == "present":
                self._store.add_warning(run.id, "The worktree was kept for inspection. Discard it before starting a "
                                                "new development run for this Issue.")
        return count

    # ------------------------------------------------------------------ artifacts

    def artifacts(self, record: DevelopmentRecord) -> list[Artifact]:
        run_dir = Path(record.run_dir)
        names = ["task.md"]
        for attempt in record.attempts:
            names += [f"{attempt.folder}/{name}" for name in ATTEMPT_FILES]
        checks_dir = run_dir / "checks"
        if checks_dir.is_dir():
            names += sorted(f"checks/{path.name}" for path in checks_dir.glob("*.log"))
        names.append("diff.patch")
        found = []
        for name in names:
            path = run_dir / name
            if path.is_file():
                found.append(Artifact(name=name, size=path.stat().st_size))
        return found

    def read_artifact(self, record: DevelopmentRecord, name: str, *, limit: int = MAX_ARTIFACT_BYTES,
                      tail: bool = False) -> TextExcerpt | None:
        """An allowlisted artifact as text (only names listed by `artifacts`), or None."""
        if name not in {artifact.name for artifact in self.artifacts(record)}:
            return None
        run_dir = Path(record.run_dir).resolve()
        path = (run_dir / name).resolve()
        if run_dir not in path.parents:
            return None
        data = path.read_bytes()
        truncated = len(data) > limit
        if truncated:
            data = data[-limit:] if tail else data[:limit]
        return TextExcerpt(data.decode("utf-8", errors="replace"), truncated)

    def agent_summary(self, record: DevelopmentRecord) -> TextExcerpt | None:
        """The agent's final answer: stdout of the last attempt (escaped by the template, untrusted)."""
        if not record.attempts:
            return None
        return self.read_artifact(record, f"{record.attempts[-1].folder}/stdout.log", limit=MAX_SUMMARY_CHARS,
                                  tail=True)

    def diff_text(self, record: DevelopmentRecord) -> TextExcerpt | None:
        return self.read_artifact(record, "diff.patch", limit=MAX_DIFF_VIEW_BYTES)
