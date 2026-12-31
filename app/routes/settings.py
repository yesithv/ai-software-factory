from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from pydantic import ValidationError

from ..adapters.github_rest import SEARCH_PER_MINUTE_ANONYMOUS, SEARCH_PER_MINUTE_TOKEN
from ..container import services
from ..domain.errors import InputError, error_info
from ..domain.stages import STAGE_ANALYSIS, STAGES
from ..services.project_service import BOARD_FIELDS, form_errors
from ._helpers import active_project

bp = Blueprint("settings", __name__, url_prefix="/settings")
CHOICE_LABELS = {"ollama": "Ollama", "claude": "Claude", "copilot": "GitHub Copilot"}


@bp.get("/")
def index():
    return _render()


def _render(board_values: dict[str, str] | None = None, board_errors: dict[str, str] | None = None, status: int = 200):
    svc = services()
    project = active_project()
    settings = svc.settings
    if board_values is None and project is not None:
        board_values = {"github_project_url": project.github_project_url or "",
                        **{name: getattr(project, name) for name in BOARD_FIELDS}}
    search_rate = settings.github_search_max_per_minute or (
        SEARCH_PER_MINUTE_TOKEN if settings.github_token_configured else SEARCH_PER_MINUTE_ANONYMOUS)
    models = svc.stage_models
    stages = [{"key": stage, "title": title, "choice": models.choice(stage), "saved": models.is_saved(stage),
               "groups": models.groups(stage)} for stage, title in STAGES.items()]
    readiness = svc.development.readiness(project) if project is not None else None
    pr_readiness = svc.pull_requests.readiness.last(project) if project is not None else None
    return render_template("settings.html", settings=settings, project=project, database_location=svc.db.location,
                           worker=svc.worker, board_values=board_values or {}, board_errors=board_errors or {},
                           search_rate=search_rate, stages=stages, agent=models.agent(), readiness=readiness, pr_readiness=pr_readiness,
                           pr_config_problem=svc.pull_requests.readiness.config_problem()), status


@bp.post("/models/<stage>")
def save_stage_model(stage: str):
    """Choose the provider and model of a stage for new runs, then check that they can be used (no model is called)."""
    svc = services()
    if stage not in STAGES:
        abort(404)
    try:
        choice = svc.stage_models.save(stage, request.form.get("choice", ""), request.form.get("custom_model", ""))
    except InputError as exc:
        flash(exc.message, "error")
        return redirect(url_for("settings.index", _anchor="stage-models"))
    saved = f"{STAGES[stage]} now uses {choice.model_text} ({CHOICE_LABELS[choice.provider]})."
    problem = None
    if stage == STAGE_ANALYSIS:
        health = svc.health.check_llm(force=True)
        problem = None if health is None or health.ok else health.message
    elif (project := active_project()) is not None:
        readiness = svc.development.readiness(project, force=True)
        problem = None if readiness.ok else readiness.reason
    if problem:
        flash(f"{saved} It is not ready yet: {problem}", "warning")
    else:
        flash(f"{saved} It applies to new executions.", "success")
    return redirect(url_for("settings.index", _anchor="stage-models"))


@bp.post("/check-pull-requests")
def check_pull_requests():
    """Check the GitHub App, installation and bot identity with GET requests; no installation token is minted."""
    project = active_project()
    if project is None:
        flash("Add a project before checking pull request readiness.", "error")
        return redirect(url_for("projects.index"))
    readiness = services().pull_requests.readiness.check(project)
    if not readiness.ok:
        flash(f"Not ready to open pull requests. {readiness.reason}", "error")
    elif readiness.warnings:
        flash(f"Ready to open pull requests as {readiness.installation.bot_login}, with "
              f"{len(readiness.warnings)} warning{'' if len(readiness.warnings) == 1 else 's'}.", "warning")
    else:
        flash(f"Ready to open pull requests as {readiness.installation.bot_login}.", "success")
    return redirect(url_for("settings.index", _anchor="pull-request-settings"))


@bp.post("/test-development")
def test_development():
    """Probe the coding agent, git and the project toolchain again (local processes only; no model is called)."""
    project = active_project()
    if project is None:
        flash("Add a project before checking development readiness.", "error")
        return redirect(url_for("projects.index"))
    readiness = services().development.readiness(project, force=True)
    if readiness.ok:
        versions = ", ".join(f"{tool.name} {tool.version}" for tool in readiness.tools)
        flash(f"Ready for approved development: {versions}.", "success")
    else:
        flash(f"Not ready for approved development. {readiness.reason}", "error")
    return redirect(url_for("settings.index", _anchor="development-settings"))


@bp.post("/github-project")
def save_github_project():
    project = active_project()
    if project is None:
        flash("Add a project before configuring its GitHub Project.", "error")
        return redirect(url_for("projects.index"))
    values = {name: request.form.get(name, "").strip() for name in ("github_project_url", *BOARD_FIELDS)}
    try:
        updated = project.model_validate({**project.model_dump(), **values,
                                          "github_project_url": values["github_project_url"] or None})
    except ValidationError as exc:
        return _render(values, form_errors(exc), 400)
    if updated.github_project_url and updated.board is None:
        return _render(values, {"github_project_url": "Use a GitHub Project URL such as "
                                "https://github.com/users/<login>/projects/<number> or "
                                "https://github.com/orgs/<login>/projects/<number>."}, 400)
    svc = services()
    svc.projects.update(project.slug, updated)
    svc.project_status.clear()
    flash("GitHub Project settings saved. Project status is read again from GitHub.", "success")
    return redirect(url_for("settings.index", _anchor="github-project-settings"))


@bp.post("/test-github-project")
def test_github_project():
    project = active_project()
    if project is None:
        flash("Add a project before testing GitHub Project access.", "error")
        return redirect(url_for("projects.index"))
    report = services().project_status.test_access(project)
    access = report.access
    scopes = "not reported by GitHub for this token type" if access.info.scopes is None else (
        ", ".join(access.info.scopes) or "none")
    token_text = (f"Token: {access.kind_label} (scopes: {scopes})." if access.info.configured
                  else "Token: none configured.")
    flash(f"{report.message} {token_text}", "success" if report.ok else "error")
    if access.warning:
        flash(access.warning, "warning")
    return redirect(url_for("settings.index", _anchor="github-project-settings"))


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
    health = services().health.check_ollama()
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
