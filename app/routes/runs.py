from __future__ import annotations

from flask import Blueprint, render_template

bp = Blueprint("runs", __name__, url_prefix="/executions")


@bp.get("/")
def index():
    return render_template("runs.html")
