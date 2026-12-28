from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from pydantic import ValidationError

from ..config import HARD_MAX_BATCH_SIZE
from ..container import services
from ..db.projects import ProjectConflict
from ..schemas.project import ProjectConfig
from ..services.project_service import BOARD_FIELDS, FORM_FIELDS, form_errors, slugify
from ._helpers import ACTIVE_PROJECT_KEY, safe_next_url

bp = Blueprint("projects", __name__, url_prefix="/projects")

EMPTY_FORM = {"name": "", "slug": "", "repository": "", "dev_branch": "dev", "stable_branch": "main",
              "stack": "generic", "description": "", "github_project_url": "", "dev_site_url": "",
              "max_batch_size": "5"}


@bp.get("/")
def index():
    return render_template("projects.html", projects=services().projects.list())


@bp.route("/new", methods=["GET", "POST"])
def create():
    if request.method == "GET":
        return _render_form(EMPTY_FORM, {}, project=None)
    values = _form_values()
    values["slug"] = values["slug"].strip().lower() or slugify(values["name"])
    project, errors = _validate(values)
    if project is not None:
        try:
            services().projects.create(project)
        except ProjectConflict as exc:
            errors = {exc.field: exc.message}
        else:
            flash(f"Project {project.name} was added. Select it as the active project to browse its issues.", "success")
            return redirect(url_for("projects.index"))
    return _render_form(values, errors, project=None), 400


@bp.route("/<slug>/edit", methods=["GET", "POST"])
def edit(slug: str):
    existing = services().projects.get(slug)
    if existing is None:
        abort(404)
    if request.method == "GET":
        values = {name: "" if getattr(existing, name) is None else str(getattr(existing, name)) for name in FORM_FIELDS}
        return _render_form(values, {}, project=existing)
    values = _form_values()
    values["slug"] = existing.slug
    project, errors = _validate(values, existing=existing)
    if project is not None:
        try:
            services().projects.update(slug, project)
        except ProjectConflict as exc:
            errors = {exc.field: exc.message}
        else:
            flash(f"Project {project.name} was updated.", "success")
            return redirect(url_for("projects.index"))
    return _render_form(values, errors, project=existing), 400


@bp.post("/activate")
def activate():
    project = services().projects.get(request.form.get("slug", ""))
    if project is None:
        abort(404)
    session[ACTIVE_PROJECT_KEY] = project.slug
    flash(f"Active project changed to {project.name}.", "success")
    return redirect(safe_next_url(request.form.get("next"), url_for("dashboard.index")))


def _form_values() -> dict[str, str]:
    return {name: request.form.get(name, "").strip() for name in FORM_FIELDS}


def _validate(values: dict[str, str], *,
              existing: ProjectConfig | None = None) -> tuple[ProjectConfig | None, dict[str, str]]:
    # GitHub Project field names are edited in Settings, so keep the stored ones when the project form is saved.
    board_fields = {name: getattr(existing, name) for name in BOARD_FIELDS} if existing else {}
    data = {**board_fields, **values, "github_project_url": values["github_project_url"] or None,
            "dev_site_url": values.get("dev_site_url") or None, "stack": values["stack"] or "generic"}
    try:
        return ProjectConfig.model_validate(data), {}
    except ValidationError as exc:
        return None, form_errors(exc)


def _render_form(values: dict[str, str], errors: dict[str, str], *, project: ProjectConfig | None):
    return render_template("project_form.html", values=values, errors=errors, project=project,
                           max_batch=HARD_MAX_BATCH_SIZE)
