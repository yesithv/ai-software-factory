from __future__ import annotations

import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from ..container import services
from ..db.runs import DuplicateRunError
from ..domain.errors import FactoryError
from ..domain.states import KIND_ANALYSIS, KIND_EVIDENCE, RunState
from ..services.approval_service import BATCH_MAX_ISSUES
from ..services.issue_service import build_rows
from ._helpers import active_project, safe_next_url

bp = Blueprint("issues", __name__, url_prefix="/issues")

APPROVAL_HASH_RE = re.compile(r"[0-9a-f]{6,64}")
ATTENTION_STATES = {RunState.FAILED, RunState.INTERRUPTED}
ANALYSIS_FILTERS = {
    "": "All issues",
    "pending": "New or changed since analysis",
    "analyzed": "Analyzed and up to date",
    "active": "Analysis in progress",
}
EVIDENCE_FILTERS = {
    "": "Any",
    "candidates": "Has candidates",
    "duplicates": "Possible duplicates",
    "resolved": "Possibly resolved work",
}
APPROVAL_FILTERS = {
    "": "Any",
    "pending": "Pending approval",
    "approved": "Approved",
    "changes_requested": "Changes requested",
    "rejected": "Rejected",
    "stale": "Stale",
}


def _error_text(exc: FactoryError) -> str:
    if exc.code == "INVALID_INPUT":
        return exc.message
    return f"{exc.message} {exc.info.guidance}"


@bp.get("/")
def index():
    project = active_project()
    if project is None:
        return render_template("issues.html", project=None, view=None)
    svc = services()
    view = svc.issues.list_issues(
        project,
        force_refresh=request.args.get("refresh") == "1",
        query=request.args.get("q", ""),
        label=request.args.get("label", ""),
    )
    analysis_key = request.args.get("analysis", "")
    if analysis_key not in ANALYSIS_FILTERS:
        analysis_key = ""
    evidence_key = request.args.get("evidence", "")
    if evidence_key not in EVIDENCE_FILTERS:
        evidence_key = ""
    approval_key = request.args.get("approval", "")
    if approval_key not in APPROVAL_FILTERS:
        approval_key = ""
    active = svc.runs.active_by_issue(project.slug, kind=KIND_ANALYSIS)
    rows = build_rows(view.issues, svc.proposals.latest_by_issue(project.slug), active,
                      svc.evidence_store.latest_by_issue(project.slug))
    approvals = svc.approvals.views_by_issue(project.slug, view.issues)
    if analysis_key:
        rows = [row for row in rows if row.analysis_key == analysis_key]
    if evidence_key:
        rows = [row for row in rows if row.matches_evidence(evidence_key)]
    if approval_key:
        rows = [row for row in rows if row.issue.number in approvals
                and approvals[row.issue.number].state == approval_key]
    selected: list[int] = []
    if request.args.get("select") == "pending":
        selected = [row.issue.number for row in rows if row.analysis_key == "pending"][: project.max_batch_size]
    return render_template(
        "issues.html",
        project=project,
        view=view,
        rows=rows,
        analysis_key=analysis_key,
        analysis_filters=ANALYSIS_FILTERS,
        evidence_key=evidence_key,
        evidence_filters=EVIDENCE_FILTERS,
        approval_key=approval_key,
        approval_filters=APPROVAL_FILTERS,
        approvals=approvals,
        project_statuses=svc.project_status.list_statuses(project),
        selected=selected,
        positions=svc.runs.queue_positions() if active else {},
    )


@bp.get("/<int:number>")
def detail(number: int):
    return _render_detail(number, proposal_id=None)


@bp.get("/<int:number>/proposals/<proposal_id>")
def proposal(number: int, proposal_id: str):
    return _render_detail(number, proposal_id=proposal_id)


@bp.get("/<int:number>/evidence/<int:check_id>")
def evidence(number: int, check_id: int):
    return _render_detail(number, proposal_id=None, evidence_id=check_id)


def _render_detail(number: int, *, proposal_id: str | None, evidence_id: int | None = None):
    project = active_project()
    if project is None:
        return render_template("issue_detail.html", project=None, issue=None, error=None, number=number), 404
    svc = services()
    try:
        issue = svc.issues.get_issue(project, number)
    except FactoryError as exc:
        status = 404 if exc.code in {"GITHUB_NOT_FOUND", "INVALID_INPUT"} else 502
        return render_template("issue_detail.html", project=project, issue=None, error=exc, number=number), status

    if proposal_id is None:
        shown = svc.proposals.latest(project.slug, number)
    else:
        shown = svc.proposals.get(project.slug, proposal_id)
        if shown is None or shown.issue_number != number:
            abort(404)
    history = svc.proposals.history(project.slug, number)
    last_run = svc.runs.latest_for_issue(project.slug, number, kind=KIND_ANALYSIS)
    failed_run = completed_run = active_run = None
    queue_position = None
    if last_run and last_run.is_active:
        active_run = last_run
        queue_position = svc.runs.queue_positions().get(last_run.id)
    elif last_run and last_run.state in ATTENTION_STATES:
        current = next((item for item in history if item.is_current), None)
        if current is None or last_run.queued_at > current.created_at:
            failed_run = last_run
    elif (last_run and last_run.state == RunState.SUCCEEDED and proposal_id is None
          and request.args.get("run", type=int) == last_run.id):
        completed_run = last_run

    evidence_history = svc.evidence_store.history(project.slug, number)
    latest_evidence_id = evidence_history[0].id if evidence_history else None
    if evidence_id is None:
        shown_evidence = svc.evidence_store.latest(project.slug, number)
    else:
        shown_evidence = svc.evidence_store.get(project.slug, evidence_id)
        if shown_evidence is None or shown_evidence.issue_number != number:
            abort(404)
    evidence_run = svc.runs.latest_for_issue(project.slug, number, kind=KIND_EVIDENCE)
    evidence_active = evidence_run if evidence_run and evidence_run.is_active else None
    evidence_failed = None
    if (evidence_run and evidence_run.state in ATTENTION_STATES and evidence_id is None
            and (not evidence_history or evidence_run.queued_at > evidence_history[0].created_at)):
        evidence_failed = evidence_run
    approval = svc.approvals.view(project.slug, shown, issue) if shown else None
    return render_template(
        "issue_detail.html",
        project=project,
        issue=issue,
        error=None,
        number=number,
        proposal=shown,
        history=history,
        failed_run=failed_run,
        completed_run=completed_run,
        active_run=active_run,
        queue_position=queue_position,
        outdated=bool(shown and shown.is_outdated_for(issue.body_hash)),
        model=svc.stage_models.llm().model,
        evidence=shown_evidence,
        evidence_history=evidence_history,
        latest_evidence_id=latest_evidence_id,
        evidence_run=evidence_active,
        evidence_queue_position=svc.runs.queue_positions().get(evidence_active.id) if evidence_active else None,
        evidence_failed_run=evidence_failed,
        project_status=svc.project_status.issue_status(project, number),
        approval=approval,
        development=svc.development.panel(project, number, bool(approval and approval.is_approved)),
        pull_request=svc.pull_requests.for_issue(project.slug, number),
    )


@bp.post("/<int:number>/develop")
def start_development(number: int):
    """Re-verify the approval on GitHub (read-only), then queue a development run with the coding agent."""
    project = active_project()
    if project is None:
        flash("Add a project before starting development.", "error")
        return redirect(url_for("projects.index"))
    approval_hash = request.form.get("approval_hash", "").strip().lower()
    if not APPROVAL_HASH_RE.fullmatch(approval_hash):
        flash("The form did not include a valid approval hash. Reload the page and try again.", "error")
        return redirect(url_for("issues.detail", number=number, _anchor="approval"))
    try:
        run = services().development.start(project, number, approval_hash)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("issues.detail", number=number, _anchor="approval"))
    flash(f"Approval verified on GitHub. Development of issue #{number} started as execution #{run.id}. "
          "This page updates as it progresses; nothing is pushed or published.", "success")
    return redirect(url_for("runs.detail", run_id=run.id))


@bp.post("/<int:number>/approvals")
def check_approvals(number: int):
    """Read the Issue comments on GitHub and verify approval commands (synchronous, read-only)."""
    project = active_project()
    if project is None:
        flash("Add a project before checking approvals.", "error")
        return redirect(url_for("projects.index"))
    try:
        result = services().approvals.check(project, number)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("issues.detail", number=number, _anchor="approval"))
    flash(result.summary, "success" if result.view.decision else "info")
    return redirect(url_for("issues.detail", number=number, _anchor="approval"))


@bp.post("/approvals")
def check_approvals_batch():
    """Check approvals for every open Issue whose current proposal still matches the Issue."""
    back = safe_next_url(request.form.get("next"), url_for("dashboard.index"))
    project = active_project()
    if project is None:
        flash("Add a project before checking approvals.", "error")
        return redirect(url_for("projects.index"))
    svc = services()
    view = svc.issues.list_issues(project)
    if view.error is not None:
        flash(_error_text(view.error), "error")
        return redirect(back)
    rows = build_rows(view.result.issues, svc.proposals.latest_by_issue(project.slug), {})
    numbers = [row.issue.number for row in rows if row.proposal is not None and not row.outdated]
    if not numbers:
        flash("No open Issue has an up-to-date AI proposal to check. Analyze an Issue first.", "info")
        return redirect(back)
    result = svc.approvals.check_many(project, numbers[:BATCH_MAX_ISSUES])
    skipped = result.skipped + numbers[BATCH_MAX_ISSUES:]
    checked = len(result.checked)
    parts = [f"{result.count(state)} {label}" for state, label in (
        ("approved", "approved"), ("changes_requested", "with changes requested"), ("rejected", "rejected"),
        ("pending", "pending approval"), ("stale", "stale")) if result.count(state)]
    if checked:
        flash(f"Checked approvals of {checked} Issue{'' if checked == 1 else 's'}: {', '.join(parts)}.", "success")
    for number, exc in result.failed:
        flash(f"Issue #{number} could not be checked: {_error_text(exc)}", "error")
    if skipped:
        flash(f"Not checked this time: {', '.join(f'#{number}' for number in skipped)}. Run the check again.",
              "warning")
    return redirect(back)


@bp.post("/<int:number>/evidence")
def rerun_evidence(number: int):
    project = active_project()
    if project is None:
        flash("Add a project before running an Evidence Check.", "error")
        return redirect(url_for("projects.index"))
    svc = services()
    try:
        run = svc.scheduler.request_evidence_check(project, number)
    except DuplicateRunError as exc:
        flash(f"{exc.message} Its progress is shown below.", "info")
        return redirect(url_for("issues.detail", number=number, _anchor="evidence"))
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("issues.detail", number=number, _anchor="evidence"))
    flash(f"Evidence Check of issue #{number} queued as execution #{run.id}. This page updates when it finishes.",
          "success")
    return redirect(url_for("issues.detail", number=number, _anchor="evidence"))


@bp.post("/<int:number>/analyze")
def analyze(number: int):
    project = active_project()
    if project is None:
        flash("Add a project before running an analysis.", "error")
        return redirect(url_for("projects.index"))
    svc = services()
    try:
        run = svc.scheduler.request_analysis(project, number)
    except DuplicateRunError:
        existing = svc.runs.latest_for_issue(project.slug, number, kind=KIND_ANALYSIS)
        suffix = f" (execution #{existing.id})" if existing else ""
        flash(f"Issue #{number} already has an analysis in progress{suffix}. Its progress is shown below.", "info")
        return redirect(url_for("issues.detail", number=number, _anchor="analysis"))
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("issues.detail", number=number))
    position = svc.runs.queue_positions().get(run.id)
    where = "It is next in the queue" if position in (None, 1) else f"It is number {position} in the queue"
    flash(f"Analysis of issue #{number} queued as execution #{run.id}. {where}; this page updates when it finishes.",
          "success")
    return redirect(url_for("issues.detail", number=number, run=run.id, _anchor="analysis"))


@bp.post("/analyze-batch")
def analyze_batch():
    project = active_project()
    if project is None:
        flash("Add a project before running an analysis.", "error")
        return redirect(url_for("projects.index"))
    back = url_for("issues.index", analysis=request.form.get("analysis") or None)
    try:
        numbers = [int(value) for value in request.form.getlist("numbers")]
    except ValueError:
        flash("The selection contains an invalid issue number.", "error")
        return redirect(back)
    svc = services()
    view = svc.issues.list_issues(project)
    if view.error is not None:
        flash(_error_text(view.error), "error")
        return redirect(back)
    open_issues = {issue.number: issue for issue in view.result.issues}
    try:
        result = svc.scheduler.request_batch(project, numbers, open_issues)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(back)
    for number, reason in result.skipped:
        flash(f"Issue #{number} was skipped: {reason}.", "warning")
    if not result.queued:
        flash("No analyses were queued.", "error")
        return redirect(back)
    count = len(result.queued)
    flash(f"Batch {result.batch_id}: {count} analys{'is' if count == 1 else 'es'} queued "
          f"({', '.join(f'#{run.issue_number}' for run in result.queued)}). They run one at a time; "
          f"this page updates as they finish.", "success")
    return redirect(url_for("runs.index", batch=result.batch_id))
