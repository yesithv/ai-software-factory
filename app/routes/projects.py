from __future__ import annotations

import re

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from pydantic import ValidationError

from ..config import HARD_MAX_BATCH_SIZE
from ..container import services
from ..db.projects import ProjectConflict
from ..domain.errors import FactoryError
from ..schemas.project import ProjectConfig
from ..services.project_service import BOARD_FIELDS, FORM_FIELDS, form_errors, slugify
from ._helpers import ACTIVE_PROJECT_KEY, safe_next_url

bp = Blueprint("projects", __name__, url_prefix="/projects")

EMPTY_FORM = {"name": "", "slug": "", "repository": "", "dev_branch": "dev", "stable_branch": "main",
              "stack": "generic", "description": "", "github_project_url": "", "dev_site_url": "",
              "stable_site_url": "", "max_batch_size": "5"}
COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
MAX_TICKED = 20


@bp.get("/")
def index():
    return render_template("projects.html", projects=services().projects.list())


def _project(slug: str) -> ProjectConfig:
    project = services().projects.get(slug)
    if project is None:
        abort(404)
    return project


def _error_text(exc: FactoryError) -> str:
    return exc.message if exc.code == "INVALID_INPUT" else f"{exc.message} {exc.info.guidance}"


def _ticked_issues() -> list[int] | None:
    """The Issue numbers ticked in the promotion form (None when the form did not send a selection)."""
    if request.values.get("selection") != "1":
        return None
    numbers = [value for value in request.values.getlist("issue") if value.isdigit() and len(value) <= 9]
    return [int(value) for value in dict.fromkeys(numbers)][:MAX_TICKED]


@bp.get("/<slug>")
def detail(slug: str):
    """The project page with the "Promotion to main" card (GitHub is only read: one compare request)."""
    project = _project(slug)
    svc = services()
    return render_template("project_detail.html", project=project, overview=svc.promotions.overview(project),
                           readiness=svc.pull_requests.readiness.last(project))


@bp.get("/<slug>/promotion")
@bp.post("/<slug>/promotion/preview")
def promotion_preview(slug: str):
    """Every precondition is checked (GitHub is only read) and the single write is shown before the owner confirms.
    The POST variant re-renders the preview with the Issues the owner ticked (Update preview)."""
    project = _project(slug)
    back = url_for("projects.detail", slug=slug, _anchor="promotion")
    try:
        plan = services().promotions.preview(project, _ticked_issues())
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(back)
    if plan.existing is not None:
        flash(f"Promotion pull request #{plan.existing.number} from {project.dev_branch} to {project.stable_branch} "
              "is already open on GitHub. It was recorded and is shown below; nothing was written.", "info")
        return redirect(back)
    return render_template("promotion_preview.html", project=project, plan=plan)


@bp.post("/<slug>/promotion")
def promotion_open(slug: str):
    """The owner's confirmation: open the pull request from the development branch to the stable branch."""
    project = _project(slug)
    back = url_for("projects.detail", slug=slug, _anchor="promotion")
    expected = request.form.get("head_sha", "").strip().lower()
    ticked = _ticked_issues()
    if not COMMIT_SHA_RE.fullmatch(expected) or ticked is None:
        flash("The form did not include the head commit and the Issues from the preview. Prepare the promotion "
              "again.", "error")
        return redirect(back)
    try:
        result = services().promotions.open(project, expected_head_sha=expected, ticked=ticked)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(back)
    stored = result.record
    if result.created:
        flash(f"Promotion pull request #{stored.number} opened from {stored.dev_branch} to {stored.stable_branch} by "
              f"{stored.bot_login}. Review, approve and merge it on GitHub with Create a merge commit; the Factory "
              "never merges.", "success")
    else:
        flash(f"Promotion pull request #{stored.number} already exists; no second pull request was opened.", "info")
    for warning in result.warnings:
        flash(warning, "warning")
    return redirect(back)


@bp.post("/<slug>/promotion/<int:run_id>/refresh")
def promotion_refresh(slug: str, run_id: int):
    """Read the promotion pull request, its checks, the ticked Issues and the development branch again (GET only)."""
    project = _project(slug)
    back = url_for("projects.detail", slug=slug, _anchor="promotion")
    try:
        updated = services().promotions.refresh(project, run_id)
    except FactoryError as exc:
        flash(_error_text(exc), "error")
        return redirect(back)
    flash(f"Promotion pull request #{updated.number}: {updated.state_label[0]}, {len(updated.check_runs)} check run"
          f"{'' if len(updated.check_runs) == 1 else 's'}. Read from GitHub (read-only).", "success")
    return redirect(back)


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
            "dev_site_url": values.get("dev_site_url") or None,
            "stable_site_url": values.get("stable_site_url") or None, "stack": values["stack"] or "generic"}
    try:
        return ProjectConfig.model_validate(data), {}
    except ValidationError as exc:
        return None, form_errors(exc)


def _render_form(values: dict[str, str], errors: dict[str, str], *, project: ProjectConfig | None):
    return render_template("project_form.html", values=values, errors=errors, project=project,
                           max_batch=HARD_MAX_BATCH_SIZE)
