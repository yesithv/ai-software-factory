from __future__ import annotations

import re

from flask import Blueprint, abort, render_template, request

from ..container import services
from ..domain.states import ACTIVE_STATES, RunState

bp = Blueprint("runs", __name__, url_prefix="/executions")

PAGE_SIZE = 25
BATCH_ID = re.compile(r"[0-9a-f]{1,32}")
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
    batch_id = request.args.get("batch", "").strip().lower()
    if not BATCH_ID.fullmatch(batch_id):
        batch_id = ""
    page = max(1, request.args.get("page", 1, type=int) or 1)
    states = STATE_FILTERS[state_key][1]
    filters = {"project_slug": project_slug or None, "states": states, "batch_id": batch_id or None}
    total = svc.runs.count(**filters)
    runs = svc.runs.list(**filters, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    return render_template(
        "runs.html",
        runs=runs,
        total=total,
        page=page,
        pages=max(1, -(-total // PAGE_SIZE)),
        state_key=state_key,
        state_filters=STATE_FILTERS,
        project_slug=project_slug,
        batch_id=batch_id,
        positions=svc.runs.queue_positions() if any(run.is_active for run in runs) else {},
        evidence_by_run=svc.evidence_store.by_runs([run.id for run in runs]),
    )


@bp.get("/<int:run_id>")
def detail(run_id: int):
    svc = services()
    run = svc.runs.get(run_id)
    if run is None:
        abort(404)
    position = svc.runs.queue_positions().get(run.id) if run.is_active else None
    return render_template("run_detail.html", run=run, queue_position=position,
                           evidence=svc.evidence_store.by_runs([run.id]).get(run.id))
