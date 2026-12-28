from __future__ import annotations

import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from ..container import services
from ..domain.errors import FactoryError
from ..domain.states import ACTIVE_STATES, RunState
from ..schemas.development import MAX_FEEDBACK_CHARS
from ..services.development.service import FEEDBACK_STATES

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
    if run.is_development:
        return _development_detail(run)
    return render_template("run_detail.html", run=run, queue_position=position,
                           evidence=svc.evidence_store.by_runs([run.id]).get(run.id))


def _development_detail(run):
    svc = services()
    development = svc.development
    record = development.record(run.id)
    project = svc.projects.get(run.project_slug)
    profile = development.profile(project) if project else None
    artifacts = development.artifacts(record) if record else []
    can_feedback = bool(record and record.has_workspace and run.state in FEEDBACK_STATES)
    return render_template(
        "development_detail.html", run=run, record=record, profile=profile, artifacts=artifacts,
        artifact_names={item.name for item in artifacts},
        summary=development.agent_summary(record) if record and not run.is_active else None,
        diff=development.diff_text(record) if record and not run.is_active else None,
        max_ai_credits=development.settings.coding_max_ai_credits,
        max_attempts=development.settings.coding_max_attempts,
        history=development.history(run) if record else None,
        can_feedback=can_feedback,
        feedback_blocker=development.feedback_blocker(run, record) if can_feedback else None,
        max_feedback_chars=MAX_FEEDBACK_CHARS,
    )


@bp.post("/<int:run_id>/feedback")
def feedback(run_id: int):
    """Re-verify the approval on GitHub (read-only), then start a new agent session in the same worktree with the
    owner's feedback."""
    svc = services()
    run = svc.runs.get(run_id)
    if run is None or not run.is_development:
        abort(404)
    project = svc.projects.get(run.project_slug)
    if project is None:
        abort(404)
    try:
        new_run = svc.development.start_feedback(project, run_id, request.form.get("feedback", ""))
    except FactoryError as exc:
        flash(exc.message if exc.code == "INVALID_INPUT" else f"{exc.message} {exc.info.guidance}", "error")
        return redirect(url_for("runs.detail", run_id=run_id, _anchor="feedback"))
    flash(f"Approval verified on GitHub. Feedback round started as execution #{new_run.id}, in the same worktree "
          "and branch. Nothing is pushed or published.", "success")
    return redirect(url_for("runs.detail", run_id=new_run.id))


@bp.post("/<int:run_id>/discard")
def discard(run_id: int):
    """Remove the run's worktree and local branch (local only). The run's artifacts are kept."""
    try:
        services().development.discard(run_id)
    except FactoryError as exc:
        flash(f"{exc.message} {exc.info.guidance}" if exc.code != "INVALID_INPUT" else exc.message, "error")
        return redirect(url_for("runs.detail", run_id=run_id))
    flash(f"The workspace of execution #{run_id} was discarded (worktree and local branch removed). Its logs, "
          "transcript and diff are kept.", "success")
    return redirect(url_for("runs.detail", run_id=run_id))


@bp.get("/<int:run_id>/artifacts/<path:name>")
def artifact(run_id: int, name: str):
    """A run artifact (logs, transcript, prompt, usage, diff) shown as escaped text."""
    svc = services()
    run = svc.runs.get(run_id)
    record = svc.development.record(run_id) if run is not None else None
    if record is None:
        abort(404)
    excerpt = svc.development.read_artifact(record, name)
    if excerpt is None:
        abort(404)
    return render_template("artifact.html", run=run, name=name, excerpt=excerpt)
