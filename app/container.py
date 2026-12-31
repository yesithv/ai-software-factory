"""Dependency wiring. Adapters are injectable so tests (and future providers) can replace them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

import httpx
from flask import current_app

from .adapters.github_app import GitHubAppWriter
from .adapters.github_graphql import GitHubGraphQLReader
from .adapters.github_rest import GitHubRestReader
from .adapters.ollama import OllamaProvider
from .adapters.tls import build_ssl_context
from .config import Settings
from .db.approvals import SqlApprovalStore
from .db.database import Database
from .db.development import SqlDevelopmentStore
from .db.evidence import SqlEvidenceStore
from .db.projects import SqlProjectRepository
from .db.promotions import SqlPromotionStore
from .db.proposals import SqlProposalStore
from .db.pull_requests import SqlPullRequestStore
from .db.runs import RunRepository
from .logging_setup import get_logger
from .ports.coding_agent import CodingAgentRunner
from .ports.github import GitHubReader, GitHubWriter
from .ports.llm import LLMProvider
from .services.analysis_service import AnalysisService
from .services.approval_service import ApprovalService
from .services.development.agent import CopilotCliRunner
from .services.development.checks import CheckRunner
from .services.development.claude_agent import ClaudeCodeRunner
from .services.development.git import GitClient
from .services.development.images import ImageDownloader
from .services.development.process import ProcessRunner, SubprocessRunner, pid_alive
from .services.development.readiness import ReadinessProbe
from .services.development.service import DevelopmentService
from .services.development.workspace import WorkspaceManager, github_clone_url
from .services.evidence_check_service import EvidenceCheckService
from .services.evidence_retrieval import EvidenceLimits, EvidenceRetriever
from .services.execution_service import ExecutionService
from .services.health_service import HealthService
from .services.issue_service import IssueService
from .services.project_service import load_projects_file
from .services.project_status_service import ProjectReader, ProjectStatusService
from .services.promotion.service import PromotionService
from .services.pull_request.readiness import PullRequestReadinessProbe
from .services.pull_request.service import PullRequestService
from .services.scheduler import AnalysisScheduler
from .services.worker import AnalysisWorker

log = get_logger("container")


@dataclass
class Services:
    settings: Settings
    db: Database
    github: GitHubReader
    llm: LLMProvider
    projects: SqlProjectRepository
    issues: IssueService
    health: HealthService
    analysis: AnalysisService
    proposals: SqlProposalStore
    runs: RunRepository
    execution: ExecutionService
    worker: AnalysisWorker
    scheduler: AnalysisScheduler
    project_status: ProjectStatusService
    evidence_store: SqlEvidenceStore
    evidence: EvidenceCheckService
    approvals: ApprovalService
    development: DevelopmentService
    development_store: SqlDevelopmentStore
    development_worker: AnalysisWorker
    images: ImageDownloader
    pull_requests: PullRequestService
    pull_request_store: SqlPullRequestStore
    github_writer: GitHubWriter
    promotions: PromotionService
    promotion_store: SqlPromotionStore
    graphql: ProjectReader | None = None

    def close(self) -> None:
        self.worker.stop()
        self.development_worker.stop()
        self.images.close()
        close_writer = getattr(self.github_writer, "close", None)
        if callable(close_writer):
            close_writer()
        self.db.dispose()
        if isinstance(self.graphql, GitHubGraphQLReader):
            self.graphql.close()


def build_services(
    settings: Settings,
    *,
    github_reader: GitHubReader | None = None,
    llm_provider: LLMProvider | None = None,
    project_reader: ProjectReader | None = None,
    process_runner: ProcessRunner | None = None,
    image_transport: httpx.BaseTransport | None = None,
    clone_url: Callable[[str], str] = github_clone_url,
    is_alive: Callable[[int | None], bool] = pid_alive,
    github_writer: GitHubWriter | None = None,
) -> Services:
    github = github_reader or GitHubRestReader(
        token=settings.github_token,
        api_url=settings.github_api_url,
        timeout_s=settings.github_timeout_s,
        cache_ttl_s=settings.issue_cache_ttl_s,
        verify=build_ssl_context(settings.ca_bundle),
        evidence_cache_ttl_s=settings.evidence_cache_ttl_s,
        search_max_per_minute=settings.github_search_max_per_minute,
    )
    llm = llm_provider or OllamaProvider(
        base_url=settings.ollama_base_url,
        model=settings.ollama_model,
        timeout_s=settings.ollama_timeout_s,
        allow_remote=settings.ollama_allow_remote,
        options={"num_ctx": settings.ollama_num_ctx},
    )
    graphql = project_reader
    if graphql is None and github_reader is None and settings.github_token:
        graphql = GitHubGraphQLReader(token=settings.github_token, api_url=settings.github_api_url,
                                      timeout_s=settings.github_timeout_s, verify=build_ssl_context(settings.ca_bundle))
    db = Database(settings.resolved_database_url)
    db.init_schema()
    projects = SqlProjectRepository(db)
    if projects.count() == 0:
        seeded = projects.seed(load_projects_file(settings.projects_file))
        if seeded:
            log.info("Registered %d project(s) from %s", seeded, settings.projects_file.name)
    analysis = AnalysisService(github, llm, max_attempts=settings.llm_max_attempts)
    proposals = SqlProposalStore(db)
    runs = RunRepository(db)
    evidence_store = SqlEvidenceStore(db)
    retriever = EvidenceRetriever(
        github,
        limits=EvidenceLimits(search_terms=settings.evidence_search_terms,
                              max_retrieved=settings.evidence_max_retrieved,
                              max_candidates=settings.evidence_max_candidates,
                              excerpt_chars=settings.evidence_excerpt_chars),
        closing_references=getattr(graphql, "closing_references", None),
    )
    evidence = EvidenceCheckService(retriever, llm, num_ctx=settings.ollama_num_ctx,
                                    max_attempts=settings.llm_max_attempts)
    execution = ExecutionService(analysis, runs, proposals, evidence=evidence, evidence_store=evidence_store,
                                 github=github)
    approvals = ApprovalService(github, proposals, SqlApprovalStore(db), approver=settings.approver_login)
    development, development_store, images = _build_development(
        settings, db, runs, proposals, approvals, github, process_runner=process_runner or SubprocessRunner(),
        image_transport=image_transport, clone_url=clone_url, is_alive=is_alive)
    development.recover_interrupted()  # before the runs are marked interrupted, so live agent PIDs are reported
    execution.recover_interrupted()
    writer = github_writer or GitHubAppWriter(
        client_id=settings.github_app_client_id, private_key_path=settings.github_app_private_key_path,
        get_bot_user_id=github.get_bot_user_id, project_branches=projects.branches_for,
        api_url=settings.github_api_url, timeout_s=settings.github_timeout_s,
        verify=build_ssl_context(settings.ca_bundle))
    pull_request_store = SqlPullRequestStore(db)
    pull_request_readiness = PullRequestReadinessProbe(writer, settings)
    pull_requests = PullRequestService(
        settings=settings, runs=runs, store=pull_request_store, development=development,
        development_store=development_store, github=github, writer=writer, workspace=development.workspace,
        readiness=pull_request_readiness)
    promotion_store = SqlPromotionStore(db)
    promotions = PromotionService(settings=settings, runs=runs, store=promotion_store,
                                  pull_request_store=pull_request_store, github=github, writer=writer,
                                  readiness=pull_request_readiness)
    worker = AnalysisWorker(execution.execute, capacity=settings.queue_capacity, autostart=settings.start_worker)
    development_worker = AnalysisWorker(development.execute, capacity=1, autostart=settings.start_worker,
                                        name="development")
    development.attach_worker(development_worker)
    if settings.start_worker:
        worker.start()
        development_worker.start()
    return Services(
        settings=settings,
        db=db,
        github=github,
        llm=llm,
        projects=projects,
        issues=IssueService(github),
        health=HealthService(github, llm),
        analysis=analysis,
        proposals=proposals,
        runs=runs,
        execution=execution,
        worker=worker,
        scheduler=AnalysisScheduler(execution, worker),
        project_status=ProjectStatusService(github, graphql),
        evidence_store=evidence_store,
        evidence=evidence,
        approvals=approvals,
        development=development,
        development_store=development_store,
        development_worker=development_worker,
        images=images,
        pull_requests=pull_requests,
        pull_request_store=pull_request_store,
        github_writer=writer,
        promotions=promotions,
        promotion_store=promotion_store,
        graphql=graphql,
    )


def build_coding_agent(settings: Settings, runner: ProcessRunner) -> CodingAgentRunner:
    """The coding agent chosen with FACTORY_CODING_AGENT."""
    if settings.coding_agent == "claude":
        return ClaudeCodeRunner(runner, executable=settings.coding_agent_executable,
                                max_budget_usd=settings.coding_max_budget_usd, model=settings.coding_model_name)
    return CopilotCliRunner(runner, executable=settings.coding_agent_executable,
                            max_ai_credits=settings.coding_max_ai_credits, model=settings.coding_model_name)


def _build_development(settings: Settings, db: Database, runs: RunRepository, proposals: SqlProposalStore,
                       approvals: ApprovalService, github: GitHubReader, *, process_runner: ProcessRunner,
                       image_transport: httpx.BaseTransport | None, clone_url: Callable[[str], str],
                       is_alive: Callable[[int | None], bool]) -> tuple[DevelopmentService, SqlDevelopmentStore,
                                                                        ImageDownloader]:
    git = GitClient(process_runner)
    workspace = WorkspaceManager(settings.workspaces_dir, git, clone_url=clone_url)
    agent = build_coding_agent(settings, process_runner)
    images = ImageDownloader(verify=build_ssl_context(settings.ca_bundle), transport=image_transport)
    store = SqlDevelopmentStore(db)
    development = DevelopmentService(
        settings=settings, runs=runs, store=store, proposals=proposals, approvals=approvals, github=github,
        workspace=workspace, agent=agent, checks=CheckRunner(process_runner, timeout_s=settings.check_timeout_s),
        images=images, readiness=ReadinessProbe(process_runner, agent=agent, git=git, workspace=workspace),
        is_alive=is_alive)
    return development, store, images


def services() -> Services:
    return current_app.extensions["factory"]
