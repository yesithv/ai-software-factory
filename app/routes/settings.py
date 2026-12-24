from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, url_for

from ..container import services
from ..domain.errors import error_info
from ._helpers import active_project

bp = Blueprint("settings", __name__, url_prefix="/settings")


@bp.get("/")
def index():
    svc = services()
    return render_template("settings.html", settings=svc.settings, project=active_project(),
                           database_location=svc.db.location, worker=svc.worker)


@bp.post("/test-github")
def test_github():
    status = services().health.check_github(active_project())
    message = status.message
    if status.rate_limit and status.rate_limit.remaining is not None:
        message += f" Rate limit: {status.rate_limit.remaining} of {status.rate_limit.limit} requests remaining."
    if not status.ok:
        message += f" {error_info(status.error_code).guidance}"
    flash(message, "success" if status.ok else "error")
    return redirect(url_for("settings.index"))


@bp.post("/test-ollama")
def test_ollama():
    health = services().health.check_llm(force=True)
    if health is None:
        flash("No language model provider is configured.", "error")
        return redirect(url_for("settings.index"))
    message = health.message or ""
    if not health.ok:
        message += f" {error_info(health.error_code).guidance}"
        if health.available_models:
            message += f" Installed models: {', '.join(health.available_models[:8])}."
    flash(message.strip(), "success" if health.ok else "error")
    return redirect(url_for("settings.index"))
