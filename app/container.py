"""Dependency wiring. Adapters are injectable so tests (and future providers) can replace them."""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app

from .adapters.github_graphql import GitHubGraphQLReader
from .adapters.github_rest import GitHubRestReader
from .adapters.ollama import OllamaProvider
from .adapters.tls import build_ssl_context
from .config import Settings
from .db.approvals import SqlApprovalStore
from .db.database import Database
from .db.evidence import SqlEvidenceStore
from .db.projects import SqlProjectRepository
from .db.proposals import SqlProposalStore
from .db.runs import RunRepository
from .logging_setup import get_logger
from .ports.github import GitHubReader
from .ports.llm import LLMProvider
from .services.analysis_service import AnalysisService
from .services.approval_service import ApprovalService
from .services.evidence_check_service import EvidenceCheckService
from .services.evidence_retrieval import EvidenceLimits, EvidenceRetriever
from .services.execution_service import ExecutionService
from .services.health_service import HealthService
from .services.issue_service import IssueService
from .services.project_service import load_projects_file
from .services.project_status_service import ProjectReader, ProjectStatusService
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
    graphql: ProjectReader | None = None

    def close(self) -> None:
        self.worker.stop()
        self.db.dispose()
        if isinstance(self.graphql, GitHubGraphQLReader):
            self.graphql.close()


def build_services(
    settings: Settings,
    *,
    github_reader: GitHubReader | None = None,
    llm_provider: LLMProvider | None = None,
    project_reader: ProjectReader | None = None,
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
    execution.recover_interrupted()
    worker = AnalysisWorker(execution.execute, capacity=settings.queue_capacity, autostart=settings.start_worker)
    if settings.start_worker:
        worker.start()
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
        approvals=ApprovalService(github, proposals, SqlApprovalStore(db), approver=settings.approver_login),
        graphql=graphql,
    )


def services() -> Services:
    return current_app.extensions["factory"]
