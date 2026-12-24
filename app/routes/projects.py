from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from ..container import services
from ._helpers import ACTIVE_PROJECT_KEY, safe_next_url

bp = Blueprint("projects", __name__, url_prefix="/projects")


@bp.get("/")
def index():
    return render_template("projects.html", projects=services().projects.list())


@bp.post("/activate")
def activate():
    project = services().projects.get(request.form.get("slug", ""))
    if project is None:
        abort(404)
    session[ACTIVE_PROJECT_KEY] = project.slug
    flash(f"Active project changed to {project.name}.", "success")
    return redirect(safe_next_url(request.form.get("next"), url_for("dashboard.index")))
