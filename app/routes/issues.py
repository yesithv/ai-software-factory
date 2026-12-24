from __future__ import annotations

from flask import Blueprint, render_template, request

from ..container import services
from ..domain.errors import FactoryError
from ._helpers import active_project

bp = Blueprint("issues", __name__, url_prefix="/issues")


@bp.get("/")
def index():
    project = active_project()
    view = None
    if project:
        view = services().issues.list_issues(
            project,
            force_refresh=request.args.get("refresh") == "1",
            query=request.args.get("q", ""),
            label=request.args.get("label", ""),
        )
    return render_template("issues.html", project=project, view=view)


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
    return render_template("issue_detail.html", project=project, issue=issue, error=None, number=number)
