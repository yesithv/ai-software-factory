from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from ..container import services
from ..domain.errors import FactoryError
from ..logging_setup import get_logger
from ._helpers import active_project

bp = Blueprint("issues", __name__, url_prefix="/issues")

log = get_logger("routes.issues")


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
    project = active_project()
    if project is None:
        return render_template("issue_detail.html", project=None, issue=None, error=None, number=number), 404
    try:
        issue = services().issues.get_issue(project, number)
    except FactoryError as exc:
        status = 404 if exc.code in {"GITHUB_NOT_FOUND", "INVALID_INPUT"} else 502
        return render_template("issue_detail.html", project=project, issue=None, error=exc, number=number), status
    proposal = services().proposals.latest(project.slug, number)
    return render_template(
        "issue_detail.html",
        project=project,
        issue=issue,
        error=None,
        number=number,
        proposal=proposal,
        outdated=bool(proposal and proposal.is_outdated_for(issue.body_hash)),
        model=services().analysis.model,
    )


@bp.post("/<int:number>/analyze")
def analyze(number: int):
    project = active_project()
    if project is None:
        flash("Add a project before running an analysis.", "error")
        return redirect(url_for("projects.index"))
    svc = services()
    try:
        outcome = svc.analysis.analyze(project, number)
    except FactoryError as exc:
        log.warning("Analysis of #%d failed: %s", number, exc.message,
                    extra={"project": project.slug, "issue": number, "error_code": exc.code})
        flash(f"The analysis failed: {exc.message} {exc.info.guidance} (Error code: {exc.code})", "error")
        return redirect(url_for("issues.detail", number=number))
    svc.proposals.save(project.slug, outcome.proposal, raw_output=outcome.raw_output)
    seconds = outcome.proposal.duration_ms / 1000
    flash(f"Analysis completed in {seconds:.1f} seconds. Review the AI proposal below; it is not approved.", "success")
    return redirect(url_for("issues.detail", number=number, _anchor="analysis"))
