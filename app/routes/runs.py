from __future__ import annotations

from flask import Blueprint, abort, render_template, request

from ..container import services
from ..domain.states import ACTIVE_STATES, RunState

bp = Blueprint("runs", __name__, url_prefix="/executions")

PAGE_SIZE = 25
STATE_FILTERS = {
    "": ("All", None),
    "active": ("In progress", set(ACTIVE_STATES)),
    "succeeded": ("Succeeded", {RunState.SUCCEEDED}),
    "failed": ("Failed or interrupted", {RunState.FAILED, RunState.INTERRUPTED}),
}


@bp.get("/")
def index():
    svc = services()
    state_key = request.args.get("state", "")
    if state_key not in STATE_FILTERS:
        state_key = ""
    project_slug = request.args.get("project", "")
    if project_slug and svc.projects.get(project_slug) is None:
        project_slug = ""
    page = max(1, request.args.get("page", 1, type=int) or 1)
    states = STATE_FILTERS[state_key][1]
    total = svc.runs.count(project_slug=project_slug or None, states=states)
    runs = svc.runs.list(project_slug=project_slug or None, states=states, limit=PAGE_SIZE,
                         offset=(page - 1) * PAGE_SIZE)
    return render_template(
        "runs.html",
        runs=runs,
        total=total,
        page=page,
        pages=max(1, -(-total // PAGE_SIZE)),
        state_key=state_key,
        state_filters=STATE_FILTERS,
        project_slug=project_slug,
    )


@bp.get("/<int:run_id>")
def detail(run_id: int):
    run = services().runs.get(run_id)
    if run is None:
        abort(404)
    return render_template("run_detail.html", run=run)
