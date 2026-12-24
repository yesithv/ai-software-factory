from __future__ import annotations

from flask import Blueprint, render_template

from ..container import services
from ._helpers import active_project

bp = Blueprint("dashboard", __name__)


@bp.get("/")
def index():
    project = active_project()
    view = services().issues.list_issues(project) if project else None
    llm_health = services().health.check_llm()
    return render_template("dashboard.html", project=project, view=view, llm_health=llm_health)
