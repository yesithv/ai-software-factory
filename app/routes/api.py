"""Read-only JSON endpoints used by the page scripts to follow running analyses (simple polling)."""

from __future__ import annotations

from flask import Blueprint, abort, jsonify, request, url_for

from ..container import services
from ..db.runs import RunRecord

bp = Blueprint("api", __name__, url_prefix="/api")

MAX_POLLED_RUNS = 50


def run_json(run: RunRecord, positions: dict[int, int]) -> dict:
    position = positions.get(run.id)
    return {
        "id": run.id,
        "project": run.project_slug,
        "kind": run.kind,
        "issue_number": run.issue_number,
        "state": run.state.value,
        "state_label": run.state_label,
        "is_active": run.is_active,
        "queue_position": position,
        "status_text": run.status_text(position),
        "progress": run.progress,
        "duration_ms": run.duration_ms,
        "proposal_id": run.proposal_id,
        "error_code": run.error_code,
        "error_message": run.error_message,
        "detail_url": url_for("runs.detail", run_id=run.id),
    }


def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/runs")
def runs_status():
    raw = request.args.get("ids", "")
    try:
        ids = sorted({int(part) for part in raw.split(",") if part.strip()})
    except ValueError:
        ids = []
    if not ids or len(ids) > MAX_POLLED_RUNS or any(run_id < 1 for run_id in ids):
        return jsonify({"error": "Bad request",
                        "message": f"Provide 1 to {MAX_POLLED_RUNS} execution numbers, for example ?ids=1,2."}), 400
    svc = services()
    positions = svc.runs.queue_positions()
    return _no_store(jsonify({"runs": [run_json(run, positions) for run in svc.runs.get_many(ids)]}))


@bp.get("/runs/<int:run_id>")
def run_status(run_id: int):
    svc = services()
    run = svc.runs.get(run_id)
    if run is None:
        abort(404, description=f"Execution #{run_id} does not exist.")
    return _no_store(jsonify(run_json(run, svc.runs.queue_positions())))
