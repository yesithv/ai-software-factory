from __future__ import annotations

import re

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from ..container import services
from ..domain.coding_agents import agent_for_provider
from ..domain.errors import FactoryError
from ..domain.states import ACTIVE_STATES, RunState
from ..schemas.development import MAX_FEEDBACK_CHARS
from ..services.development.service import FEEDBACK_STATES
from ._helpers import safe_next_url

bp = Blueprint("runs", __name__, url_prefix="/executions")

PAGE_SIZE = 25
BATCH_ID = re.compile(r"[0-9a-f]{1,32}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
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
    if run.is_pull_request:
        stored = svc.pull_request_store.get(run.id)
        if stored is not None:
            return redirect(url_for("runs.detail", run_id=stored.development_run_id, _anchor="pull-request"))
    if run.is_promotion:
        stored = svc.promotion_store.get(run.id)
        if stored is not None and stored.is_recorded:
            return redirect(url_for("projects.detail", slug=run.project_slug, _anchor="promotion"))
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
    pull_requests = svc.pull_requests
    pull_request = pull_requests.recorded_for(run.id) if record else None
    attempt = pull_requests.latest_attempt(run.id) if record and pull_request is None else None
    return render_template(
        "development_detail.html", run=run, record=record, profile=profile, artifacts=artifacts,
        artifact_names={item.name for item in artifacts},
        summary=development.agent_summary(record) if record and not run.is_active else None,
        diff=development.diff_text(record) if record and not run.is_active else None,
        agent=agent_for_provider(run.provider), next_agent=svc.stage_models.agent().info,
        limit_text=svc.stage_models.agent().limit_text,
        max_attempts=development.settings.coding_max_attempts,
        history=development.history(run) if record else None,
        can_feedback=can_feedback,
        feedback_blocker=development.feedback_blocker(run, record) if can_feedback else None,
        max_feedback_chars=MAX_FEEDBACK_CHARS,
        project=project,
        pull_request=pull_request,
        pr_failed_run=attempt[1] if attempt and attempt[1].failure else None,
        pr_blocker=(pull_requests.local_blocker(run, record)
                    if record and pull_request is None and not run.is_active else None),
    )


def _error_text(exc: FactoryError) -> str:
    return exc.message if exc.code in {"INVALID_INPUT", "WORKSPACE_IN_USE"} else f"{exc.message} {exc.info.guidance}"


def _development_run(run_id: int):
    svc = services()
    run = svc.runs.get(run_id)
    if run is None or not run.is_development:
        abort(404)
    project = svc.projects.get(run.project_slug)
    if project is None:
        abort(404)
    return run, project


@bp.get("/<int:run_id>/pull-request")
def pull_request_preview(run_id: int):
    """Every precondition is checked (GitHub is only read) and the exact writes are shown before the owner confirms."""
    run, project = _development_run(run_id)
    try:
        plan = services().pull_requests.preview(project, run_id)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("runs.detail", run_id=run_id, _anchor="pull-request"))
    if plan.existing is not None:
        flash(f"Pull request #{plan.existing.number} already exists on GitHub for {plan.branch}. It was recorded and "
              "is shown below; this request pushed nothing.", "info")
        return redirect(url_for("runs.detail", run_id=run_id, _anchor="pull-request"))
    return render_template("pull_request_preview.html", run=run, plan=plan, project=project,
                           timeout_s=services().settings.pr_timeout_s)


@bp.post("/<int:run_id>/pull-request")
def pull_request_open(run_id: int):
    """The owner's confirmation: push the branch and open the pull request (the only GitHub writes)."""
    _, project = _development_run(run_id)
    expected = request.form.get("diff_sha256", "").strip().lower()
    if not SHA256_RE.fullmatch(expected):
        flash("The form did not include the diff SHA-256 from the preview. Open the preview again.", "error")
        return redirect(url_for("runs.detail", run_id=run_id, _anchor="pull-request"))
    try:
        result = services().pull_requests.publish(project, run_id, expected_diff_sha256=expected,
                                                  expected_resume_sha=request.form.get("resume_sha") or None)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("runs.detail", run_id=run_id, _anchor="pull-request"))
    stored = result.record
    if result.created:
        flash(f"Pull request #{stored.number} opened to {stored.base_branch} from {stored.branch} by "
              f"{stored.bot_login}. Review and merge it on GitHub; the Factory never merges.", "success")
    else:
        flash(f"Pull request #{stored.number} already exists; no second pull request was opened.", "info")
    for warning in result.warnings:
        flash(warning, "warning")
    return redirect(url_for("runs.detail", run_id=run_id, _anchor="pull-request"))


@bp.post("/pull-requests/<int:pr_run_id>/refresh")
def pull_request_refresh(pr_run_id: int):
    """Read the pull request and its check runs from GitHub again (GET only)."""
    svc = services()
    stored = svc.pull_request_store.get(pr_run_id)
    run = svc.runs.get(pr_run_id)
    if stored is None or run is None:
        abort(404)
    back = safe_next_url(request.form.get("next"),
                         url_for("runs.detail", run_id=stored.development_run_id, _anchor="pull-request"))
    project = svc.projects.get(run.project_slug)
    if project is None:
        abort(404)
    try:
        updated = svc.pull_requests.refresh(project, pr_run_id)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(back)
    state = updated.state_label[0]
    flash(f"Pull request #{updated.number}: {state}, {len(updated.check_runs)} check run"
          f"{'' if len(updated.check_runs) == 1 else 's'}. Read from GitHub (read-only).", "success")
    return redirect(back)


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
    """Remove the run's worktree and local branch (local only). The run's artifacts are kept. Idempotent."""
    try:
        _, outcome = services().development.discard(run_id)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(url_for("runs.detail", run_id=run_id))
    if outcome == "already":
        flash(f"The workspace of execution #{run_id} was already discarded.", "info")
    elif outcome == "pruned":
        flash(f"The workspace of execution #{run_id} was discarded. Its folder was missing or incomplete, so git "
              "forgot it (git worktree prune) and the local branch was deleted. Logs, transcript and diff are kept.",
              "success")
    else:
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
