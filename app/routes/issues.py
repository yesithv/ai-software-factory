from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from ..container import services
from ..domain.errors import FactoryError
from ..domain.states import RunState
from ._helpers import active_project

bp = Blueprint("issues", __name__, url_prefix="/issues")

ATTENTION_STATES = {RunState.FAILED, RunState.INTERRUPTED}


@bp.get("/")
def index():
    project = active_project()
    view = None
    latest = {}
    if project:
        view = services().issues.list_issues(
            project,
            force_refresh=request.args.get("refresh") == "1",
            query=request.args.get("q", ""),
            label=request.args.get("label", ""),
        )
        latest = services().proposals.latest_by_issue(project.slug)
    return render_template("issues.html", project=project, view=view, latest=latest)


@bp.get("/<int:number>")
def detail(number: int):
    return _render_detail(number, proposal_id=None)


@bp.get("/<int:number>/proposals/<proposal_id>")
def proposal(number: int, proposal_id: str):
    return _render_detail(number, proposal_id=proposal_id)


def _render_detail(number: int, *, proposal_id: str | None):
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
    last_run = svc.runs.latest_for_issue(project.slug, number)
    failed_run = None
    if last_run and last_run.state in ATTENTION_STATES:
        current = next((item for item in history if item.is_current), None)
        if current is None or last_run.queued_at > current.created_at:
            failed_run = last_run
    return render_template(
        "issue_detail.html",
        project=project,
        issue=issue,
        error=None,
        number=number,
        proposal=shown,
        history=history,
        failed_run=failed_run,
        outdated=bool(shown and shown.is_outdated_for(issue.body_hash)),
        model=svc.analysis.model,
    )


@bp.post("/<int:number>/analyze")
def analyze(number: int):
    project = active_project()
    if project is None:
        flash("Add a project before running an analysis.", "error")
        return redirect(url_for("projects.index"))
    try:
        run = services().execution.analyze_now(project, number)
    except FactoryError as exc:
        flash(f"{exc.message} {exc.info.guidance}", "error")
        return redirect(url_for("issues.detail", number=number))
    if run.state == RunState.SUCCEEDED:
        seconds = (run.duration_ms or 0) / 1000
        flash(f"Analysis completed in {seconds:.1f} seconds. Review the AI proposal below; it is not approved.", "success")
        return redirect(url_for("issues.detail", number=number, _anchor="analysis"))
    failure = run.failure
    flash(f"The analysis failed: {failure.message if failure else 'Unknown error.'} "
          f"{failure.info.guidance if failure else ''} "
          f"(Error code: {run.error_code}, execution #{run.id})", "error")
    return redirect(url_for("issues.detail", number=number))
