from __future__ import annotations

from dataclasses import dataclass

from flask import Blueprint, render_template

from ..container import services
from ..domain.states import ACTIVE_STATES, KIND_ANALYSIS
from ..services.issue_service import build_rows
from ._helpers import active_project

bp = Blueprint("dashboard", __name__)

RECENT_RUNS = 5


@dataclass(frozen=True)
class IssueStats:
    open_issues: int
    need_analysis: int
    proposals_to_review: int
    possible_duplicates: int
    possibly_resolved: int
    approved_waiting: int = 0
    pending_approval: int = 0


@bp.get("/")
def index():
    svc = services()
    project = active_project()
    llm_health = svc.health.check_llm()
    if project is None:
        return render_template("dashboard.html", project=None, llm_health=llm_health, worker=svc.worker)
    view = svc.issues.list_issues(project)
    stats = None
    if view.error is None:
        rows = build_rows(view.result.issues, svc.proposals.latest_by_issue(project.slug),
                          svc.runs.active_by_issue(project.slug, kind=KIND_ANALYSIS),
                          svc.evidence_store.latest_by_issue(project.slug))
        approvals = svc.approvals.views_by_issue(project.slug, view.result.issues)
        stats = IssueStats(
            open_issues=len(rows),
            need_analysis=sum(1 for row in rows if row.analysis_key == "pending"),
            proposals_to_review=sum(1 for row in rows if row.proposal is not None and not row.outdated),
            possible_duplicates=sum(1 for row in rows if row.matches_evidence("duplicates")),
            possibly_resolved=sum(1 for row in rows if row.matches_evidence("resolved")),
            approved_waiting=sum(1 for approval in approvals.values() if approval.state == "approved"),
            pending_approval=sum(1 for approval in approvals.values() if approval.state == "pending"),
        )
    recent_runs = svc.runs.list(project_slug=project.slug, limit=RECENT_RUNS)
    return render_template(
        "dashboard.html",
        project=project,
        view=view,
        stats=stats,
        llm_health=llm_health,
        worker=svc.worker,
        development_worker=svc.development_worker,
        latest_development=svc.development.latest_for_project(project.slug),
        recent_runs=recent_runs,
        runs_in_progress=svc.runs.count(project_slug=project.slug, states=set(ACTIVE_STATES)),
        positions=svc.runs.queue_positions() if any(run.is_active for run in recent_runs) else {},
        approver=svc.approvals.approver,
    )
