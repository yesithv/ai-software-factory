from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, url_for

from ..container import services
from ..domain.errors import error_info
from ._helpers import active_project

bp = Blueprint("settings", __name__, url_prefix="/settings")


@bp.get("/")
def index():
    return render_template("settings.html", settings=services().settings, project=active_project())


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
